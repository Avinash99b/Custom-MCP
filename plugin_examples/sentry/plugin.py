"""Sentry connector plugin (auth token via the ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_sentry`` and
resolves ``SentryPlugin`` from the manifest entry ``plugin:SentryPlugin``. It
advertises only ``api_key`` auth: the owner supplies a Sentry **auth token**
(either a user auth token or an organization auth token), the core stores it at
``core.api_key`` and this plugin sends it as:

    Authorization: Bearer <token>

All requests target the Sentry API v0, ``https://sentry.io/api/0`` by default,
overridable with ``CUSTOM_MCP_SENTRY_BASE_URL`` (read at call time), which also
supports self-hosted Sentry instances.

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout.
* Organization/project/team/issue/version path segments are always quoted with
  ``urllib.parse.quote(value, safe="")``; raw input is never interpolated.
* Sentry paginates with a ``cursor`` query parameter and returns the next cursor
  in the ``Link`` response header. :func:`_next_cursor` parses only the
  ``rel="next"`` link and returns a bounded cursor string; the raw header is
  never echoed.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool`
  turns them into ``ToolResult.failure``. No credential is ever put in a result,
  a log line or a storage value.
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests

from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    PluginContext,
    Status,
    Tool,
    ToolResult,
)

#: Reserved scoped secret key the core writes before ``on_api_key_set``.
CORE_API_KEY = "core.api_key"

#: Environment override for the API base URL (read at call time).
BASE_URL_ENV = "CUSTOM_MCP_SENTRY_BASE_URL"
DEFAULT_BASE_URL = "https://sentry.io/api/0"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_OUTPUT_CHARS = 150_000
MAX_LINK_CHARS = 4096
MAX_CURSOR_CHARS = 500

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"

_ISSUE_STATUSES = ("resolved", "unresolved", "ignored", "resolvedInNextRelease")

_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_ISSUE_ID_RE = re.compile(r"[0-9]{1,20}")
_EVENT_ID_RE = re.compile(r"[0-9a-fA-F]{32}")
_STATS_PERIOD_RE = re.compile(r"[0-9]{1,6}[smhdw]")

_LINK_RE = re.compile(r"<([^>]*)>\s*;([^,]*)")
_REL_NEXT_RE = re.compile(r'rel\s*=\s*"next"')
_RESULTS_RE = re.compile(r'results\s*=\s*"(true|false)"')
_CURSOR_RE = re.compile(r'cursor\s*=\s*"([^"]*)"')


class _Fail(Exception):
    """An expected, structured tool failure."""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


# --------------------------------------------------------------------------
# HTTP plumbing
# --------------------------------------------------------------------------


def _base_url() -> str:
    """Return the API base URL from the environment (no trailing slash)."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


def _url(path: str) -> str:
    """Join the configured base URL with a leading-slash API path."""
    return f"{_base_url()}{path}"


def _seg(value: str) -> str:
    """Percent-encode a path segment so it cannot reshape the URL."""
    return quote(value, safe="")


def _request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> requests.Response:
    """Perform one upstream HTTP call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself.
    """
    return requests.request(
        method, url, params=params, json=json, headers=headers, timeout=timeout
    )


def _decode_json(response: Any) -> Any:
    """Return the decoded JSON body, or ``None`` when missing/malformed."""
    try:
        return response.json()
    except ValueError:
        return None


def _next_cursor(response: Any) -> str | None:
    """Extract a bounded ``rel="next"`` cursor from the ``Link`` header.

    Returns ``None`` when the header is absent or carries no next cursor. The
    raw header is never returned to the caller.
    """
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        link = headers.get("Link") or headers.get("link")
    except (AttributeError, TypeError):
        return None
    if not isinstance(link, str) or not link:
        return None
    for _url_part, attrs in _LINK_RE.findall(link[:MAX_LINK_CHARS]):
        if _REL_NEXT_RE.search(attrs):
            results = _RESULTS_RE.search(attrs)
            if results is not None and results.group(1) != "true":
                continue
            match = _CURSOR_RE.search(attrs)
            if match:
                return match.group(1)[:MAX_CURSOR_CHARS]
    return None


def _raise_for_status(code: int) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Sentry rejected the auth token, or it cannot access this resource. "
            "Check the token's scopes and organization.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Sentry resource was not found.")
    if code == 409:
        raise _Fail(_CONFLICT, "Sentry reported a conflict for this request.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Sentry API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Sentry API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"Sentry returned status {code}.")


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 1000) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _opt_str(args: dict[str, Any], key: str, *, max_len: int = 1000) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if not value.strip():
        return None
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _slug_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=100)
    if _SLUG_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a valid Sentry slug.")
    return value


def _issue_id_arg(args: dict[str, Any], key: str = "issue_id") -> str:
    value = _req_str(args, key, max_len=20)
    if _ISSUE_ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a numeric Sentry issue id.")
    return value


def _event_id_arg(args: dict[str, Any], key: str = "event_id") -> str:
    value = _req_str(args, key, max_len=32)
    if _EVENT_ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a 32-character hexadecimal event id.")
    return value


def _version_arg(args: dict[str, Any], key: str = "version") -> str:
    value = _req_str(args, key, max_len=200)
    if any(char in value for char in ("\r", "\n", "\x00")):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _enum_arg(
    args: dict[str, Any], key: str, allowed: tuple[str, ...], default: str | None = None
) -> str:
    value = args.get(key, default)
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _limit_arg(args: dict[str, Any]) -> int:
    """Return a page size clamped to ``1..MAX_LIMIT``."""
    value = args.get("limit", DEFAULT_LIMIT)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be an integer.")
    if value < 1:
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be at least 1.")
    return min(value, MAX_LIMIT)


def _cursor_param(args: dict[str, Any]) -> str | None:
    return _opt_str(args, "cursor", max_len=MAX_CURSOR_CHARS)


def _bound_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = repr(payload)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Narrow the request or paginate with 'cursor'.",
    }


# --------------------------------------------------------------------------
# JSON-Schema fragments (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _b(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _e(desc: str, values: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc}


def _org_prop() -> dict[str, Any]:
    return _s(
        "Organization slug (the segment after /organizations/, e.g. 'my-org').",
        minLength=1,
        maxLength=100,
        pattern="^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$",
    )


def _project_prop() -> dict[str, Any]:
    return _s(
        "Project slug (the segment after /projects/<org>/, e.g. 'backend').",
        minLength=1,
        maxLength=100,
        pattern="^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$",
    )


def _team_prop() -> dict[str, Any]:
    return _s(
        "Team slug, e.g. 'backend-team'.",
        minLength=1,
        maxLength=100,
        pattern="^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$",
    )


def _monitor_prop() -> dict[str, Any]:
    return _s(
        "Cron monitor slug.",
        minLength=1,
        maxLength=100,
        pattern="^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$",
    )


def _issue_prop() -> dict[str, Any]:
    return _s(
        "Numeric Sentry issue id (e.g. '1234567890').",
        minLength=1,
        maxLength=20,
        pattern="^[0-9]+$",
    )


def _event_prop() -> dict[str, Any]:
    return _s(
        "32-character hexadecimal event id.",
        minLength=32,
        maxLength=32,
        pattern="^[0-9a-fA-F]{32}$",
    )


def _version_prop() -> dict[str, Any]:
    return _s(
        "Release version identifier, e.g. '1.2.3' or 'backend@1.2.3'.",
        minLength=1,
        maxLength=200,
    )


def _cursor_prop() -> dict[str, Any]:
    return _s(
        "Opaque pagination cursor taken from a previous call's 'next_cursor' field.",
        minLength=1,
        maxLength=MAX_CURSOR_CHARS,
    )


def _limit_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_LIMIT,
        "default": DEFAULT_LIMIT,
        "description": f"Page size (1-{MAX_LIMIT}, default {DEFAULT_LIMIT}).",
    }


def _maybe_cursor() -> dict[str, Any]:
    return {"cursor": _cursor_prop()}


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Report the auth mode, whether an auth token is stored, the active API base URL "
        "and last observed connection state. Never returns any part of the token.",
        dict,
    ),
    _Tool(
        "list_organizations",
        "List the Sentry organizations the auth token can access.",
        dict,
    ),
    _Tool(
        "list_projects",
        "List the projects of an organization. Paginate with 'cursor'.",
        lambda: {"org_slug": _org_prop(), **_maybe_cursor()},
        ("org_slug",),
    ),
    _Tool(
        "get_project",
        "Get one project by organization and project slug.",
        lambda: {"org_slug": _org_prop(), "project_slug": _project_prop()},
        ("org_slug", "project_slug"),
    ),
    _Tool(
        "list_teams",
        "List the teams of an organization. Paginate with 'cursor'.",
        lambda: {"org_slug": _org_prop(), **_maybe_cursor()},
        ("org_slug",),
    ),
    _Tool(
        "get_team",
        "Get one team by organization and team slug.",
        lambda: {"org_slug": _org_prop(), "team_slug": _team_prop()},
        ("org_slug", "team_slug"),
    ),
    _Tool(
        "list_organization_members",
        "List the members (users) of an organization, including role and pending status. "
        "Paginate with 'cursor'.",
        lambda: {"org_slug": _org_prop(), **_maybe_cursor()},
        ("org_slug",),
    ),
    _Tool(
        "list_issues",
        "List issues in an organization, optionally filtered to one project with a Sentry "
        "search query. Side-effect free. Defaults to Sentry's 'is:unresolved' when no query "
        "is given; 'statsPeriod' is a window such as '24h' or '14d'.",
        lambda: {
            "org_slug": _org_prop(),
            "project_slug": _project_prop(),
            "query": _s(
                "Sentry issue search query, e.g. 'is:unresolved level:error'.",
                maxLength=1000,
            ),
            "statsPeriod": _s(
                "Relative time window such as '24h', '14d' or '30m'.",
                maxLength=10,
                pattern="^[0-9]{1,6}[smhdw]$",
            ),
            "limit": _limit_prop(),
            "cursor": _cursor_prop(),
        },
        ("org_slug",),
    ),
    _Tool(
        "get_issue",
        "Get one issue by organization and numeric issue id (title, status, level, counts, "
        "first/last seen, assignee).",
        lambda: {"org_slug": _org_prop(), "issue_id": _issue_prop()},
        ("org_slug", "issue_id"),
    ),
    _Tool(
        "update_issue",
        "Side effect: change an issue's status, assignee or seen flag. Status changes are "
        "reversible (e.g. reopen with status 'unresolved'); provide at least one field.",
        lambda: {
            "org_slug": _org_prop(),
            "issue_id": _issue_prop(),
            "status": _e("New issue status.", _ISSUE_STATUSES),
            "assignedTo": _s(
                "Assignee user id, username or email; pass an empty string to unassign.",
                maxLength=200,
            ),
            "hasSeen": _b("Mark the issue as seen (or unseen)."),
        },
        ("org_slug", "issue_id"),
    ),
    _Tool(
        "list_issue_events",
        "List the events recorded for an issue (newest first). Paginate with 'cursor'.",
        lambda: {
            "org_slug": _org_prop(),
            "issue_id": _issue_prop(),
            "cursor": _cursor_prop(),
        },
        ("org_slug", "issue_id"),
    ),
    _Tool(
        "get_issue_event",
        "Get one event by organization, project and 32-character event id. Pass an "
        "'event_id' taken from list_issue_events.",
        lambda: {
            "org_slug": _org_prop(),
            "project_slug": _project_prop(),
            "event_id": _event_prop(),
        },
        ("org_slug", "project_slug", "event_id"),
    ),
    _Tool(
        "list_releases",
        "List an organization's releases, optionally filtered to one project. "
        "Paginate with 'cursor'.",
        lambda: {
            "org_slug": _org_prop(),
            "project_slug": _project_prop(),
            "cursor": _cursor_prop(),
        },
        ("org_slug",),
    ),
    _Tool(
        "get_release",
        "Get one release by organization and version, including its projects and stats.",
        lambda: {"org_slug": _org_prop(), "version": _version_prop()},
        ("org_slug", "version"),
    ),
    _Tool(
        "create_release",
        "Side effect: create (or upsert) a release for an organization. Re-running with the "
        "same version updates it rather than duplicating it.",
        lambda: {
            "org_slug": _org_prop(),
            "version": _version_prop(),
            "projects": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 50,
                "description": "Project slugs to associate with the release.",
            },
            "ref": _s("Git ref/commit the release was built from.", maxLength=500),
            "url": _s("URL of the release, e.g. a changelog or deploy page.", maxLength=2000),
            "dateReleased": _s("ISO 8601 time the release was deployed.", maxLength=60),
            "notes": _s("Release notes text.", maxLength=10000),
        },
        ("org_slug", "version"),
    ),
    _Tool(
        "delete_release",
        "DESTRUCTIVE: permanently delete a release by organization and version. "
        "Cannot be undone.",
        lambda: {"org_slug": _org_prop(), "version": _version_prop()},
        ("org_slug", "version"),
    ),
    _Tool(
        "list_project_keys",
        "List the client keys (DSNs) configured for a project, with label, name, active "
        "flag and rate limits.",
        lambda: {"org_slug": _org_prop(), "project_slug": _project_prop()},
        ("org_slug", "project_slug"),
    ),
    _Tool(
        "list_dsns",
        "List the ingest DSN endpoints for a project. DSNs are project configuration, not "
        "the auth token.",
        lambda: {"org_slug": _org_prop(), "project_slug": _project_prop()},
        ("org_slug", "project_slug"),
    ),
    _Tool(
        "list_alert_rules",
        "List an organization's alert rules (issue alert rules) with their status and "
        "frequency. Paginate with 'cursor'.",
        lambda: {"org_slug": _org_prop(), **_maybe_cursor()},
        ("org_slug",),
    ),
    _Tool(
        "list_monitors",
        "List an organization's cron monitors. Paginate with 'cursor'.",
        lambda: {"org_slug": _org_prop(), **_maybe_cursor()},
        ("org_slug",),
    ),
    _Tool(
        "get_monitor",
        "Get one cron monitor by organization and monitor slug (schedule, status, "
        "check-ins).",
        lambda: {"org_slug": _org_prop(), "monitor_slug": _monitor_prop()},
        ("org_slug", "monitor_slug"),
    ),
    _Tool(
        "list_organization_repos",
        "List the source-code repositories connected to an organization. "
        "Paginate with 'cursor'.",
        lambda: {"org_slug": _org_prop(), **_maybe_cursor()},
        ("org_slug",),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class SentryPlugin(MCPPlugin):
    """Sentry connector backed by one stored auth token."""

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._statuses: dict[str, Status] = {}

    # --- required methods --------------------------------------------

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.API_KEY]

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name=spec.name,
                description=spec.description,
                input_schema={
                    "type": "object",
                    "properties": spec.props(),
                    "required": list(spec.required),
                    "additionalProperties": False,
                },
            )
            for spec in _TOOLS
        ]

    def connect(self) -> ConnectResult:
        if self._token() is None:
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return ConnectResult(status=Status.NOT_CONNECTED, message="No Sentry auth token.")
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored Sentry auth token.",
            Status.AUTH_EXPIRED: "Sentry rejected the auth token.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "Sentry is unavailable.")
        )

    def ping(self) -> Status:
        if self._token() is None:
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return Status.NOT_CONNECTED
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        return status

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if name not in _TOOL_NAMES:
            return ToolResult.failure(_NOT_FOUND, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            return ToolResult.failure(_INVALID_ARGUMENTS, "Arguments must be an object.")
        try:
            handler = getattr(self, f"_tool_{name}")
            result = handler(args)
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)
        return ToolResult.success(_bound_output(result))

    # --- credential helpers ------------------------------------------

    def _token(self) -> str | None:
        token = self.ctx.secrets.get(CORE_API_KEY)
        return token if isinstance(token, str) and token else None

    def _require_token(self) -> str:
        token = self._token()
        if token is None:
            raise _Fail(_AUTH_EXPIRED, "No Sentry auth token is stored. Connect the plugin.")
        return token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._require_token()}",
            "Accept": "application/json",
        }

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        try:
            response = _request(
                "GET",
                _url("/organizations/"),
                headers=self._headers(),
                timeout=PROBE_TIMEOUT,
            )
            code = int(response.status_code)
        except requests.RequestException:
            return Status.ERROR
        if 200 <= code < 300:
            return Status.CONNECTED
        if code in (401, 403):
            return Status.AUTH_EXPIRED
        return Status.ERROR

    # --- upstream plumbing -------------------------------------------

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        try:
            response = _request(
                method,
                _url(path),
                params=params,
                json=json_body,
                headers=self._headers(),
                timeout=HTTP_TIMEOUT,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Sentry is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(code)
        return response

    def _read(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if body is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Sentry returned an invalid response.", True)
        return body

    def _read_page(
        self, path: str, params: dict[str, Any] | None = None
    ) -> tuple[list[Any], str | None]:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if body is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Sentry returned an invalid response.", True)
        items = body if isinstance(body, list) else []
        return items, _next_cursor(response)

    def _write(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        response = self._send(method, path, json_body=json_body)
        body = _decode_json(response)
        if body is None:
            if allow_empty:
                return {}
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Sentry returned an invalid response.", True)
        return body if isinstance(body, dict) else {"data": body}

    def _list(
        self, key: str, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        items, cursor = self._read_page(path, params)
        return {key: items, "count": len(items), "next_cursor": cursor}

    # --- handlers: organization / project / team ---------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "mode": AuthMode.API_KEY.value,
            "connected": self._token() is not None and self._statuses.get(
                self.ctx.account_id, Status.NOT_CONNECTED
            ) is Status.CONNECTED,
            "credential_present": self._token() is not None,
            "base_url": _base_url(),
        }

    def _tool_list_organizations(self, args: dict[str, Any]) -> dict[str, Any]:
        items, cursor = self._read_page("/organizations/")
        return {"organizations": items, "count": len(items), "next_cursor": cursor}

    def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        params: dict[str, Any] = {}
        cursor = _cursor_param(args)
        if cursor is not None:
            params["cursor"] = cursor
        return self._list("projects", f"/organizations/{_seg(org)}/projects/", params)

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        project = _slug_arg(args, "project_slug")
        return {"project": self._read(f"/projects/{_seg(org)}/{_seg(project)}/")}

    def _tool_list_teams(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        params: dict[str, Any] = {}
        cursor = _cursor_param(args)
        if cursor is not None:
            params["cursor"] = cursor
        return self._list("teams", f"/organizations/{_seg(org)}/teams/", params)

    def _tool_get_team(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        team = _slug_arg(args, "team_slug")
        return {"team": self._read(f"/teams/{_seg(org)}/{_seg(team)}/")}

    def _tool_list_organization_members(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        params: dict[str, Any] = {}
        cursor = _cursor_param(args)
        if cursor is not None:
            params["cursor"] = cursor
        return self._list("members", f"/organizations/{_seg(org)}/members/", params)

    # --- handlers: issues / events -----------------------------------

    def _tool_list_issues(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        limit = _limit_arg(args)
        params: dict[str, Any] = {"limit": limit}
        project = _opt_str(args, "project_slug", max_len=100)
        if project is not None:
            if _SLUG_RE.fullmatch(project) is None:
                raise _Fail(_INVALID_ARGUMENTS, "'project_slug' must be a valid Sentry slug.")
            params["project"] = project
        query = _opt_str(args, "query", max_len=1000)
        if query is not None:
            params["query"] = query
        period = _opt_str(args, "statsPeriod", max_len=10)
        if period is not None:
            if _STATS_PERIOD_RE.fullmatch(period) is None:
                raise _Fail(_INVALID_ARGUMENTS, "'statsPeriod' must look like '24h' or '14d'.")
            params["statsPeriod"] = period
        cursor = _cursor_param(args)
        if cursor is not None:
            params["cursor"] = cursor
        items, next_cursor = self._read_page(f"/organizations/{_seg(org)}/issues/", params)
        return {
            "issues": items,
            "count": len(items),
            "limit": limit,
            "next_cursor": next_cursor,
        }

    def _tool_get_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        issue = _issue_id_arg(args, "issue_id")
        return {"issue": self._read(f"/organizations/{_seg(org)}/issues/{_seg(issue)}/")}

    def _tool_update_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        issue = _issue_id_arg(args, "issue_id")
        body: dict[str, Any] = {}
        if args.get("status") is not None:
            body["status"] = _enum_arg(args, "status", _ISSUE_STATUSES)
        if args.get("assignedTo") is not None:
            assigned = args.get("assignedTo")
            if not isinstance(assigned, str) or len(assigned) > 200:
                raise _Fail(_INVALID_ARGUMENTS, "'assignedTo' must be a short string.")
            if "\r" in assigned or "\n" in assigned:
                raise _Fail(_INVALID_ARGUMENTS, "'assignedTo' must not contain newlines.")
            body["assignedTo"] = assigned
        if args.get("hasSeen") is not None:
            body["hasSeen"] = _bool_arg(args, "hasSeen", False)
        if not body:
            raise _Fail(
                _INVALID_ARGUMENTS, "Provide at least one of: status, assignedTo, hasSeen."
            )
        path = f"/organizations/{_seg(org)}/issues/{_seg(issue)}/"
        return {"issue": self._write("PUT", path, json_body=body)}

    def _tool_list_issue_events(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        issue = _issue_id_arg(args, "issue_id")
        params: dict[str, Any] = {}
        cursor = _cursor_param(args)
        if cursor is not None:
            params["cursor"] = cursor
        items, next_cursor = self._read_page(
            f"/organizations/{_seg(org)}/issues/{_seg(issue)}/events/", params
        )
        return {"events": items, "count": len(items), "next_cursor": next_cursor}

    def _tool_get_issue_event(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        project = _slug_arg(args, "project_slug")
        event = _event_id_arg(args, "event_id")
        path = f"/projects/{_seg(org)}/{_seg(project)}/events/{_seg(event)}/"
        return {"event": self._read(path)}

    # --- handlers: releases ------------------------------------------

    def _tool_list_releases(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        params: dict[str, Any] = {}
        project = _opt_str(args, "project_slug", max_len=100)
        if project is not None:
            if _SLUG_RE.fullmatch(project) is None:
                raise _Fail(_INVALID_ARGUMENTS, "'project_slug' must be a valid Sentry slug.")
            params["project"] = project
        cursor = _cursor_param(args)
        if cursor is not None:
            params["cursor"] = cursor
        items, next_cursor = self._read_page(
            f"/organizations/{_seg(org)}/releases/", params
        )
        return {"releases": items, "count": len(items), "next_cursor": next_cursor}

    def _tool_get_release(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        version = _version_arg(args, "version")
        return {"release": self._read(f"/organizations/{_seg(org)}/releases/{_seg(version)}/")}

    def _tool_create_release(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        version = _version_arg(args, "version")
        body: dict[str, Any] = {"version": version}
        projects = args.get("projects")
        if projects is not None:
            if (
                not isinstance(projects, list)
                or not 1 <= len(projects) <= 50
                or not all(isinstance(p, str) and _SLUG_RE.fullmatch(p) for p in projects)
            ):
                raise _Fail(_INVALID_ARGUMENTS, "'projects' must hold 1-50 project slugs.")
            body["projects"] = list(projects)
        mapping = {
            "ref": ("ref", 500),
            "url": ("url", 2000),
            "dateReleased": ("dateReleased", 60),
            "notes": ("notes", 10000),
        }
        for arg, (field, limit) in mapping.items():
            value = _opt_str(args, arg, max_len=limit)
            if value is not None:
                body[field] = value
        path = f"/organizations/{_seg(org)}/releases/"
        return {"release": self._write("POST", path, json_body=body)}

    def _tool_delete_release(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        version = _version_arg(args, "version")
        path = f"/organizations/{_seg(org)}/releases/{_seg(version)}/"
        self._write("DELETE", path, allow_empty=True)
        return {"deleted": True, "version": version}

    # --- handlers: keys / DSNs ---------------------------------------

    def _tool_list_project_keys(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        project = _slug_arg(args, "project_slug")
        items, cursor = self._read_page(f"/projects/{_seg(org)}/{_seg(project)}/keys/")
        return {"keys": items, "count": len(items), "next_cursor": cursor}

    def _tool_list_dsns(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        project = _slug_arg(args, "project_slug")
        items, cursor = self._read_page(f"/projects/{_seg(org)}/{_seg(project)}/keys/")
        dsns: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            dsn = item.get("dsn")
            dsns.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "isActive": item.get("isActive"),
                    "dsn": dsn if isinstance(dsn, dict) else None,
                }
            )
        return {"dsns": dsns, "count": len(dsns), "next_cursor": cursor}

    # --- handlers: alert rules / monitors / repos --------------------

    def _tool_list_alert_rules(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        params: dict[str, Any] = {}
        cursor = _cursor_param(args)
        if cursor is not None:
            params["cursor"] = cursor
        return self._list("alert_rules", f"/organizations/{_seg(org)}/alert-rules/", params)

    def _tool_list_monitors(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        params: dict[str, Any] = {}
        cursor = _cursor_param(args)
        if cursor is not None:
            params["cursor"] = cursor
        return self._list("monitors", f"/organizations/{_seg(org)}/monitors/", params)

    def _tool_get_monitor(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        monitor = _slug_arg(args, "monitor_slug")
        return {"monitor": self._read(f"/organizations/{_seg(org)}/monitors/{_seg(monitor)}/")}

    def _tool_list_organization_repos(self, args: dict[str, Any]) -> dict[str, Any]:
        org = _slug_arg(args, "org_slug")
        params: dict[str, Any] = {}
        cursor = _cursor_param(args)
        if cursor is not None:
            params["cursor"] = cursor
        return self._list("repos", f"/organizations/{_seg(org)}/repos/", params)
