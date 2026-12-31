"""Airtable connector plugin (Personal Access Token via the ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_airtable`` and
resolves ``AirtablePlugin`` from the manifest entry ``plugin:AirtablePlugin``.
It advertises only ``api_key`` auth: the owner supplies an Airtable **Personal
Access Token**, the core stores it at ``core.api_key``, and this plugin sends:

    Authorization: Bearer <token>

All requests target the Airtable Web API v0, ``https://api.airtable.com/v0`` by
default, overridable with ``CUSTOM_MCP_AIRTABLE_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout.
* Base ids, record ids and table names are validated and then percent-encoded
  with ``urllib.parse.quote(value, safe="")``; raw input is never interpolated.
* Query parameters (``filterByFormula``, ``sort[...]``, ``offset``) are passed
  through ``requests`` as params so they are encoded safely.
* Airtable uses HTTP 422 for validation errors and includes a stable error type
  code. Only that validated code (never the raw body or message) may be included
  in a failure message.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool`
  turns them into ``ToolResult.failure``. No credential is ever put in a result,
  a log line or a storage value, and no account-specific state is cached on the
  plugin instance.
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
BASE_URL_ENV = "CUSTOM_MCP_AIRTABLE_BASE_URL"
DEFAULT_BASE_URL = "https://api.airtable.com/v0"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 100
MAX_MAX_RECORDS = 100
MAX_BATCH_RECORDS = 10
MAX_OUTPUT_CHARS = 150_000
MAX_OFFSET_CHARS = 1000
MAX_TABLE_CHARS = 255
MAX_FORMULA_CHARS = 10_000
MAX_FIELDS_CHARS = 100_000
MAX_TEXT_CHARS = 1000

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

_BASE_ID_RE = re.compile(r"app[A-Za-z0-9]{10,32}")
_RECORD_ID_RE = re.compile(r"rec[A-Za-z0-9]{10,32}")
_ERROR_TYPE_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")

_SORT_DIRECTIONS = ("asc", "desc")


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
    except (ValueError, TypeError):
        return None


def _error_type(response: Any) -> str | None:
    """Return Airtable's validated error type code, never its message/body."""
    body = _decode_json(response)
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if isinstance(error, str):
        candidate = error
    elif isinstance(error, dict):
        candidate = error.get("type")
    else:
        return None
    if isinstance(candidate, str) and _ERROR_TYPE_RE.fullmatch(candidate):
        return candidate
    return None


def _raise_for_status(response: Any, code: int) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Airtable rejected the Personal Access Token, or it cannot access this "
            "resource. Check the token and its scopes.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Airtable resource was not found.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Airtable API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Airtable API is unavailable.", True)
    if code == 422:
        error_type = _error_type(response)
        if error_type is not None:
            raise _Fail(
                _UPSTREAM_ERROR,
                f"Airtable rejected the request ({error_type}).",
            )
        raise _Fail(_UPSTREAM_ERROR, "Airtable rejected the request (status 422).")
    error_type = _error_type(response)
    if error_type is not None:
        raise _Fail(_UPSTREAM_ERROR, f"Airtable returned status {code} ({error_type}).")
    raise _Fail(_UPSTREAM_ERROR, f"Airtable returned status {code}.")


def _next_offset(body: dict[str, Any]) -> str | None:
    """Return a bounded pagination offset from a response body, if present."""
    offset = body.get("offset")
    if isinstance(offset, str) and offset and len(offset) <= MAX_OFFSET_CHARS:
        return offset
    return None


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
# Small validation helpers
# --------------------------------------------------------------------------

_CONTROL_CHARS = frozenset(
    [chr(code) for code in range(32)] + [chr(127)]
)


def _has_control(value: str) -> bool:
    return any(char in _CONTROL_CHARS for char in value)


def _req_str(args: dict[str, Any], key: str, *, max_len: int = MAX_TEXT_CHARS) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    if _has_control(value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _opt_str(
    args: dict[str, Any], key: str, *, max_len: int = MAX_TEXT_CHARS
) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if not value.strip():
        return None
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    if _has_control(value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _base_id_arg(args: dict[str, Any], key: str = "base_id") -> str:
    value = _req_str(args, key, max_len=35)
    if _BASE_ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a valid Airtable base id (app...).")
    return value


def _record_id_arg(args: dict[str, Any], key: str = "record_id") -> str:
    value = _req_str(args, key, max_len=35)
    if _RECORD_ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a valid Airtable record id (rec...).")
    return value


def _record_id_value(value: Any, *, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > 35 or _RECORD_ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a valid Airtable record id (rec...).")
    return value


def _table_arg(args: dict[str, Any], key: str = "table") -> str:
    value = _req_str(args, key, max_len=MAX_TABLE_CHARS)
    return value


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _optional_bool(args: dict[str, Any], key: str) -> bool | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _optional_enum(
    args: dict[str, Any], key: str, allowed: tuple[str, ...]
) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _int_arg(args: dict[str, Any], key: str) -> int:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer.")
    return value


def _page_size_arg(args: dict[str, Any]) -> int:
    """Return a page size clamped to ``1..MAX_PAGE_SIZE``."""
    value = args.get("pageSize", DEFAULT_PAGE_SIZE)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'pageSize' must be an integer.")
    return max(1, min(value, MAX_PAGE_SIZE))


def _max_records_arg(args: dict[str, Any]) -> int | None:
    """Return an optional maxRecords value clamped to ``1..MAX_MAX_RECORDS``."""
    if "maxRecords" not in args or args.get("maxRecords") is None:
        return None
    value = _int_arg(args, "maxRecords")
    return max(1, min(value, MAX_MAX_RECORDS))


def _fields_arg(
    args: dict[str, Any], *, key: str = "fields", require_non_empty: bool = False
) -> dict[str, Any]:
    value = args.get(key)
    if not isinstance(value, dict):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a JSON object.")
    if require_non_empty and not value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must contain at least one field.")
    for field_name in value:
        if not isinstance(field_name, str) or not field_name or len(field_name) > 255:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{key}' field names must be non-empty strings of at most 255 characters.",
            )
        if _has_control(field_name):
            raise _Fail(
                _INVALID_ARGUMENTS, f"'{key}' field names contain unsupported characters."
            )
    try:
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be JSON-serializable."
        ) from exc
    if len(encoded) > MAX_FIELDS_CHARS:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must serialize to at most {MAX_FIELDS_CHARS} characters.",
        )
    return value


def _records_arg(
    args: dict[str, Any], *, require_id: bool
) -> list[dict[str, Any]]:
    raw = args.get("records")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BATCH_RECORDS:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'records' must be an array of 1-{MAX_BATCH_RECORDS} record objects.",
        )
    allowed_keys = {"id", "fields"} if require_id else {"fields"}
    cleaned: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise _Fail(_INVALID_ARGUMENTS, f"'records[{index}]' must be an object.")
        if set(item) - allowed_keys:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'records[{index}]' contains unsupported properties.",
            )
        if "fields" not in item:
            raise _Fail(_INVALID_ARGUMENTS, f"'records[{index}].fields' is required.")
        entry: dict[str, Any] = {
            "fields": _fields_arg(
                item,
                key="fields",
                require_non_empty=require_id,
            )
        }
        if require_id:
            if "id" not in item:
                raise _Fail(_INVALID_ARGUMENTS, f"'records[{index}].id' is required.")
            entry["id"] = _record_id_value(
                item.get("id"), key=f"records[{index}].id"
            )
        cleaned.append(entry)
    return cleaned


def _record_ids_arg(args: dict[str, Any], key: str = "record_ids") -> list[str]:
    raw = args.get(key)
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BATCH_RECORDS:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be an array of 1-{MAX_BATCH_RECORDS} record ids.",
        )
    cleaned: list[str] = []
    for index, item in enumerate(raw):
        cleaned.append(_record_id_value(item, key=f"{key}[{index}]"))
    return cleaned


def _offset_arg(args: dict[str, Any]) -> str | None:
    return _opt_str(args, "offset", max_len=MAX_OFFSET_CHARS)


def _sanitize_record(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _Fail(
            _UPSTREAM_UNAVAILABLE, "Airtable returned an invalid record.", True
        )
    record_id = value.get("id")
    if not isinstance(record_id, str) or not record_id:
        raise _Fail(
            _UPSTREAM_UNAVAILABLE, "Airtable returned an invalid record.", True
        )
    created_time = value.get("createdTime")
    fields = value.get("fields")
    return {
        "id": record_id,
        "createdTime": created_time if isinstance(created_time, str) else None,
        "fields": fields if isinstance(fields, dict) else {},
    }


def _sanitize_records(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise _Fail(
            _UPSTREAM_UNAVAILABLE, "Airtable returned an invalid response.", True
        )
    return [_sanitize_record(item) for item in value]


# --------------------------------------------------------------------------
# JSON-Schema fragments (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _b(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _base_prop() -> dict[str, Any]:
    return _s(
        "Airtable base id, e.g. 'appXXXXXXXXXXXXXX'.",
        minLength=13,
        maxLength=35,
        pattern="^app[A-Za-z0-9]{10,32}$",
    )


def _table_prop() -> dict[str, Any]:
    return _s(
        "Table id or table name (1-255 non-control characters; names with spaces are allowed).",
        minLength=1,
        maxLength=MAX_TABLE_CHARS,
        pattern="^[^\\x00-\\x1f\\x7f]{1,255}$",
    )


def _record_prop(desc: str = "Airtable record id, e.g. 'recXXXXXXXXXXXXXX'.") -> dict[str, Any]:
    return _s(
        desc,
        minLength=13,
        maxLength=35,
        pattern="^rec[A-Za-z0-9]{10,32}$",
    )


def _offset_prop() -> dict[str, Any]:
    return _s(
        "Opaque pagination offset taken from a previous call's 'offset' field.",
        minLength=1,
        maxLength=MAX_OFFSET_CHARS,
    )


def _page_size_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_PAGE_SIZE,
        "default": DEFAULT_PAGE_SIZE,
        "description": f"Page size (1-{MAX_PAGE_SIZE}, default {DEFAULT_PAGE_SIZE}).",
    }


def _max_records_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_MAX_RECORDS,
        "description": f"Maximum total records to return per call (1-{MAX_MAX_RECORDS}).",
    }


def _fields_prop(desc: str, *, min_properties: int = 0) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "object", "description": desc}
    if min_properties:
        prop["minProperties"] = min_properties
    return prop


def _typecast_prop() -> dict[str, Any]:
    return _b(
        "When true, Airtable converts string values into the linked field type. "
        "Default false."
    )


def _create_record_item_prop() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "fields": _fields_prop("JSON object mapping field names to values."),
        },
        "required": ["fields"],
        "additionalProperties": False,
    }


def _update_record_item_prop() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "id": _record_prop(),
            "fields": _fields_prop(
                "JSON object mapping field names to updated values.",
                min_properties=1,
            ),
        },
        "required": ["id", "fields"],
        "additionalProperties": False,
    }


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Report the auth mode, whether an Airtable Personal Access Token is stored, "
        "whether Airtable accepts it (live probe of list bases), and the active API "
        "base URL. Never returns any part of the token.",
        dict,
    ),
    _Tool(
        "list_bases",
        "List the Airtable bases the Personal Access Token can access. Returns base "
        "ids, names and permission levels. Paginate with 'offset' when available.",
        lambda: {"offset": _offset_prop()},
    ),
    _Tool(
        "get_base_schema",
        "List the tables, fields and views of one Airtable base (schema metadata only, "
        "no records).",
        lambda: {"base_id": _base_prop()},
        ("base_id",),
    ),
    _Tool(
        "list_records",
        "List records from a table, optionally filtered by a view name or Airtable "
        "filterByFormula, and sorted by one field. Returns sanitized records "
        "(id, createdTime, fields). 'pageSize' is 1-100 (default 100); 'maxRecords' "
        "optionally caps total records (1-100); pass 'offset' from a previous result "
        "for the next page. Side-effect free.",
        lambda: {
            "base_id": _base_prop(),
            "table": _table_prop(),
            "view": _s(
                "Optional view name or id to filter records.",
                minLength=1,
                maxLength=255,
                pattern="^[^\\x00-\\x1f\\x7f]{1,255}$",
            ),
            "filterByFormula": _s(
                "Optional Airtable formula expression, e.g. \"{Status}='Open'\".",
                maxLength=MAX_FORMULA_CHARS,
            ),
            "maxRecords": _max_records_prop(),
            "pageSize": _page_size_prop(),
            "offset": _offset_prop(),
            "sort_field": _s(
                "Optional field name to sort by (matches Airtable sort[0][field]).",
                minLength=1,
                maxLength=255,
            ),
            "sort_direction": _s(
                "Sort direction when sort_field is set: 'asc' or 'desc' (default 'asc').",
                enum=list(_SORT_DIRECTIONS),
            ),
        },
        ("base_id", "table"),
    ),
    _Tool(
        "get_record",
        "Get one record by base id, table name/id and record id. Returns a sanitized "
        "record (id, createdTime, fields). Side-effect free.",
        lambda: {
            "base_id": _base_prop(),
            "table": _table_prop(),
            "record_id": _record_prop(),
        },
        ("base_id", "table", "record_id"),
    ),
    _Tool(
        "create_record",
        "Side effect: create one record in a table. 'fields' must be a JSON object "
        "mapping field names to values; optional 'typecast' allows Airtable to coerce "
        "string values into field types. Returns the created sanitized record.",
        lambda: {
            "base_id": _base_prop(),
            "table": _table_prop(),
            "fields": _fields_prop("JSON object mapping field names to values."),
            "typecast": _typecast_prop(),
        },
        ("base_id", "table", "fields"),
    ),
    _Tool(
        "create_records",
        "Side effect: create 1-10 records in a table in one request. Each record is "
        "an object with a 'fields' JSON object; optional 'typecast' applies to all. "
        "Returns the created sanitized records.",
        lambda: {
            "base_id": _base_prop(),
            "table": _table_prop(),
            "records": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_BATCH_RECORDS,
                "items": _create_record_item_prop(),
                "description": "1-10 record objects with 'fields'.",
            },
            "typecast": _typecast_prop(),
        },
        ("base_id", "table", "records"),
    ),
    _Tool(
        "update_record",
        "Side effect: partially update one record by base id, table and record id. "
        "'fields' must be a non-empty JSON object of field names to new values; "
        "optional 'typecast' coerces string values. Returns the updated sanitized "
        "record.",
        lambda: {
            "base_id": _base_prop(),
            "table": _table_prop(),
            "record_id": _record_prop(),
            "fields": _fields_prop(
                "JSON object mapping field names to updated values.",
                min_properties=1,
            ),
            "typecast": _typecast_prop(),
        },
        ("base_id", "table", "record_id", "fields"),
    ),
    _Tool(
        "update_records",
        "Side effect: partially update 1-10 records in one request. Each record "
        "object needs an 'id' and a non-empty 'fields' JSON object; optional "
        "'typecast' applies to all. Returns the updated sanitized records.",
        lambda: {
            "base_id": _base_prop(),
            "table": _table_prop(),
            "records": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_BATCH_RECORDS,
                "items": _update_record_item_prop(),
                "description": "1-10 record objects with 'id' and 'fields'.",
            },
            "typecast": _typecast_prop(),
        },
        ("base_id", "table", "records"),
    ),
    _Tool(
        "delete_record",
        "DESTRUCTIVE: permanently delete one record by base id, table and record id. "
        "Cannot be undone.",
        lambda: {
            "base_id": _base_prop(),
            "table": _table_prop(),
            "record_id": _record_prop(),
        },
        ("base_id", "table", "record_id"),
    ),
    _Tool(
        "delete_records",
        "DESTRUCTIVE: permanently delete 1-10 records from a table in one request. "
        "Cannot be undone.",
        lambda: {
            "base_id": _base_prop(),
            "table": _table_prop(),
            "record_ids": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_BATCH_RECORDS,
                "items": _record_prop(),
                "description": "1-10 record ids to delete.",
            },
        },
        ("base_id", "table", "record_ids"),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class AirtablePlugin(MCPPlugin):
    """Airtable connector backed by one stored Personal Access Token."""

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
            return ConnectResult(
                status=Status.NOT_CONNECTED, message="No Airtable Personal Access Token."
            )
        status = self._probe()
        messages = {
            Status.CONNECTED: "Connected with the stored Airtable Personal Access Token.",
            Status.AUTH_EXPIRED: "Airtable rejected the Personal Access Token.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "Airtable is unavailable.")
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
                "No Airtable Personal Access Token is stored. Connect the plugin.",
            )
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
                _url("/meta/bases"),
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
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Airtable is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(response, code)
        return response

    def _read_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> dict[str, Any]:
        response = self._send(method, path, params=params, json_body=json_body)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Airtable returned an invalid response.", True
            )
        return body

    def _read(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._read_json("GET", path, params=params)

    def _write(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> dict[str, Any]:
        return self._read_json(method, path, params=params, json_body=json_body)

    def _table_path(self, base_id: str, table: str) -> str:
        return f"/{_seg(base_id)}/{_seg(table)}"

    # --- handlers: account / metadata --------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        token_present = self._token() is not None
        if not token_present:
            return {
                "mode": AuthMode.API_KEY.value,
                "credential_present": False,
                "connected": False,
                "status": Status.NOT_CONNECTED.value,
                "base_url": _base_url(),
            }
        status = self._probe()
        return {
            "mode": AuthMode.API_KEY.value,
            "credential_present": True,
            "connected": status is Status.CONNECTED,
            "status": status.value,
            "base_url": _base_url(),
        }

    def _tool_list_bases(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {}
        offset = _offset_arg(args)
        if offset is not None:
            params["offset"] = offset
        body = self._read("/meta/bases", params or None)
        bases = body.get("bases")
        if not isinstance(bases, list):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Airtable returned an invalid response.", True
            )
        return {"bases": bases, "count": len(bases), "offset": _next_offset(body)}

    def _tool_get_base_schema(self, args: dict[str, Any]) -> dict[str, Any]:
        base_id = _base_id_arg(args)
        body = self._read(f"/meta/bases/{_seg(base_id)}/tables")
        tables = body.get("tables")
        if not isinstance(tables, list):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Airtable returned an invalid response.", True
            )
        return {"base_id": base_id, "tables": tables, "count": len(tables)}

    # --- handlers: records -------------------------------------------

    def _tool_list_records(self, args: dict[str, Any]) -> dict[str, Any]:
        base_id = _base_id_arg(args)
        table = _table_arg(args)
        page_size = _page_size_arg(args)
        params: dict[str, Any] = {"pageSize": page_size}
        max_records = _max_records_arg(args)
        if max_records is not None:
            params["maxRecords"] = max_records
        view = _opt_str(args, "view", max_len=255)
        if view is not None:
            params["view"] = view
        formula = _opt_str(args, "filterByFormula", max_len=MAX_FORMULA_CHARS)
        if formula is not None:
            params["filterByFormula"] = formula
        offset = _offset_arg(args)
        if offset is not None:
            params["offset"] = offset
        sort_field = _opt_str(args, "sort_field", max_len=255)
        sort_direction = _optional_enum(args, "sort_direction", _SORT_DIRECTIONS)
        if sort_direction is not None and sort_field is None:
            raise _Fail(
                _INVALID_ARGUMENTS, "'sort_direction' requires 'sort_field'."
            )
        if sort_field is not None:
            params["sort[0][field]"] = sort_field
            params["sort[0][direction]"] = sort_direction or "asc"
        body = self._read(self._table_path(base_id, table), params)
        records = _sanitize_records(body.get("records"))
        return {
            "records": records,
            "count": len(records),
            "pageSize": page_size,
            "offset": _next_offset(body),
        }

    def _tool_get_record(self, args: dict[str, Any]) -> dict[str, Any]:
        base_id = _base_id_arg(args)
        table = _table_arg(args)
        record_id = _record_id_arg(args)
        body = self._read(f"{self._table_path(base_id, table)}/{_seg(record_id)}")
        return {"record": _sanitize_record(body)}

    def _tool_create_record(self, args: dict[str, Any]) -> dict[str, Any]:
        base_id = _base_id_arg(args)
        table = _table_arg(args)
        fields = _fields_arg(args)
        typecast = _optional_bool(args, "typecast")
        request_body: dict[str, Any] = {"fields": fields}
        if typecast is not None:
            request_body["typecast"] = typecast
        body = self._write(
            "POST", self._table_path(base_id, table), json_body=request_body
        )
        return {"record": _sanitize_record(body)}

    def _tool_create_records(self, args: dict[str, Any]) -> dict[str, Any]:
        base_id = _base_id_arg(args)
        table = _table_arg(args)
        records = _records_arg(args, require_id=False)
        typecast = _optional_bool(args, "typecast")
        request_body: dict[str, Any] = {"records": records}
        if typecast is not None:
            request_body["typecast"] = typecast
        body = self._write(
            "POST", self._table_path(base_id, table), json_body=request_body
        )
        created = _sanitize_records(body.get("records"))
        return {"records": created, "count": len(created)}

    def _tool_update_record(self, args: dict[str, Any]) -> dict[str, Any]:
        base_id = _base_id_arg(args)
        table = _table_arg(args)
        record_id = _record_id_arg(args)
        fields = _fields_arg(args, require_non_empty=True)
        typecast = _optional_bool(args, "typecast")
        request_body: dict[str, Any] = {"fields": fields}
        if typecast is not None:
            request_body["typecast"] = typecast
        path = f"{self._table_path(base_id, table)}/{_seg(record_id)}"
        body = self._write("PATCH", path, json_body=request_body)
        return {"record": _sanitize_record(body)}

    def _tool_update_records(self, args: dict[str, Any]) -> dict[str, Any]:
        base_id = _base_id_arg(args)
        table = _table_arg(args)
        records = _records_arg(args, require_id=True)
        typecast = _optional_bool(args, "typecast")
        request_body: dict[str, Any] = {"records": records}
        if typecast is not None:
            request_body["typecast"] = typecast
        body = self._write(
            "PATCH", self._table_path(base_id, table), json_body=request_body
        )
        updated = _sanitize_records(body.get("records"))
        return {"records": updated, "count": len(updated)}

    def _tool_delete_record(self, args: dict[str, Any]) -> dict[str, Any]:
        base_id = _base_id_arg(args)
        table = _table_arg(args)
        record_id = _record_id_arg(args)
        path = f"{self._table_path(base_id, table)}/{_seg(record_id)}"
        body = self._write("DELETE", path)
        deleted = body.get("deleted")
        return {
            "deleted": deleted if isinstance(deleted, bool) else True,
            "id": record_id,
        }

    def _tool_delete_records(self, args: dict[str, Any]) -> dict[str, Any]:
        base_id = _base_id_arg(args)
        table = _table_arg(args)
        record_ids = _record_ids_arg(args)
        body = self._write(
            "DELETE",
            self._table_path(base_id, table),
            params={"records[]": list(record_ids)},
        )
        raw_records = body.get("records")
        if not isinstance(raw_records, list):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Airtable returned an invalid response.", True
            )
        deleted_records: list[dict[str, Any]] = []
        for item in raw_records:
            if not isinstance(item, dict):
                raise _Fail(
                    _UPSTREAM_UNAVAILABLE,
                    "Airtable returned an invalid response.",
                    True,
                )
            deleted_records.append(
                {
                    "id": item.get("id") if isinstance(item.get("id"), str) else None,
                    "deleted": (
                        item.get("deleted")
                        if isinstance(item.get("deleted"), bool)
                        else True
                    ),
                }
            )
        return {"records": deleted_records, "count": len(deleted_records)}
