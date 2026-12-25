"""Render connector plugin (Render API key auth).

The host loads this module as the isolated package ``mcp_plugin_render`` and
resolves ``RenderPlugin`` from the manifest entry ``plugin:RenderPlugin``. It
advertises only ``api_key`` auth: the owner supplies one Render API key, the core
stores it at ``core.api_key`` and this plugin sends it as

* ``Authorization: Bearer <token>`` and
* ``Accept: application/json``

to the Render REST API v1 (``https://api.render.com/v1``). The base URL can be
overridden with ``CUSTOM_MCP_RENDER_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through :func:`_request` so tests can
  monkeypatch exactly one symbol, and every call has a finite timeout.
* User supplied values used in a URL path are validated against a strict regex
  and quoted with ``urllib.parse.quote(value, safe="")``.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool` turns
  them into ``ToolResult.failure``. No API key is ever put in a result, log line,
  description, schema or storage value.
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
"""

from __future__ import annotations

import json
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
BASE_URL_ENV = "CUSTOM_MCP_RENDER_BASE_URL"
DEFAULT_BASE_URL = "https://api.render.com/v1"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: Render list pagination bounds.
DEFAULT_LIMIT = 20
MAX_LIMIT = 100

#: Keep one tool result bounded so it cannot flood the caller.
MAX_OUTPUT_CHARS = 150_000

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

#: Render ids look like ``srv-...`` / ``dep-...`` / ``dpg-...`` / ``prj-...``.
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_DOMAIN_RE = re.compile(r"[A-Za-z0-9.-]{1,253}")
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,255}")
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ][0-9:.+Zz-]{1,40})?")

_SERVICE_TYPES = (
    "web_service",
    "private_service",
    "background_worker",
    "cron_job",
    "static_site",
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
    """Return the Render API base URL without a trailing slash."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


def _url(path: str) -> str:
    """Join the current base URL with an API path."""
    return f"{_base_url()}{path}"


def _headers(token: str) -> dict[str, str]:
    """Return the upstream headers carrying the bearer credential."""
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }


def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    json: Any = None,
    timeout: float = HTTP_TIMEOUT,
) -> requests.Response:
    """Perform one upstream HTTP call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself.
    """
    return requests.request(
        method,
        url,
        params=params,
        json=json,
        headers=headers,
        timeout=timeout,
    )


def _decode_payload(response: Any) -> Any:
    """Return the JSON body, or ``None`` when it is missing/malformed."""
    try:
        return response.json()
    except ValueError:
        return None


def _raise_for_status(code: int) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Render rejected the API key, or it cannot access this resource.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Render resource was not found.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Render API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Render API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"Render returned an unexpected status ({code}).")


def _quote(value: str) -> str:
    """Quote one URL path segment so it cannot reshape the request."""
    return quote(value, safe="")


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------


def _reject_control(value: str, key: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must not contain control characters."
        )


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 200) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters."
        )
    _reject_control(value, key)
    return value


def _opt_str(args: dict[str, Any], key: str, *, max_len: int = 200) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if not value.strip():
        return None
    if len(value) > max_len:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters."
        )
    _reject_control(value, key)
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
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}."
        )
    return value


def _limit_arg(args: dict[str, Any], default: int = DEFAULT_LIMIT) -> int:
    value = args.get("limit", default)
    if value is None:
        value = default
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be an integer.")
    if value < 1:
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be at least 1.")
    return min(value, MAX_LIMIT)


def _id_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=128)
    if _ID_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Render id (letters, digits, '-', '_').",
        )
    return value


def _domain_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=253)
    if (
        _DOMAIN_RE.fullmatch(value) is None
        or value.startswith(".")
        or value.endswith(".")
        or ".." in value
    ):
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a domain name or a Render custom-domain id.",
        )
    return value


def _env_key_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=256)
    if _ENV_KEY_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be a valid environment variable name."
        )
    return value


def _iso_arg(args: dict[str, Any], key: str) -> str | None:
    value = _opt_str(args, key, max_len=40)
    if value is None:
        return None
    if _ISO_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an ISO 8601 timestamp.")
    return value


# --------------------------------------------------------------------------
# Response shaping helpers
# --------------------------------------------------------------------------


def _extract(payload: Any, wrapper_key: str) -> dict[str, Any]:
    """Return a single resource object from a direct or wrapped body."""
    if isinstance(payload, dict):
        inner = payload.get(wrapper_key)
        if isinstance(inner, dict):
            return inner
        return payload
    raise _Fail(
        _UPSTREAM_UNAVAILABLE, "Render returned an unexpected response shape.", True
    )


def _split_list(payload: Any, wrapper_key: str) -> tuple[list[Any], str | None]:
    """Split a Render list body into ``(items, last_cursor)``.

    Render list endpoints return an array of entries shaped like
    ``{"<resource>": {...}, "cursor": "..."}``. A bare array of resources is
    also accepted defensively.
    """
    items: list[Any] = []
    cursor: str | None = None
    if isinstance(payload, list):
        for entry in payload:
            if (
                isinstance(entry, dict)
                and wrapper_key in entry
                and isinstance(entry[wrapper_key], dict)
            ):
                items.append(entry[wrapper_key])
                entry_cursor = entry.get("cursor")
                if isinstance(entry_cursor, str) and entry_cursor:
                    cursor = entry_cursor
            elif isinstance(entry, dict) and set(entry.keys()) == {"cursor"}:
                entry_cursor = entry.get("cursor")
                if isinstance(entry_cursor, str) and entry_cursor:
                    cursor = entry_cursor
            else:
                items.append(entry)
                if isinstance(entry, dict):
                    entry_cursor = entry.get("cursor")
                    if isinstance(entry_cursor, str) and entry_cursor:
                        cursor = entry_cursor
    elif isinstance(payload, dict):
        raw = payload.get(wrapper_key)
        if not isinstance(raw, list):
            raw = payload.get("items")
        if isinstance(raw, list):
            items = list(raw)
        entry_cursor = payload.get("cursor")
        if isinstance(entry_cursor, str) and entry_cursor:
            cursor = entry_cursor
    else:
        raise _Fail(
            _UPSTREAM_UNAVAILABLE, "Render returned an unexpected list shape.", True
        )
    return items, cursor


def _list_result(payload: Any, wrapper_key: str, output_key: str) -> dict[str, Any]:
    items, cursor = _split_list(payload, wrapper_key)
    result: dict[str, Any] = {output_key: items, "count": len(items)}
    if cursor is not None:
        result["next_cursor"] = cursor
    return result


def _logs_result(payload: Any, limit: int) -> dict[str, Any]:
    if isinstance(payload, list):
        entries = payload
        result: dict[str, Any] = {
            "logs": entries[:limit],
            "count": min(len(entries), limit),
        }
        return result
    if isinstance(payload, dict):
        raw = payload.get("logs")
        entries = raw if isinstance(raw, list) else []
        result = {"logs": entries[:limit], "count": min(len(entries), limit)}
        for source, target in (
            ("hasMore", "has_more"),
            ("nextStartTime", "next_start_time"),
            ("nextEndTime", "next_end_time"),
        ):
            if source in payload:
                result[target] = payload[source]
        return result
    raise _Fail(
        _UPSTREAM_UNAVAILABLE, "Render returned an unexpected logs shape.", True
    )


def _bound(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = json.dumps(payload, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Use a smaller limit or narrow the request.",
    }


# --------------------------------------------------------------------------
# JSON-Schema helpers (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _i(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": desc, **extra}


def _b(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "boolean", "description": desc, **extra}


def _e(desc: str, values: tuple[str, ...], **extra: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc, **extra}


def _service_id() -> dict[str, Any]:
    return _s(
        "Render service id, e.g. 'srv-abc123'.",
        minLength=1,
        maxLength=128,
        pattern="^[A-Za-z0-9_-]{1,128}$",
    )


def _deploy_id() -> dict[str, Any]:
    return _s(
        "Render deploy id, e.g. 'dep-abc123'.",
        minLength=1,
        maxLength=128,
        pattern="^[A-Za-z0-9_-]{1,128}$",
    )


def _limit_prop() -> dict[str, Any]:
    return _i(
        f"Maximum items to return (default {DEFAULT_LIMIT}, max {MAX_LIMIT}).",
        minimum=1,
        maximum=MAX_LIMIT,
        default=DEFAULT_LIMIT,
    )


def _cursor_prop() -> dict[str, Any]:
    return _s(
        "Opaque pagination cursor from a previous response's next_cursor.",
        maxLength=500,
    )


def _env_vars_array() -> dict[str, Any]:
    return {
        "type": "array",
        "minItems": 1,
        "maxItems": 100,
        "description": "Complete replacement list of environment variables.",
        "items": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 256,
                    "pattern": "^[A-Za-z_][A-Za-z0-9_.-]{0,255}$",
                    "description": "Environment variable name.",
                },
                "value": {
                    "type": "string",
                    "description": "Literal value. Omit when generate_value is true.",
                },
                "generate_value": {
                    "type": "boolean",
                    "description": "Ask Render to generate a secret value.",
                },
            },
            "required": ["key"],
            "additionalProperties": False,
        },
    }


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_ToolSpec, ...] = (
    _ToolSpec(
        "whoami",
        "Report the auth mode, whether a Render API key is stored, and the last "
        "known connection state. Never returns any part of the key.",
        dict,
    ),
    _ToolSpec(
        "list_owners",
        "List the Render workspace owners (teams) visible to the API key. "
        "Paginate with limit (max 100) and cursor.",
        lambda: {"limit": _limit_prop(), "cursor": _cursor_prop()},
    ),
    _ToolSpec(
        "list_services",
        "List Render services (web services, private services, background "
        "workers, cron jobs, static sites). Filter by type and name; paginate "
        "with limit (max 100) and cursor.",
        lambda: {
            "limit": _limit_prop(),
            "cursor": _cursor_prop(),
            "type": _e("Optional service type filter.", _SERVICE_TYPES),
            "name": _s("Optional service name filter (substring).", maxLength=200),
        },
    ),
    _ToolSpec(
        "get_service",
        "Get one service by id: type, name, repo/branch, autoDeploy, region, "
        "public URLs and current status.",
        lambda: {"service_id": _service_id()},
        ("service_id",),
    ),
    _ToolSpec(
        "update_service",
        "Update a service's name, autoDeploy setting and/or branch. Provide at "
        "least one of the optional fields.",
        lambda: {
            "service_id": _service_id(),
            "name": _s("New service name.", maxLength=200),
            "auto_deploy": _b("Whether Render auto-deploys on git push."),
            "branch": _s("Git branch to deploy.", maxLength=200),
        },
        ("service_id",),
    ),
    _ToolSpec(
        "delete_service",
        "DESTRUCTIVE: permanently delete a service and stop all of its deploys. "
        "This cannot be undone.",
        lambda: {"service_id": _service_id()},
        ("service_id",),
    ),
    _ToolSpec(
        "deploy_service",
        "Trigger a new deploy of a service, optionally clearing the build cache, "
        "deploying a specific commit, or deploying a prebuilt image. Returns the "
        "created deploy.",
        lambda: {
            "service_id": _service_id(),
            "clear_cache": _b("Clear the build cache before deploying."),
            "commit_id": _s("Specific git commit id to deploy.", maxLength=200),
            "image_url": _s("Prebuilt image URL to deploy.", maxLength=1000),
        },
        ("service_id",),
    ),
    _ToolSpec(
        "list_deploys",
        "List the deploy history for a service, newest first. Paginate with "
        "limit (max 100) and cursor.",
        lambda: {
            "service_id": _service_id(),
            "limit": _limit_prop(),
            "cursor": _cursor_prop(),
        },
        ("service_id",),
    ),
    _ToolSpec(
        "get_deploy",
        "Get one deploy (status, commit, timestamps, trigger) by service and "
        "deploy id.",
        lambda: {"service_id": _service_id(), "deploy_id": _deploy_id()},
        ("service_id", "deploy_id"),
    ),
    _ToolSpec(
        "rollback_deploy",
        "DESTRUCTIVE: roll a service back to a previous deploy. This replaces "
        "the currently live version and cannot be undone directly.",
        lambda: {"service_id": _service_id(), "deploy_id": _deploy_id()},
        ("service_id", "deploy_id"),
    ),
    _ToolSpec(
        "cancel_deploy",
        "DESTRUCTIVE: cancel an in-progress or queued deploy. This disrupts the "
        "running deployment and may leave the service on an older version.",
        lambda: {"service_id": _service_id(), "deploy_id": _deploy_id()},
        ("service_id", "deploy_id"),
    ),
    _ToolSpec(
        "list_env_vars",
        "List a service's environment variables. Values are hidden by default; "
        "set include_values=true to return them (may expose secrets).",
        lambda: {
            "service_id": _service_id(),
            "limit": _limit_prop(),
            "cursor": _cursor_prop(),
            "include_values": _b(
                "Return literal values instead of only a has_value flag.", default=False
            ),
        },
        ("service_id",),
    ),
    _ToolSpec(
        "update_env_vars",
        "Replace the complete set of environment variables for a service "
        "(PUT). Variables not in the list are removed. Provide each key with a "
        "value or generate_value=true.",
        lambda: {
            "service_id": _service_id(),
            "env_vars": _env_vars_array(),
        },
        ("service_id", "env_vars"),
    ),
    _ToolSpec(
        "delete_env_var",
        "DESTRUCTIVE: delete one environment variable from a service by key. "
        "This cannot be undone.",
        lambda: {
            "service_id": _service_id(),
            "key": _s(
                "Environment variable name.", minLength=1, maxLength=256
            ),
        },
        ("service_id", "key"),
    ),
    _ToolSpec(
        "list_logs",
        "Query Render logs for an owner and optional resource/time range/text "
        "filter. Returns the newest matching entries (limit max 100).",
        lambda: {
            "owner_id": _s(
                "Render owner id from list_owners, e.g. 'tea-abc123'.",
                minLength=1,
                maxLength=128,
                pattern="^[A-Za-z0-9_-]{1,128}$",
            ),
            "resource": _s(
                "Optional resource, e.g. 'srv-abc123' or "
                "'srv-abc123?instance=...'.", maxLength=256
            ),
            "start_time": _s("Optional ISO 8601 start time.", maxLength=40),
            "end_time": _s("Optional ISO 8601 end time.", maxLength=40),
            "limit": _limit_prop(),
            "text": _s("Optional text filter.", maxLength=1000),
        },
        ("owner_id",),
    ),
    _ToolSpec(
        "list_postgres_instances",
        "List Render Postgres instances. Filter by name; paginate with limit "
        "(max 100) and cursor.",
        lambda: {
            "limit": _limit_prop(),
            "cursor": _cursor_prop(),
            "name": _s("Optional instance name filter (substring).", maxLength=200),
        },
    ),
    _ToolSpec(
        "get_postgres",
        "Get one Postgres instance by id: plan, region, version, status and "
        "connection info (no passwords).",
        lambda: {
            "postgres_id": _s(
                "Render Postgres instance id, e.g. 'dpg-abc123'.",
                minLength=1,
                maxLength=128,
                pattern="^[A-Za-z0-9_-]{1,128}$",
            )
        },
        ("postgres_id",),
    ),
    _ToolSpec(
        "list_custom_domains",
        "List the custom domains attached to a service with verification "
        "status. Paginate with limit (max 100) and cursor.",
        lambda: {
            "service_id": _service_id(),
            "limit": _limit_prop(),
            "cursor": _cursor_prop(),
        },
        ("service_id",),
    ),
    _ToolSpec(
        "add_custom_domain",
        "Add a custom domain to a service. DNS must then be pointed at Render "
        "before the domain verifies.",
        lambda: {
            "service_id": _service_id(),
            "name": _s(
                "Domain name, e.g. 'www.example.com'.",
                minLength=1,
                maxLength=253,
            ),
        },
        ("service_id", "name"),
    ),
    _ToolSpec(
        "delete_custom_domain",
        "DESTRUCTIVE: remove a custom domain from a service. The domain stops "
        "serving traffic and cannot be restored without adding it again.",
        lambda: {
            "service_id": _service_id(),
            "domain": _s(
                "Custom domain name or Render custom-domain id.",
                minLength=1,
                maxLength=253,
            ),
        },
        ("service_id", "domain"),
    ),
    _ToolSpec(
        "list_disks",
        "List persistent disks attached to a service (name, mount path, size). "
        "Paginate with limit (max 100) and cursor.",
        lambda: {
            "service_id": _service_id(),
            "limit": _limit_prop(),
            "cursor": _cursor_prop(),
        },
        ("service_id",),
    ),
    _ToolSpec(
        "list_events",
        "List recent Render events for one service (deploys, restarts, scaling, "
        "etc.). Filter by type and time range; paginate with limit (max 100) and "
        "cursor.",
        lambda: {
            "service_id": _service_id(),
            "limit": _limit_prop(),
            "cursor": _cursor_prop(),
            "type": _s("Optional event type filter.", maxLength=100),
            "start_time": _s("Optional ISO 8601 start time.", maxLength=40),
            "end_time": _s("Optional ISO 8601 end time.", maxLength=40),
        },
        ("service_id",),
    ),
    _ToolSpec(
        "list_projects",
        "List Render projects (environments grouping services). Filter by name; "
        "paginate with limit (max 100) and cursor.",
        lambda: {
            "limit": _limit_prop(),
            "cursor": _cursor_prop(),
            "name": _s("Optional project name filter (substring).", maxLength=200),
        },
    ),
    _ToolSpec(
        "get_project",
        "Get one project by id: name, environments and created time.",
        lambda: {
            "project_id": _s(
                "Render project id, e.g. 'prj-abc123'.",
                minLength=1,
                maxLength=128,
                pattern="^[A-Za-z0-9_-]{1,128}$",
            )
        },
        ("project_id",),
    ),
)

_TOOL_NAMES = {spec.name for spec in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class RenderPlugin(MCPPlugin):
    """Render connector backed by one stored Render API key."""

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
        if self._api_key() is None:
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return ConnectResult(status=Status.NOT_CONNECTED, message="No API key.")
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored Render API key.",
            Status.AUTH_EXPIRED: "Render rejected the API key.",
            Status.ERROR: "The Render API is unavailable.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "The Render API is unavailable.")
        )

    def ping(self) -> Status:
        if self._api_key() is None:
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
        return ToolResult.success(_bound(result))

    # --- credential helpers ------------------------------------------

    def _api_key(self) -> str | None:
        key = self.ctx.secrets.get(CORE_API_KEY)
        return key if isinstance(key, str) and key else None

    def _require_key(self) -> str:
        key = self._api_key()
        if key is None:
            raise _Fail(
                _AUTH_EXPIRED, "No Render API key is stored. Connect the plugin."
            )
        return key

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        key = self._api_key()
        if key is None:
            return Status.NOT_CONNECTED
        try:
            response = _request(
                "GET",
                _url("/services"),
                headers=_headers(key),
                params={"limit": 1},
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

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        allow_empty: bool = False,
    ) -> Any:
        key = self._require_key()
        try:
            response = _request(
                method,
                _url(path),
                headers=_headers(key),
                params=params,
                json=json_body,
                timeout=HTTP_TIMEOUT,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "The Render API is unavailable.", True
            ) from exc
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code)
        if payload is None:
            if allow_empty:
                return {}
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Render returned an invalid response.", True
            )
        return payload

    def _pagination(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": _limit_arg(args)}
        cursor = _opt_str(args, "cursor", max_len=500)
        if cursor is not None:
            params["cursor"] = cursor
        return params

    # --- tools -------------------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        key = self._api_key()
        return {
            "mode": AuthMode.API_KEY.value,
            "connected": key is not None and self._statuses.get(
                self.ctx.account_id, Status.NOT_CONNECTED
            ) is Status.CONNECTED,
            "credential_present": key is not None,
        }

    def _tool_list_owners(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._call("GET", "/owners", params=self._pagination(args))
        return _list_result(payload, "owner", "owners")

    def _tool_list_services(self, args: dict[str, Any]) -> dict[str, Any]:
        params = self._pagination(args)
        if args.get("type") is not None:
            params["type"] = _enum_arg(args, "type", _SERVICE_TYPES)
        name = _opt_str(args, "name", max_len=200)
        if name is not None:
            params["name"] = name
        payload = self._call("GET", "/services", params=params)
        return _list_result(payload, "service", "services")

    def _tool_get_service(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        payload = self._call("GET", f"/services/{_quote(service_id)}")
        return {"service": _extract(payload, "service")}

    def _tool_update_service(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        body: dict[str, Any] = {}
        name = _opt_str(args, "name", max_len=200)
        if name is not None:
            body["name"] = name
        if args.get("auto_deploy") is not None:
            # Render's schema is an enum string, not a boolean.
            body["autoDeploy"] = (
                "yes" if _bool_arg(args, "auto_deploy", True) else "no"
            )
        branch = _opt_str(args, "branch", max_len=200)
        if branch is not None:
            body["branch"] = branch
        if not body:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide at least one of 'name', 'auto_deploy' or 'branch'.",
            )
        payload = self._call(
            "PATCH", f"/services/{_quote(service_id)}", json_body=body
        )
        return {"service": _extract(payload, "service")}

    def _tool_delete_service(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        self._call(
            "DELETE", f"/services/{_quote(service_id)}", allow_empty=True
        )
        return {"deleted": True, "service_id": service_id}

    def _tool_deploy_service(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        body: dict[str, Any] = {}
        if args.get("clear_cache") is not None:
            # Render's schema is an enum string, not a boolean.
            body["clearCache"] = (
                "clear" if _bool_arg(args, "clear_cache", False) else "do_not_clear"
            )
        commit_id = _opt_str(args, "commit_id", max_len=200)
        if commit_id is not None:
            body["commitId"] = commit_id
        image_url = _opt_str(args, "image_url", max_len=1000)
        if image_url is not None:
            body["imageUrl"] = image_url
        payload = self._call(
            "POST",
            f"/services/{_quote(service_id)}/deploys",
            json_body=body or None,
        )
        return {"deploy": _extract(payload, "deploy")}

    def _tool_list_deploys(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        payload = self._call(
            "GET",
            f"/services/{_quote(service_id)}/deploys",
            params=self._pagination(args),
        )
        return _list_result(payload, "deploy", "deploys")

    def _tool_get_deploy(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        deploy_id = _id_arg(args, "deploy_id")
        payload = self._call(
            "GET",
            f"/services/{_quote(service_id)}/deploys/{_quote(deploy_id)}",
        )
        return {"deploy": _extract(payload, "deploy")}

    def _tool_rollback_deploy(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        deploy_id = _id_arg(args, "deploy_id")
        payload = self._call(
            "POST",
            f"/services/{_quote(service_id)}/rollback",
            json_body={"deployId": deploy_id},
        )
        return {
            "deploy": _extract(payload, "deploy"),
            "rolled_back_to": deploy_id,
        }

    def _tool_cancel_deploy(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        deploy_id = _id_arg(args, "deploy_id")
        payload = self._call(
            "POST",
            f"/services/{_quote(service_id)}/deploys/{_quote(deploy_id)}/cancel",
            allow_empty=True,
        )
        result: dict[str, Any] = {
            "cancelled": True,
            "service_id": service_id,
            "deploy_id": deploy_id,
        }
        if isinstance(payload, dict) and payload:
            result["deploy"] = _extract(payload, "deploy")
        return result

    def _tool_list_env_vars(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        include_values = _bool_arg(args, "include_values", False)
        payload = self._call(
            "GET",
            f"/services/{_quote(service_id)}/env-vars",
            params=self._pagination(args),
        )
        items, cursor = _split_list(payload, "envVar")
        env_vars: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            entry: dict[str, Any] = {"key": item.get("key")}
            if include_values:
                entry["value"] = item.get("value")
            else:
                entry["has_value"] = bool(item.get("value"))
            if item.get("generateValue") is not None:
                entry["generate_value"] = bool(item.get("generateValue"))
            env_vars.append(entry)
        result: dict[str, Any] = {"env_vars": env_vars, "count": len(env_vars)}
        if cursor is not None:
            result["next_cursor"] = cursor
        return result

    def _tool_update_env_vars(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        raw = args.get("env_vars")
        if not isinstance(raw, list) or not raw:
            raise _Fail(_INVALID_ARGUMENTS, "'env_vars' must be a non-empty list.")
        if len(raw) > 100:
            raise _Fail(_INVALID_ARGUMENTS, "'env_vars' must hold at most 100 items.")
        body: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                raise _Fail(
                    _INVALID_ARGUMENTS, "Each 'env_vars' item must be an object."
                )
            key = item.get("key")
            if not isinstance(key, str) or _ENV_KEY_RE.fullmatch(key) is None:
                raise _Fail(
                    _INVALID_ARGUMENTS,
                    "Each 'env_vars' item needs a valid 'key'.",
                )
            entry: dict[str, Any] = {"key": key}
            if item.get("generate_value") is True:
                entry["generateValue"] = True
            elif isinstance(item.get("value"), str):
                entry["value"] = item["value"]
            else:
                raise _Fail(
                    _INVALID_ARGUMENTS,
                    "Each 'env_vars' item needs a string 'value' or "
                    "generate_value=true.",
                )
            body.append(entry)
        payload = self._call(
            "PUT",
            f"/services/{_quote(service_id)}/env-vars",
            json_body=body,
            allow_empty=True,
        )
        items, _ = _split_list(payload, "envVar")
        keys = [
            item.get("key") for item in items if isinstance(item, dict)
        ]
        return {"updated": True, "count": len(body), "env_vars": keys}

    def _tool_delete_env_var(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        key = _env_key_arg(args, "key")
        self._call(
            "DELETE",
            f"/services/{_quote(service_id)}/env-vars/{_quote(key)}",
            allow_empty=True,
        )
        return {"deleted": True, "service_id": service_id, "key": key}

    def _tool_list_logs(self, args: dict[str, Any]) -> dict[str, Any]:
        owner_id = _id_arg(args, "owner_id")
        limit = _limit_arg(args)
        params: dict[str, Any] = {"ownerId": owner_id, "limit": limit}
        resource = _opt_str(args, "resource", max_len=256)
        if resource is not None:
            params["resource"] = resource
        start_time = _iso_arg(args, "start_time")
        if start_time is not None:
            params["startTime"] = start_time
        end_time = _iso_arg(args, "end_time")
        if end_time is not None:
            params["endTime"] = end_time
        text = _opt_str(args, "text", max_len=1000)
        if text is not None:
            params["text"] = text
        payload = self._call("GET", "/logs", params=params)
        return _logs_result(payload, limit)

    def _tool_list_postgres_instances(self, args: dict[str, Any]) -> dict[str, Any]:
        params = self._pagination(args)
        name = _opt_str(args, "name", max_len=200)
        if name is not None:
            params["name"] = name
        payload = self._call("GET", "/postgres", params=params)
        return _list_result(payload, "postgres", "postgres_instances")

    def _tool_get_postgres(self, args: dict[str, Any]) -> dict[str, Any]:
        postgres_id = _id_arg(args, "postgres_id")
        payload = self._call("GET", f"/postgres/{_quote(postgres_id)}")
        return {"postgres": _extract(payload, "postgres")}

    def _tool_list_custom_domains(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        payload = self._call(
            "GET",
            f"/services/{_quote(service_id)}/custom-domains",
            params=self._pagination(args),
        )
        return _list_result(payload, "customDomain", "custom_domains")

    def _tool_add_custom_domain(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        name = _domain_arg(args, "name")
        payload = self._call(
            "POST",
            f"/services/{_quote(service_id)}/custom-domains",
            json_body={"name": name},
        )
        return {"custom_domain": _extract(payload, "customDomain")}

    def _tool_delete_custom_domain(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        domain = _domain_arg(args, "domain")
        self._call(
            "DELETE",
            f"/services/{_quote(service_id)}/custom-domains/{_quote(domain)}",
            allow_empty=True,
        )
        return {"deleted": True, "service_id": service_id, "domain": domain}

    def _tool_list_disks(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        params = self._pagination(args)
        # Render exposes only GET /disks; the service is a query filter.
        params["serviceId"] = service_id
        payload = self._call("GET", "/disks", params=params)
        return _list_result(payload, "disk", "disks")

    def _tool_list_events(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        params = self._pagination(args)
        event_type = _opt_str(args, "type", max_len=100)
        if event_type is not None:
            params["type"] = event_type
        start_time = _iso_arg(args, "start_time")
        if start_time is not None:
            params["startTime"] = start_time
        end_time = _iso_arg(args, "end_time")
        if end_time is not None:
            params["endTime"] = end_time
        payload = self._call(
            "GET", f"/services/{_quote(service_id)}/events", params=params
        )
        return _list_result(payload, "event", "events")

    def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        params = self._pagination(args)
        name = _opt_str(args, "name", max_len=200)
        if name is not None:
            params["name"] = name
        payload = self._call("GET", "/projects", params=params)
        return _list_result(payload, "project", "projects")

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project_id = _id_arg(args, "project_id")
        payload = self._call("GET", f"/projects/{_quote(project_id)}")
        return {"project": _extract(payload, "project")}
