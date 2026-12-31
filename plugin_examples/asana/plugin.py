"""Asana connector plugin (Personal Access Token via the ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_asana`` and
resolves ``AsanaPlugin`` from the manifest entry ``plugin:AsanaPlugin``. It
advertises only ``api_key`` auth: the owner supplies an Asana **Personal Access
Token**, the core stores it at ``core.api_key`` and this plugin sends it as:

    Authorization: Bearer <token>

All requests target the Asana API v1.0, ``https://app.asana.com/api/1.0`` by
default, overridable with ``CUSTOM_MCP_ASANA_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout.
* Every numeric gid is validated against ``^[0-9]{1,32}$`` and every path
  segment is quoted with ``urllib.parse.quote(value, safe="")``.
* Asana wraps responses in ``{"data": ...}`` and paginates with
  ``{"next": {"offset": "...", "uri": "..."}}``. Only the bounded
  ``next_offset`` string is returned; the raw ``next.uri`` is never echoed.
* Upstream error bodies (``{"errors": [...]}``) are never echoed; failures use
  fixed safe summaries.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool`
  turns them into ``ToolResult.failure``. No credential is ever put in a result,
  a log line, a storage value or instance state.
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import quote

import requests

from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    Status,
    Tool,
    ToolResult,
)

#: Reserved scoped secret key the core writes before ``on_api_key_set``.
CORE_API_KEY = "core.api_key"

#: Environment override for the API base URL (read at call time).
BASE_URL_ENV = "CUSTOM_MCP_ASANA_BASE_URL"
DEFAULT_BASE_URL = "https://app.asana.com/api/1.0"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_OUTPUT_CHARS = 150_000
MAX_OFFSET_CHARS = 500

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"

_GID_RE = re.compile(r"[0-9]{1,32}")
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_COMPLETED_SINCE_RE = re.compile(
    r"(?:now|[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?)"
)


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


def _next_offset(body: Any) -> str | None:
    """Return a bounded ``next.offset`` string, never the raw ``next.uri``."""
    if not isinstance(body, dict):
        return None
    nxt = body.get("next")
    if not isinstance(nxt, dict):
        return None
    offset = nxt.get("offset")
    if not isinstance(offset, str) or not offset:
        return None
    return offset[:MAX_OFFSET_CHARS]


def _raise_for_status(code: int) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Asana rejected the Personal Access Token, or it cannot access this "
            "resource. Check the token and its workspace permissions.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Asana resource was not found.")
    if code == 409:
        raise _Fail(_CONFLICT, "Asana reported a conflict for this request.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Asana API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Asana API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"Asana returned status {code}.")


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


def _req_text(args: dict[str, Any], key: str, *, max_len: int) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _opt_text(args: dict[str, Any], key: str, *, max_len: int) -> str | None:
    if args.get(key) is None:
        return None
    value = args.get(key)
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _gid_value(value: Any, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > 32 or _GID_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be a numeric Asana gid (1-32 digits)."
        )
    return value


def _gid_arg(args: dict[str, Any], key: str) -> str:
    return _gid_value(args.get(key), key)


def _opt_gid(args: dict[str, Any], key: str) -> str | None:
    if args.get(key) is None:
        return None
    return _gid_value(args.get(key), key)


def _opt_bool(args: dict[str, Any], key: str) -> bool | None:
    if args.get(key) is None:
        return None
    value = args.get(key)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _assignee_arg(args: dict[str, Any], key: str = "assignee") -> str | None:
    value = _opt_str(args, key, max_len=200)
    if value is None:
        return None
    if any(char in value for char in ("\r", "\n", "\x00")):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _due_on_arg(args: dict[str, Any], key: str = "due_on") -> str | None:
    if args.get(key) is None:
        return None
    value = args.get(key)
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be a date in YYYY-MM-DD format."
        )
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be a valid calendar date in YYYY-MM-DD format."
        ) from exc
    return value


def _completed_since_arg(args: dict[str, Any], key: str = "completed_since") -> str | None:
    value = _opt_str(args, key, max_len=64)
    if value is None:
        return None
    if _COMPLETED_SINCE_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be 'now' or an ISO 8601 date/date-time.",
        )
    return value


def _projects_arg(args: dict[str, Any], key: str = "projects") -> list[str] | None:
    if args.get(key) is None:
        return None
    value = args.get(key)
    if not isinstance(value, list) or not 1 <= len(value) <= 100:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a list of 1-100 project gids.")
    projects: list[str] = []
    for item in value:
        if not isinstance(item, str) or _GID_RE.fullmatch(item) is None or len(item) > 32:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{key}' must contain only numeric Asana project gids.",
            )
        projects.append(item)
    return projects


def _limit_arg(args: dict[str, Any]) -> int:
    """Return a page size clamped to ``1..MAX_LIMIT``."""
    value = args.get("limit", DEFAULT_LIMIT)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be an integer.")
    if value < 1:
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be at least 1.")
    return min(value, MAX_LIMIT)


def _offset_arg(args: dict[str, Any]) -> str | None:
    value = _opt_str(args, "offset", max_len=MAX_OFFSET_CHARS)
    if value is None:
        return None
    if any(char in value for char in ("\r", "\n", "\x00")):
        raise _Fail(_INVALID_ARGUMENTS, "'offset' contains unsupported characters.")
    return value


def _pagination_params(args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    limit = _limit_arg(args)
    params: dict[str, Any] = {"limit": limit}
    offset = _offset_arg(args)
    if offset is not None:
        params["offset"] = offset
    return limit, params


def _bound_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = repr(payload)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Narrow the request or paginate with 'offset'.",
    }


# --------------------------------------------------------------------------
# JSON-Schema fragments (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _gid_prop(desc: str) -> dict[str, Any]:
    return _s(
        desc,
        minLength=1,
        maxLength=32,
        pattern="^[0-9]{1,32}$",
    )


def _text_prop(desc: str, *, max_len: int) -> dict[str, Any]:
    return _s(desc, minLength=1, maxLength=max_len)


def _opt_text_prop(desc: str, *, max_len: int) -> dict[str, Any]:
    return _s(desc, maxLength=max_len)


def _bool_prop(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _due_on_prop() -> dict[str, Any]:
    return _s(
        "Due date in YYYY-MM-DD format.",
        minLength=10,
        maxLength=10,
        pattern="^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
    )


def _assignee_prop(desc: str) -> dict[str, Any]:
    return _s(desc, minLength=1, maxLength=200)


def _completed_since_prop() -> dict[str, Any]:
    return _s(
        "Only return tasks completed after this time: 'now' or an ISO 8601 "
        "date/date-time (e.g. '2026-01-15T00:00:00Z').",
        minLength=1,
        maxLength=64,
        pattern=(
            "^(?:now|[0-9]{4}-[0-9]{2}-[0-9]{2}"
            "(?:T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\\.[0-9]+)?"
            "(?:Z|[+-][0-9]{2}:[0-9]{2})?)?)$"
        ),
    )


def _limit_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_LIMIT,
        "default": DEFAULT_LIMIT,
        "description": f"Page size (1-{MAX_LIMIT}, default {DEFAULT_LIMIT}).",
    }


def _offset_prop() -> dict[str, Any]:
    return _s(
        "Opaque pagination offset taken from a previous call's 'next_offset' field.",
        minLength=1,
        maxLength=MAX_OFFSET_CHARS,
    )


def _workspace_prop() -> dict[str, Any]:
    return _gid_prop("Numeric Asana workspace gid.")


def _project_gid_prop() -> dict[str, Any]:
    return _gid_prop("Numeric Asana project gid.")


def _task_gid_prop() -> dict[str, Any]:
    return _gid_prop("Numeric Asana task gid.")


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()
    constraints: Callable[[], dict[str, Any]] | None = None


def _list_tasks_constraints() -> dict[str, Any]:
    return {
        "anyOf": [
            {"required": ["project"]},
            {"required": ["workspace", "assignee"]},
            {"required": ["workspace", "section"]},
        ]
    }


def _create_task_constraints() -> dict[str, Any]:
    return {
        "anyOf": [
            {"required": ["workspace"]},
            {"required": ["projects"]},
        ]
    }


def _update_task_constraints() -> dict[str, Any]:
    return {
        "anyOf": [
            {"required": ["name"]},
            {"required": ["notes"]},
            {"required": ["completed"]},
            {"required": ["assignee"]},
            {"required": ["due_on"]},
        ]
    }


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Get the authenticated Asana user (safe subset: gid, name, email) plus auth "
        "mode, credential presence and API base URL. Never returns the token.",
        dict,
    ),
    _Tool(
        "list_workspaces",
        "List the Asana workspaces the token can access.",
        dict,
    ),
    _Tool(
        "list_projects",
        "List projects in a workspace. Optionally include archived projects and "
        "paginate with 'offset' and 'limit' (1-100, default 25).",
        lambda: {
            "workspace": _workspace_prop(),
            "archived": _bool_prop("Include archived projects when true."),
            "limit": _limit_prop(),
            "offset": _offset_prop(),
        },
        ("workspace",),
    ),
    _Tool(
        "get_project",
        "Get one project by its numeric Asana project gid.",
        lambda: {"project_gid": _project_gid_prop()},
        ("project_gid",),
    ),
    _Tool(
        "list_tasks",
        "List tasks. Provide either 'project', or 'workspace' together with 'assignee' "
        "or 'section'. Optional 'completed_since' ('now' or ISO 8601), 'limit' "
        "(1-100, default 25) and 'offset'. Paginate with 'next_offset'.",
        lambda: {
            "project": _gid_prop("Numeric Asana project gid to list tasks from."),
            "workspace": _workspace_prop(),
            "assignee": _assignee_prop(
                "Assignee filter: numeric user gid, email address, or 'me'."
            ),
            "section": _gid_prop("Numeric Asana section gid to list tasks from."),
            "completed_since": _completed_since_prop(),
            "limit": _limit_prop(),
            "offset": _offset_prop(),
        },
        (),
        _list_tasks_constraints,
    ),
    _Tool(
        "get_task",
        "Get one task by its numeric Asana task gid.",
        lambda: {"task_gid": _task_gid_prop()},
        ("task_gid",),
    ),
    _Tool(
        "create_task",
        "Side effect: create a task. Requires 'name' and either 'workspace' or "
        "'projects'. Optional notes, assignee (gid, email or 'me'), due_on "
        "(YYYY-MM-DD) and completed.",
        lambda: {
            "name": _text_prop("Task name.", max_len=500),
            "notes": _opt_text_prop("Task notes/description.", max_len=10000),
            "workspace": _workspace_prop(),
            "projects": {
                "type": "array",
                "items": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 32,
                    "pattern": "^[0-9]{1,32}$",
                },
                "minItems": 1,
                "maxItems": 100,
                "description": "Numeric Asana project gids to add the task to.",
            },
            "assignee": _assignee_prop("Assignee user gid, email address, or 'me'."),
            "due_on": _due_on_prop(),
            "completed": _bool_prop("Whether the task is already completed."),
        },
        ("name",),
        _create_task_constraints,
    ),
    _Tool(
        "update_task",
        "Side effect: update a task's name, notes, completed flag, assignee or due_on. "
        "Provide at least one field to change. Use delete_task to remove a task.",
        lambda: {
            "task_gid": _task_gid_prop(),
            "name": _text_prop("New task name.", max_len=500),
            "notes": _opt_text_prop("New task notes/description.", max_len=10000),
            "completed": _bool_prop("Mark the task completed (true) or incomplete (false)."),
            "assignee": _assignee_prop("Assignee user gid, email address, or 'me'."),
            "due_on": _due_on_prop(),
        },
        ("task_gid",),
        _update_task_constraints,
    ),
    _Tool(
        "delete_task",
        "DESTRUCTIVE: permanently delete a task by its numeric Asana task gid. "
        "Cannot be undone.",
        lambda: {"task_gid": _task_gid_prop()},
        ("task_gid",),
    ),
    _Tool(
        "list_stories",
        "List stories/comments on a task, newest first. Paginate with 'offset' and "
        "'limit' (1-100, default 25).",
        lambda: {
            "task_gid": _task_gid_prop(),
            "limit": _limit_prop(),
            "offset": _offset_prop(),
        },
        ("task_gid",),
    ),
    _Tool(
        "add_comment",
        "Side effect: add a comment (story) to a task. Requires task_gid and "
        "non-empty text.",
        lambda: {
            "task_gid": _task_gid_prop(),
            "text": _text_prop("Comment text to post on the task.", max_len=10000),
        },
        ("task_gid", "text"),
    ),
    _Tool(
        "list_users",
        "List users in a workspace. Paginate with 'offset' and 'limit' (1-100, "
        "default 25).",
        lambda: {
            "workspace": _workspace_prop(),
            "limit": _limit_prop(),
            "offset": _offset_prop(),
        },
        ("workspace",),
    ),
    _Tool(
        "list_teams",
        "List teams in a workspace. Paginate with 'offset' and 'limit' (1-100, "
        "default 25).",
        lambda: {
            "workspace": _workspace_prop(),
            "limit": _limit_prop(),
            "offset": _offset_prop(),
        },
        ("workspace",),
    ),
    _Tool(
        "list_sections",
        "List sections in a project. Paginate with 'offset' and 'limit' (1-100, "
        "default 25).",
        lambda: {
            "project_gid": _project_gid_prop(),
            "limit": _limit_prop(),
            "offset": _offset_prop(),
        },
        ("project_gid",),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class AsanaPlugin(MCPPlugin):
    """Asana connector backed by one stored Personal Access Token."""

    # --- required methods --------------------------------------------

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.API_KEY]

    def list_tools(self) -> list[Tool]:
        tools: list[Tool] = []
        for spec in _TOOLS:
            schema: dict[str, Any] = {
                "type": "object",
                "properties": spec.props(),
                "required": list(spec.required),
                "additionalProperties": False,
            }
            if spec.constraints is not None:
                schema.update(spec.constraints())
            tools.append(
                Tool(name=spec.name, description=spec.description, input_schema=schema)
            )
        return tools

    def connect(self) -> ConnectResult:
        if self._token() is None:
            return ConnectResult(
                status=Status.NOT_CONNECTED, message="No Asana Personal Access Token."
            )
        status = self._probe()
        messages = {
            Status.CONNECTED: "Connected with the stored Asana Personal Access Token.",
            Status.AUTH_EXPIRED: "Asana rejected the Personal Access Token.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "Asana is unavailable.")
        )

    def ping(self) -> Status:
        if self._token() is None:
            return Status.NOT_CONNECTED
        return self._probe()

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
            raise _Fail(
                _AUTH_EXPIRED,
                "No Asana Personal Access Token is stored. Connect the plugin.",
            )
        return token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._require_token()}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        try:
            response = _request(
                "GET",
                _url("/users/me"),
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
        headers = self._headers()
        try:
            response = _request(
                method,
                _url(path),
                params=params,
                json=json_body,
                headers=headers,
                timeout=HTTP_TIMEOUT,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Asana is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(code)
        return response

    def _read_object(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Asana returned an invalid response.", True)
        data = body.get("data")
        if not isinstance(data, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Asana returned an invalid response.", True)
        return data

    def _read_list(
        self, path: str, params: dict[str, Any] | None = None
    ) -> tuple[list[Any], str | None]:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Asana returned an invalid response.", True)
        data = body.get("data")
        if not isinstance(data, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Asana returned an invalid response.", True)
        return data, _next_offset(body)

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
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Asana returned an invalid response.", True)
        if not isinstance(body, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Asana returned an invalid response.", True)
        data = body.get("data")
        if data is None and allow_empty:
            return {}
        if not isinstance(data, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Asana returned an invalid response.", True)
        return data

    def _list_result(
        self,
        key: str,
        path: str,
        params: dict[str, Any],
        limit: int,
    ) -> dict[str, Any]:
        items, next_offset = self._read_list(path, params)
        return {
            key: items,
            "count": len(items),
            "limit": limit,
            "next_offset": next_offset,
        }

    # --- handlers: account / workspaces ------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        user = self._read_object("/users/me")
        safe_user: dict[str, str] = {}
        for field in ("gid", "name", "email"):
            value = user.get(field)
            if isinstance(value, str):
                safe_user[field] = value
        return {
            "user": safe_user,
            "mode": AuthMode.API_KEY.value,
            "credential_present": self._token() is not None,
            "base_url": _base_url(),
        }

    def _tool_list_workspaces(self, args: dict[str, Any]) -> dict[str, Any]:
        items, next_offset = self._read_list("/workspaces")
        return {"workspaces": items, "count": len(items), "next_offset": next_offset}

    # --- handlers: projects ------------------------------------------

    def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        workspace = _gid_arg(args, "workspace")
        archived = _opt_bool(args, "archived")
        limit, params = _pagination_params(args)
        if archived is not None:
            params["archived"] = "true" if archived else "false"
        return self._list_result(
            "projects", f"/workspaces/{_seg(workspace)}/projects", params, limit
        )

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project_gid = _gid_arg(args, "project_gid")
        return {"project": self._read_object(f"/projects/{_seg(project_gid)}")}

    # --- handlers: tasks ---------------------------------------------

    def _tool_list_tasks(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _opt_gid(args, "project")
        workspace = _opt_gid(args, "workspace")
        assignee = _assignee_arg(args)
        section = _opt_gid(args, "section")
        completed_since = _completed_since_arg(args)
        limit, params = _pagination_params(args)
        if project is not None:
            params["project"] = project
        else:
            if workspace is None or (assignee is None and section is None):
                raise _Fail(
                    _INVALID_ARGUMENTS,
                    "Provide either 'project', or 'workspace' with 'assignee' or "
                    "'section'.",
                )
            params["workspace"] = workspace
            if assignee is not None:
                params["assignee"] = assignee
            if section is not None:
                params["section"] = section
        if completed_since is not None:
            params["completed_since"] = completed_since
        return self._list_result("tasks", "/tasks", params, limit)

    def _tool_get_task(self, args: dict[str, Any]) -> dict[str, Any]:
        task_gid = _gid_arg(args, "task_gid")
        return {"task": self._read_object(f"/tasks/{_seg(task_gid)}")}

    def _tool_create_task(self, args: dict[str, Any]) -> dict[str, Any]:
        name = _req_text(args, "name", max_len=500)
        notes = _opt_text(args, "notes", max_len=10000)
        workspace = _opt_gid(args, "workspace")
        projects = _projects_arg(args)
        assignee = _assignee_arg(args)
        due_on = _due_on_arg(args)
        completed = _opt_bool(args, "completed")
        if workspace is None and projects is None:
            raise _Fail(
                _INVALID_ARGUMENTS, "Provide either 'workspace' or 'projects'."
            )
        body: dict[str, Any] = {"name": name}
        if notes is not None:
            body["notes"] = notes
        if workspace is not None:
            body["workspace"] = workspace
        if projects is not None:
            body["projects"] = projects
        if assignee is not None:
            body["assignee"] = assignee
        if due_on is not None:
            body["due_on"] = due_on
        if completed is not None:
            body["completed"] = completed
        task = self._write("POST", "/tasks", json_body={"data": body})
        return {"task": task}

    def _tool_update_task(self, args: dict[str, Any]) -> dict[str, Any]:
        task_gid = _gid_arg(args, "task_gid")
        body: dict[str, Any] = {}
        name = _opt_text(args, "name", max_len=500)
        if name is not None:
            if not name.strip():
                raise _Fail(_INVALID_ARGUMENTS, "'name' must be a non-empty string.")
            body["name"] = name
        notes = _opt_text(args, "notes", max_len=10000)
        if notes is not None:
            body["notes"] = notes
        completed = _opt_bool(args, "completed")
        if completed is not None:
            body["completed"] = completed
        assignee = _assignee_arg(args)
        if assignee is not None:
            body["assignee"] = assignee
        due_on = _due_on_arg(args)
        if due_on is not None:
            body["due_on"] = due_on
        if not body:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide at least one of: name, notes, completed, assignee, due_on.",
            )
        task = self._write(
            "PUT", f"/tasks/{_seg(task_gid)}", json_body={"data": body}
        )
        return {"task": task}

    def _tool_delete_task(self, args: dict[str, Any]) -> dict[str, Any]:
        task_gid = _gid_arg(args, "task_gid")
        self._write("DELETE", f"/tasks/{_seg(task_gid)}", allow_empty=True)
        return {"deleted": True, "task_gid": task_gid}

    # --- handlers: stories / comments --------------------------------

    def _tool_list_stories(self, args: dict[str, Any]) -> dict[str, Any]:
        task_gid = _gid_arg(args, "task_gid")
        limit, params = _pagination_params(args)
        return self._list_result(
            "stories", f"/tasks/{_seg(task_gid)}/stories", params, limit
        )

    def _tool_add_comment(self, args: dict[str, Any]) -> dict[str, Any]:
        task_gid = _gid_arg(args, "task_gid")
        text = _req_text(args, "text", max_len=10000)
        story = self._write(
            "POST",
            f"/tasks/{_seg(task_gid)}/stories",
            json_body={"data": {"text": text}},
        )
        return {"story": story}

    # --- handlers: users / teams / sections --------------------------

    def _tool_list_users(self, args: dict[str, Any]) -> dict[str, Any]:
        workspace = _gid_arg(args, "workspace")
        limit, params = _pagination_params(args)
        return self._list_result(
            "users", f"/workspaces/{_seg(workspace)}/users", params, limit
        )

    def _tool_list_teams(self, args: dict[str, Any]) -> dict[str, Any]:
        workspace = _gid_arg(args, "workspace")
        limit, params = _pagination_params(args)
        return self._list_result(
            "teams", f"/workspaces/{_seg(workspace)}/teams", params, limit
        )

    def _tool_list_sections(self, args: dict[str, Any]) -> dict[str, Any]:
        project_gid = _gid_arg(args, "project_gid")
        limit, params = _pagination_params(args)
        return self._list_result(
            "sections", f"/projects/{_seg(project_gid)}/sections", params, limit
        )
