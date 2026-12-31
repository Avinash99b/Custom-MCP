"""PagerDuty connector plugin (REST API key via the ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_pagerduty`` and
resolves ``PagerDutyPlugin`` from the manifest entry
``plugin:PagerDutyPlugin``. It advertises only ``api_key`` auth: the owner
supplies a PagerDuty **REST API key**, the core stores it at ``core.api_key``
and this plugin sends it as:

    Authorization: Token token=<api_key>

All requests target the PagerDuty REST API v2, ``https://api.pagerduty.com`` by
default, overridable with ``CUSTOM_MCP_PAGERDUTY_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout.
* Path segments are always quoted with ``urllib.parse.quote(value, safe="")``;
  raw input is never interpolated into a URL.
* PagerDuty write endpoints require a ``From`` header containing a valid user
  email. Write tools accept an optional ``from_email`` argument; when omitted
  the plugin reads the current user's email from ``GET /users/me`` at call time
  and never caches it on the instance.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool`
  turns them into ``ToolResult.failure``. No credential is ever put in a
  result, a log line or a storage value.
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
BASE_URL_ENV = "CUSTOM_MCP_PAGERDUTY_BASE_URL"
DEFAULT_BASE_URL = "https://api.pagerduty.com"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_OFFSET = 1_000_000
MAX_OUTPUT_CHARS = 150_000
MAX_FROM_EMAIL_CHARS = 254
MAX_ID_LIST = 50

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"

_INCIDENT_STATUSES = ("triggered", "acknowledged", "resolved")
_URGENCIES = ("high", "low")

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
EMAIL_PATTERN = r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$"
_EMAIL_RE = re.compile(EMAIL_PATTERN)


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


def _raise_for_status(code: int) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "PagerDuty rejected the REST API key, or it cannot access this resource. "
            "Check the key's permissions.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested PagerDuty resource was not found.")
    if code == 409:
        raise _Fail(_CONFLICT, "PagerDuty reported a conflict for this request.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The PagerDuty API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The PagerDuty API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"PagerDuty returned status {code}.")


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _has_unsafe_header_chars(value: str) -> bool:
    return any(char in value for char in ("\r", "\n", "\x00"))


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


def _id_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=64)
    if _ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a valid PagerDuty id.")
    return value


def _ids_arg(args: dict[str, Any], key: str) -> list[str]:
    value = args.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_ID_LIST:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be an array of at most {MAX_ID_LIST} ids."
        )
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or _ID_RE.fullmatch(item) is None:
            raise _Fail(_INVALID_ARGUMENTS, f"Every '{key}' entry must be a valid id.")
        result.append(item)
    return result


def _enum_arg(
    args: dict[str, Any], key: str, allowed: tuple[str, ...], default: str | None = None
) -> str:
    value = args.get(key, default)
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _opt_enum_arg(
    args: dict[str, Any], key: str, allowed: tuple[str, ...]
) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _enum_list_arg(
    args: dict[str, Any], key: str, allowed: tuple[str, ...]
) -> list[str]:
    value = args.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > max(1, len(allowed)):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an array of allowed values.")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in allowed:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"Every '{key}' entry must be one of: {', '.join(allowed)}.",
            )
        result.append(item)
    return result


def _opt_bool(args: dict[str, Any], key: str) -> bool | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _opt_time_arg(args: dict[str, Any], key: str) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty ISO 8601 string.")
    if len(value) > 64 or _has_unsafe_header_chars(value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' is not a valid timestamp.")
    return value


def _limit_arg(args: dict[str, Any]) -> int:
    """Return a page size clamped to ``1..MAX_LIMIT``."""
    value = args.get("limit", DEFAULT_LIMIT)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be an integer.")
    if value < 1:
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be at least 1.")
    return min(value, MAX_LIMIT)


def _offset_arg(args: dict[str, Any]) -> int:
    """Return an offset clamped to ``0..MAX_OFFSET``."""
    value = args.get("offset", 0)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'offset' must be an integer.")
    if value < 0:
        raise _Fail(_INVALID_ARGUMENTS, "'offset' must be at least 0.")
    return min(value, MAX_OFFSET)


def _paging_args(args: dict[str, Any]) -> tuple[int, int]:
    return _limit_arg(args), _offset_arg(args)


def _from_email_arg(args: dict[str, Any]) -> str | None:
    if "from_email" not in args or args.get("from_email") is None:
        return None
    value = args.get("from_email")
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, "'from_email' must be a string.")
    if (
        not value.strip()
        or len(value) > MAX_FROM_EMAIL_CHARS
        or _has_unsafe_header_chars(value)
        or _EMAIL_RE.fullmatch(value) is None
    ):
        raise _Fail(
            _INVALID_ARGUMENTS, "'from_email' must be a valid email address."
        )
    return value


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


def _b(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _e(desc: str, values: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc}


def _id_prop(desc: str = "PagerDuty resource id.") -> dict[str, Any]:
    return _s(
        desc,
        minLength=1,
        maxLength=64,
        pattern="^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
    )


def _ids_prop(desc: str) -> dict[str, Any]:
    return {
        "type": "array",
        "items": _id_prop("PagerDuty resource id."),
        "maxItems": MAX_ID_LIST,
        "description": desc,
    }


def _enum_list_prop(desc: str, values: tuple[str, ...]) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "enum": list(values)},
        "maxItems": len(values),
        "description": desc,
    }


def _time_prop(desc: str) -> dict[str, Any]:
    return _s(desc, minLength=1, maxLength=64)


def _limit_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_LIMIT,
        "default": DEFAULT_LIMIT,
        "description": f"Page size (1-{MAX_LIMIT}, default {DEFAULT_LIMIT}).",
    }


def _offset_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 0,
        "maximum": MAX_OFFSET,
        "default": 0,
        "description": "Number of records to skip for pagination (default 0).",
    }


def _from_email_prop() -> dict[str, Any]:
    return _s(
        "Email address for the required PagerDuty 'From' header. If omitted, the "
        "plugin reads the current user's email from GET /users/me at call time.",
        minLength=3,
        maxLength=MAX_FROM_EMAIL_CHARS,
        pattern=EMAIL_PATTERN,
    )


def _maybe_paging() -> dict[str, Any]:
    return {"limit": _limit_prop(), "offset": _offset_prop()}


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Return the current PagerDuty user's id, name and email from GET /users/me, "
        "along with the auth mode and API base URL. Never returns the API key.",
        dict,
    ),
    _Tool(
        "list_incidents",
        "List PagerDuty incidents, optionally filtered by statuses, urgencies, service_ids, "
        "team_ids and a since/until window. Read-only. Returns incidents, more and offset.",
        lambda: {
            "statuses": _enum_list_prop("Incident statuses to include.", _INCIDENT_STATUSES),
            "urgencies": _enum_list_prop("Incident urgencies to include.", _URGENCIES),
            "service_ids": _ids_prop("Service ids to filter by."),
            "team_ids": _ids_prop("Team ids to filter by."),
            "since": _time_prop("ISO 8601 start of the time window."),
            "until": _time_prop("ISO 8601 end of the time window."),
            **_maybe_paging(),
        },
    ),
    _Tool(
        "get_incident",
        "Get one PagerDuty incident by id (title, status, urgency, service, assignments).",
        lambda: {"incident_id": _id_prop("PagerDuty incident id.")},
        ("incident_id",),
    ),
    _Tool(
        "create_incident",
        "Side effect: create a new PagerDuty incident and notify responders according to the "
        "service's escalation policy. Requires a valid From email: pass from_email or the "
        "plugin fetches the current user's email from GET /users/me at call time.",
        lambda: {
            "title": _s("Incident title.", minLength=1, maxLength=512),
            "service_id": _id_prop("Id of the service the incident belongs to."),
            "urgency": _e("Incident urgency.", _URGENCIES),
            "priority_id": _id_prop("Optional PagerDuty priority id."),
            "details": _s(
                "Optional incident body details.", minLength=1, maxLength=10000
            ),
            "from_email": _from_email_prop(),
        },
        ("title", "service_id"),
    ),
    _Tool(
        "update_incident",
        "Side effect: update an existing PagerDuty incident's title, status, urgency, priority "
        "or body details via PUT /incidents/{id}. Requires a valid From email: pass from_email "
        "or the plugin fetches the current user's email from GET /users/me at call time.",
        lambda: {
            "incident_id": _id_prop("PagerDuty incident id."),
            "title": _s("New incident title.", minLength=1, maxLength=512),
            "status": _e("New incident status.", _INCIDENT_STATUSES),
            "urgency": _e("New incident urgency.", _URGENCIES),
            "priority_id": _id_prop("New PagerDuty priority id."),
            "details": _s(
                "New incident body details.", minLength=1, maxLength=10000
            ),
            "from_email": _from_email_prop(),
        },
        ("incident_id",),
    ),
    _Tool(
        "acknowledge_incident",
        "Side effect: acknowledge a PagerDuty incident via PUT /incidents/{id} with status "
        "'acknowledged', stopping escalation. Requires a valid From email: pass from_email or "
        "the plugin fetches the current user's email from GET /users/me at call time.",
        lambda: {
            "incident_id": _id_prop("PagerDuty incident id."),
            "from_email": _from_email_prop(),
        },
        ("incident_id",),
    ),
    _Tool(
        "resolve_incident",
        "Side effect: resolve a PagerDuty incident via PUT /incidents/{id} with status "
        "'resolved'. Requires a valid From email: pass from_email or the plugin fetches the "
        "current user's email from GET /users/me at call time.",
        lambda: {
            "incident_id": _id_prop("PagerDuty incident id."),
            "from_email": _from_email_prop(),
        },
        ("incident_id",),
    ),
    _Tool(
        "list_services",
        "List PagerDuty services with their status and escalation policy. Read-only. "
        "Paginate with 'limit' and 'offset'.",
        lambda: _maybe_paging(),
    ),
    _Tool(
        "get_service",
        "Get one PagerDuty service by id.",
        lambda: {"service_id": _id_prop("PagerDuty service id.")},
        ("service_id",),
    ),
    _Tool(
        "list_users",
        "List PagerDuty users. Read-only. Paginate with 'limit' and 'offset'.",
        lambda: _maybe_paging(),
    ),
    _Tool(
        "get_user",
        "Get one PagerDuty user by id.",
        lambda: {"user_id": _id_prop("PagerDuty user id.")},
        ("user_id",),
    ),
    _Tool(
        "list_schedules",
        "List PagerDuty on-call schedules. Read-only. Paginate with 'limit' and 'offset'.",
        lambda: _maybe_paging(),
    ),
    _Tool(
        "get_schedule",
        "Get one PagerDuty schedule by id.",
        lambda: {"schedule_id": _id_prop("PagerDuty schedule id.")},
        ("schedule_id",),
    ),
    _Tool(
        "list_oncalls",
        "List PagerDuty on-call entries, optionally filtered by schedule_ids, "
        "escalation_policy_ids, a since/until window and 'earliest'. Read-only. "
        "Paginate with 'limit' and 'offset'.",
        lambda: {
            "schedule_ids": _ids_prop("Schedule ids to filter by."),
            "escalation_policy_ids": _ids_prop("Escalation policy ids to filter by."),
            "since": _time_prop("ISO 8601 start of the time window."),
            "until": _time_prop("ISO 8601 end of the time window."),
            "earliest": _b("Only return the earliest on-call entry per user."),
            **_maybe_paging(),
        },
    ),
    _Tool(
        "list_escalation_policies",
        "List PagerDuty escalation policies. Read-only. Paginate with 'limit' and 'offset'.",
        lambda: _maybe_paging(),
    ),
    _Tool(
        "list_teams",
        "List PagerDuty teams. Read-only. Paginate with 'limit' and 'offset'.",
        lambda: _maybe_paging(),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class PagerDutyPlugin(MCPPlugin):
    """PagerDuty connector backed by one stored REST API key."""

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)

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
            return ConnectResult(status=Status.NOT_CONNECTED, message="No PagerDuty API key.")
        status = self._probe()
        messages = {
            Status.CONNECTED: "Connected with the stored PagerDuty API key.",
            Status.AUTH_EXPIRED: "PagerDuty rejected the REST API key.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "PagerDuty is unavailable.")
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
                _AUTH_EXPIRED, "No PagerDuty API key is stored. Connect the plugin."
            )
        return token

    def _headers(self, *, from_email: str | None = None) -> dict[str, str]:
        token = self._require_token()
        if _has_unsafe_header_chars(token):
            raise _Fail(_AUTH_EXPIRED, "The stored PagerDuty API key is not valid.")
        headers = {
            "Authorization": f"Token token={token}",
            "Accept": "application/json",
        }
        if from_email is not None:
            headers["From"] = from_email
        return headers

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
        from_email: str | None = None,
    ) -> Any:
        headers = self._headers(from_email=from_email)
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
            raise _Fail(_UPSTREAM_UNAVAILABLE, "PagerDuty is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(code)
        return response

    def _read(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if body is None:
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "PagerDuty returned an invalid response.", True
            )
        return body

    def _read_entity(self, path: str, key: str) -> dict[str, Any]:
        body = self._read(path)
        if not isinstance(body, dict) or not isinstance(body.get(key), dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "PagerDuty returned an invalid response.", True
            )
        return {key: body[key]}

    def _read_list(
        self, path: str, key: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        body = self._read(path, params)
        if not isinstance(body, dict) or not isinstance(body.get(key), list):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "PagerDuty returned an invalid response.", True
            )
        items = body[key]
        more = body.get("more")
        if not isinstance(more, bool):
            more = False
        offset = body.get("offset")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            offset = params.get("offset", 0)
        return {key: items, "count": len(items), "more": more, "offset": offset}

    def _write_entity(
        self,
        method: str,
        path: str,
        *,
        key: str,
        json_body: Any,
        from_email: str,
    ) -> dict[str, Any]:
        response = self._send(
            method, path, json_body=json_body, from_email=from_email
        )
        body = _decode_json(response)
        if not isinstance(body, dict) or not isinstance(body.get(key), dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "PagerDuty returned an invalid response.", True
            )
        return {key: body[key]}

    # --- From header resolution --------------------------------------

    def _lookup_from_email(self) -> str:
        headers = self._headers()
        try:
            response = _request(
                "GET", _url("/users/me"), headers=headers, timeout=HTTP_TIMEOUT
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "PagerDuty is unavailable.", True) from exc
        if code in (401, 403):
            raise _Fail(
                _AUTH_EXPIRED,
                "PagerDuty rejected the API key or it cannot read /users/me to determine "
                "the From email. Pass 'from_email' explicitly.",
            )
        if not 200 <= code < 300:
            _raise_for_status(code)
        body = _decode_json(response)
        if not isinstance(body, dict) or not isinstance(body.get("user"), dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "PagerDuty returned an invalid response.", True
            )
        user = body["user"]
        email = user.get("email")
        if not isinstance(email, str) or not email.strip():
            raise _Fail(
                _UPSTREAM_ERROR,
                "PagerDuty did not return an email for the current user. "
                "Pass 'from_email' explicitly.",
            )
        email = email.strip()
        if (
            len(email) > MAX_FROM_EMAIL_CHARS
            or _has_unsafe_header_chars(email)
            or _EMAIL_RE.fullmatch(email) is None
        ):
            raise _Fail(
                _UPSTREAM_ERROR,
                "PagerDuty returned an invalid email for the current user. "
                "Pass 'from_email' explicitly.",
            )
        return email

    def _resolve_from_email(self, args: dict[str, Any]) -> str:
        explicit = _from_email_arg(args)
        if explicit is not None:
            return explicit
        return self._lookup_from_email()

    # --- handlers: account / incidents -------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        body = self._read("/users/me")
        if not isinstance(body, dict) or not isinstance(body.get("user"), dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "PagerDuty returned an invalid response.", True
            )
        user = body["user"]
        return {
            "id": user.get("id"),
            "name": user.get("name"),
            "email": user.get("email"),
            "mode": AuthMode.API_KEY.value,
            "credential_present": self._token() is not None,
            "base_url": _base_url(),
        }

    def _tool_list_incidents(self, args: dict[str, Any]) -> dict[str, Any]:
        statuses = _enum_list_arg(args, "statuses", _INCIDENT_STATUSES)
        urgencies = _enum_list_arg(args, "urgencies", _URGENCIES)
        service_ids = _ids_arg(args, "service_ids")
        team_ids = _ids_arg(args, "team_ids")
        since = _opt_time_arg(args, "since")
        until = _opt_time_arg(args, "until")
        limit, offset = _paging_args(args)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if statuses:
            params["statuses[]"] = statuses
        if urgencies:
            params["urgencies[]"] = urgencies
        if service_ids:
            params["service_ids[]"] = service_ids
        if team_ids:
            params["team_ids[]"] = team_ids
        if since is not None:
            params["since"] = since
        if until is not None:
            params["until"] = until
        return self._read_list("/incidents", "incidents", params)

    def _tool_get_incident(self, args: dict[str, Any]) -> dict[str, Any]:
        incident_id = _id_arg(args, "incident_id")
        return self._read_entity(f"/incidents/{_seg(incident_id)}", "incident")

    def _tool_create_incident(self, args: dict[str, Any]) -> dict[str, Any]:
        title = _req_str(args, "title", max_len=512)
        service_id = _id_arg(args, "service_id")
        urgency = _opt_enum_arg(args, "urgency", _URGENCIES)
        priority_id = args.get("priority_id")
        if priority_id is not None:
            priority_id = _id_arg(args, "priority_id")
        details = _opt_str(args, "details", max_len=10000)
        from_email = self._resolve_from_email(args)
        incident: dict[str, Any] = {
            "type": "incident",
            "title": title,
            "service": {"id": service_id, "type": "service_reference"},
        }
        if urgency is not None:
            incident["urgency"] = urgency
        if priority_id is not None:
            incident["priority"] = {"id": priority_id, "type": "priority_reference"}
        if details is not None:
            incident["body"] = {"type": "incident_body", "details": details}
        return self._write_entity(
            "POST",
            "/incidents",
            key="incident",
            json_body={"incident": incident},
            from_email=from_email,
        )

    def _tool_update_incident(self, args: dict[str, Any]) -> dict[str, Any]:
        incident_id = _id_arg(args, "incident_id")
        incident: dict[str, Any] = {"type": "incident_reference"}
        title = _opt_str(args, "title", max_len=512)
        if title is not None:
            incident["title"] = title
        status = _opt_enum_arg(args, "status", _INCIDENT_STATUSES)
        if status is not None:
            incident["status"] = status
        urgency = _opt_enum_arg(args, "urgency", _URGENCIES)
        if urgency is not None:
            incident["urgency"] = urgency
        priority_id = args.get("priority_id")
        if priority_id is not None:
            priority_id = _id_arg(args, "priority_id")
            incident["priority"] = {"id": priority_id, "type": "priority_reference"}
        details = _opt_str(args, "details", max_len=10000)
        if details is not None:
            incident["body"] = {"type": "incident_body", "details": details}
        if len(incident) == 1:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide at least one of: title, status, urgency, priority_id, details.",
            )
        from_email = self._resolve_from_email(args)
        return self._write_entity(
            "PUT",
            f"/incidents/{_seg(incident_id)}",
            key="incident",
            json_body={"incident": incident},
            from_email=from_email,
        )

    def _incident_status_action(
        self, args: dict[str, Any], status: str
    ) -> dict[str, Any]:
        incident_id = _id_arg(args, "incident_id")
        from_email = self._resolve_from_email(args)
        body = {"incident": {"type": "incident_reference", "status": status}}
        return self._write_entity(
            "PUT",
            f"/incidents/{_seg(incident_id)}",
            key="incident",
            json_body=body,
            from_email=from_email,
        )

    def _tool_acknowledge_incident(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._incident_status_action(args, "acknowledged")

    def _tool_resolve_incident(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._incident_status_action(args, "resolved")

    # --- handlers: services / users / schedules / oncalls ------------

    def _tool_list_services(self, args: dict[str, Any]) -> dict[str, Any]:
        limit, offset = _paging_args(args)
        return self._read_list(
            "/services", "services", {"limit": limit, "offset": offset}
        )

    def _tool_get_service(self, args: dict[str, Any]) -> dict[str, Any]:
        service_id = _id_arg(args, "service_id")
        return self._read_entity(f"/services/{_seg(service_id)}", "service")

    def _tool_list_users(self, args: dict[str, Any]) -> dict[str, Any]:
        limit, offset = _paging_args(args)
        return self._read_list("/users", "users", {"limit": limit, "offset": offset})

    def _tool_get_user(self, args: dict[str, Any]) -> dict[str, Any]:
        user_id = _id_arg(args, "user_id")
        return self._read_entity(f"/users/{_seg(user_id)}", "user")

    def _tool_list_schedules(self, args: dict[str, Any]) -> dict[str, Any]:
        limit, offset = _paging_args(args)
        return self._read_list(
            "/schedules", "schedules", {"limit": limit, "offset": offset}
        )

    def _tool_get_schedule(self, args: dict[str, Any]) -> dict[str, Any]:
        schedule_id = _id_arg(args, "schedule_id")
        return self._read_entity(f"/schedules/{_seg(schedule_id)}", "schedule")

    def _tool_list_oncalls(self, args: dict[str, Any]) -> dict[str, Any]:
        schedule_ids = _ids_arg(args, "schedule_ids")
        policy_ids = _ids_arg(args, "escalation_policy_ids")
        since = _opt_time_arg(args, "since")
        until = _opt_time_arg(args, "until")
        earliest = _opt_bool(args, "earliest")
        limit, offset = _paging_args(args)
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if schedule_ids:
            params["schedule_ids[]"] = schedule_ids
        if policy_ids:
            params["escalation_policy_ids[]"] = policy_ids
        if since is not None:
            params["since"] = since
        if until is not None:
            params["until"] = until
        if earliest is not None:
            params["earliest"] = "true" if earliest else "false"
        return self._read_list("/oncalls", "oncalls", params)

    def _tool_list_escalation_policies(self, args: dict[str, Any]) -> dict[str, Any]:
        limit, offset = _paging_args(args)
        return self._read_list(
            "/escalation_policies",
            "escalation_policies",
            {"limit": limit, "offset": offset},
        )

    def _tool_list_teams(self, args: dict[str, Any]) -> dict[str, Any]:
        limit, offset = _paging_args(args)
        return self._read_list("/teams", "teams", {"limit": limit, "offset": offset})
