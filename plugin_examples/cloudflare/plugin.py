"""Cloudflare connector plugin (API token via the ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_cloudflare``
and resolves ``CloudflarePlugin`` from the manifest entry
``plugin:CloudflarePlugin``. It advertises only ``api_key`` auth: the owner
supplies a Cloudflare **API token**, the core stores it at ``core.api_key`` and
this plugin sends it as:

    Authorization: Bearer <token>

All requests target the Cloudflare API v4,
``https://api.cloudflare.com/client/v4`` by default, overridable with
``CUSTOM_MCP_CLOUDFLARE_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout.
* Zone, account, DNS record and setting identifiers are validated and always
  quoted with ``urllib.parse.quote(value, safe="")`` before being placed in a
  URL path; raw input is never interpolated.
* Cloudflare wraps responses in ``{success, errors, result, result_info}``.
  :meth:`CloudflarePlugin._envelope` validates that envelope, never echoes raw
  upstream error text (only HTTP status and numeric error codes), and safely
  extracts pagination metadata from ``result_info``.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool`
  turns them into ``ToolResult.failure``. No credential is ever put in a result,
  a log line or a storage value.
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
* No account-specific state is cached on the plugin instance; credentials are
  read from ``ctx.secrets`` on every call.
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
    Status,
    Tool,
    ToolResult,
)

#: Reserved scoped secret key the core writes before ``on_api_key_set``.
CORE_API_KEY = "core.api_key"

#: Environment override for the API base URL (read at call time).
BASE_URL_ENV = "CUSTOM_MCP_CLOUDFLARE_BASE_URL"
DEFAULT_BASE_URL = "https://api.cloudflare.com/client/v4"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: Cloudflare pagination bounds (the API caps ``per_page`` at 50).
DEFAULT_PER_PAGE = 25
MAX_PER_PAGE = 50

#: Output bounds so one call cannot flood the caller.
MAX_OUTPUT_CHARS = 150_000
MAX_DNS_CONTENT_CHARS = 10_000
MAX_PURGE_FILES = 500
MAX_PURGE_TAGS = 500
MAX_PURGE_URL_CHARS = 4096
MAX_PURGE_TAG_CHARS = 1024

#: Stable failure codes.
_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

_DNS_TYPES = (
    "A",
    "AAAA",
    "CNAME",
    "MX",
    "TXT",
    "NS",
    "SRV",
    "CAA",
    "PTR",
    "SPF",
    "LOC",
    "URI",
    "HTTPS",
    "SVCB",
)

_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SETTING_ID_RE = re.compile(r"[a-z0-9_]{1,64}")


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


def _error_codes(payload: Any) -> list[int]:
    """Extract a bounded list of numeric Cloudflare error codes safely."""
    if not isinstance(payload, dict):
        return []
    errors = payload.get("errors")
    if not isinstance(errors, list):
        return []
    codes: list[int] = []
    for item in errors[:5]:
        if isinstance(item, dict):
            code = item.get("code")
            if isinstance(code, int) and not isinstance(code, bool):
                codes.append(code)
    return codes


def _codes_suffix(payload: Any) -> str:
    """Format numeric error codes (never raw upstream messages)."""
    codes = _error_codes(payload)
    if not codes:
        return ""
    return f" (code {', '.join(str(code) for code in codes)})"


def _raise_for_status(code: int, payload: Any) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Cloudflare rejected the API token, or the token lacks the required permissions.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Cloudflare resource was not found.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Cloudflare API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Cloudflare API is unavailable.", True)
    raise _Fail(
        _UPSTREAM_ERROR,
        f"Cloudflare returned status {code}{_codes_suffix(payload)}.",
    )


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _reject_control(value: str, key: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must not contain control characters.")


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
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Cloudflare identifier "
            "(1-64 letters, digits, underscores or hyphens).",
        )
    return value


def _opt_id_arg(args: dict[str, Any], key: str) -> str | None:
    if args.get(key) is None:
        return None
    return _id_arg(args, key)


def _setting_id_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=64)
    if _SETTING_ID_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a lowercase setting id (letters, digits or underscores).",
        )
    return value


def _dns_name_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=255)
    _reject_control(value, key)
    return value


def _dns_content_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=MAX_DNS_CONTENT_CHARS)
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
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _page_args(args: dict[str, Any]) -> tuple[int, int]:
    """Return ``(page, per_page)`` with ``per_page`` clamped to ``MAX_PER_PAGE``."""
    page = args.get("page", 1)
    if isinstance(page, bool) or not isinstance(page, int):
        raise _Fail(_INVALID_ARGUMENTS, "'page' must be an integer.")
    if page < 1:
        raise _Fail(_INVALID_ARGUMENTS, "'page' must be at least 1.")
    per_page = args.get("per_page", DEFAULT_PER_PAGE)
    if isinstance(per_page, bool) or not isinstance(per_page, int):
        raise _Fail(_INVALID_ARGUMENTS, "'per_page' must be an integer.")
    if per_page < 1:
        raise _Fail(_INVALID_ARGUMENTS, "'per_page' must be at least 1.")
    return page, min(per_page, MAX_PER_PAGE)


def _ttl_arg(args: dict[str, Any]) -> int:
    value = args.get("ttl")
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'ttl' must be an integer.")
    if value == 1:
        return 1
    if not 60 <= value <= 86400:
        raise _Fail(
            _INVALID_ARGUMENTS,
            "'ttl' must be 1 (automatic) or between 60 and 86400 seconds.",
        )
    return value


def _priority_arg(args: dict[str, Any]) -> int:
    value = args.get("priority")
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'priority' must be an integer.")
    if not 0 <= value <= 65535:
        raise _Fail(_INVALID_ARGUMENTS, "'priority' must be between 0 and 65535.")
    return value


def _string_list_arg(
    value: Any, key: str, *, max_items: int, max_len: int
) -> list[str]:
    if not isinstance(value, list):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an array of strings.")
    if not 1 <= len(value) <= max_items:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must contain between 1 and {max_items} items.",
        )
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _Fail(_INVALID_ARGUMENTS, f"'{key}' items must be non-empty strings.")
        if len(item) > max_len:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{key}' items must be at most {max_len} characters.",
            )
        _reject_control(item, key)
        items.append(item)
    return items


def _purge_body(args: dict[str, Any]) -> tuple[dict[str, Any], str, int]:
    """Validate purge selectors and return ``(body, mode, item_count)``."""
    files = args.get("files")
    tags = args.get("tags")
    purge_everything = args.get("purge_everything", False)
    if not isinstance(purge_everything, bool):
        raise _Fail(_INVALID_ARGUMENTS, "'purge_everything' must be a boolean.")
    has_files = files is not None
    has_tags = tags is not None
    if purge_everything and (has_files or has_tags):
        raise _Fail(
            _INVALID_ARGUMENTS,
            "Use either 'purge_everything' or 'files'/'tags', not both.",
        )
    if not purge_everything and not has_files and not has_tags:
        raise _Fail(
            _INVALID_ARGUMENTS,
            "Provide 'purge_everything': true, or exactly one of 'files' or 'tags'.",
        )
    if has_files and has_tags:
        raise _Fail(_INVALID_ARGUMENTS, "Provide only one of 'files' or 'tags'.")
    if purge_everything:
        return {"purge_everything": True}, "everything", 0
    if has_files:
        items = _string_list_arg(
            files, "files", max_items=MAX_PURGE_FILES, max_len=MAX_PURGE_URL_CHARS
        )
        return {"files": items}, "files", len(items)
    if has_tags:
        items = _string_list_arg(
            tags, "tags", max_items=MAX_PURGE_TAGS, max_len=MAX_PURGE_TAG_CHARS
        )
        return {"tags": items}, "tags", len(items)
    raise _Fail(_INVALID_ARGUMENTS, "No cache purge selector was provided.")


def _result_info(body: dict[str, Any]) -> dict[str, int]:
    """Extract bounded integer pagination metadata from ``result_info``."""
    info = body.get("result_info")
    if not isinstance(info, dict):
        return {}
    meta: dict[str, int] = {}
    for key in ("page", "per_page", "count", "total_count", "total_pages"):
        value = info.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            meta[key] = value
    return meta


def _next_page(meta: dict[str, int]) -> int | None:
    page = meta.get("page")
    total_pages = meta.get("total_pages")
    if page is None or total_pages is None:
        return None
    if page >= 1 and page < total_pages:
        return page + 1
    return None


def _safe_status(value: Any) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    return value


def _result_dict(body: dict[str, Any]) -> dict[str, Any]:
    result = body.get("result")
    if not isinstance(result, dict):
        raise _Fail(_UPSTREAM_UNAVAILABLE, "Cloudflare returned an invalid response.", True)
    return result


def _result_list(body: dict[str, Any]) -> list[Any]:
    result = body.get("result")
    if not isinstance(result, list):
        raise _Fail(_UPSTREAM_UNAVAILABLE, "Cloudflare returned an invalid response.", True)
    return result


def _bound_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = json.dumps(payload, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Narrow the request or paginate with 'page'.",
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


def _zone_id_prop() -> dict[str, Any]:
    return _s(
        "Cloudflare zone id (32-character identifier from list_zones).",
        minLength=1,
        maxLength=64,
        pattern="^[A-Za-z0-9_-]{1,64}$",
    )


def _account_id_prop() -> dict[str, Any]:
    return _s(
        "Cloudflare account id (32-character identifier from list_accounts).",
        minLength=1,
        maxLength=64,
        pattern="^[A-Za-z0-9_-]{1,64}$",
    )


def _record_id_prop() -> dict[str, Any]:
    return _s(
        "Cloudflare DNS record id (from list_dns_records).",
        minLength=1,
        maxLength=64,
        pattern="^[A-Za-z0-9_-]{1,64}$",
    )


def _setting_id_prop() -> dict[str, Any]:
    return _s(
        "Zone setting id, e.g. 'ssl', 'always_use_https' or 'min_tls_version'.",
        minLength=1,
        maxLength=64,
        pattern="^[a-z0-9_]{1,64}$",
    )


def _dns_type_prop() -> dict[str, Any]:
    return _e("DNS record type.", _DNS_TYPES)


def _dns_name_prop() -> dict[str, Any]:
    return _s(
        "DNS record name (fully qualified, e.g. 'www.example.com'; '@' for the zone apex).",
        minLength=1,
        maxLength=255,
    )


def _dns_content_prop() -> dict[str, Any]:
    return _s(
        "DNS record content (e.g. an IP address, hostname or TXT value).",
        minLength=1,
        maxLength=MAX_DNS_CONTENT_CHARS,
    )


def _ttl_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": 86400,
        "description": "TTL in seconds: 1 for automatic, or 60-86400.",
    }


def _proxied_prop() -> dict[str, Any]:
    return _b("Whether the record is proxied through Cloudflare (only for proxiable types).")


def _priority_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 0,
        "maximum": 65535,
        "description": "Record priority (used by MX and SRV records).",
    }


def _page_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "default": 1,
        "description": "Page number to fetch (1-based, default 1).",
    }


def _per_page_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_PER_PAGE,
        "default": DEFAULT_PER_PAGE,
        "description": f"Items per page (1-{MAX_PER_PAGE}, default {DEFAULT_PER_PAGE}).",
    }


def _pagination_props() -> dict[str, Any]:
    return {"page": _page_prop(), "per_page": _per_page_prop()}


def _string_list_prop(
    desc: str, *, max_items: int, max_len: int
) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": max_len},
        "minItems": 1,
        "maxItems": max_items,
        "description": desc,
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
        "Verify the stored Cloudflare API token with GET /user/tokens/verify and report "
        "whether a token is stored, whether verification succeeded, the token status and "
        "the API base URL. Never returns any part of the token.",
        dict,
    ),
    _Tool(
        "list_accounts",
        "List the Cloudflare accounts the API token can access. Paginate with 'page' and "
        "'per_page'; the result includes 'pagination' and 'next_page'.",
        lambda: {**_pagination_props()},
    ),
    _Tool(
        "list_zones",
        "List the Cloudflare zones (domains) the API token can access, optionally filtered "
        "by exact zone name or account id. Paginate with 'page' and 'per_page'; the result "
        "includes 'pagination' and 'next_page'.",
        lambda: {
            "name": _s("Exact zone name filter, e.g. 'example.com'.", minLength=1, maxLength=255),
            "account_id": _account_id_prop(),
            **_pagination_props(),
        },
    ),
    _Tool(
        "get_zone",
        "Get one Cloudflare zone by zone_id, including status, name servers, plan and "
        "account details.",
        lambda: {"zone_id": _zone_id_prop()},
        ("zone_id",),
    ),
    _Tool(
        "list_dns_records",
        "List DNS records in a zone, optionally filtered by record type and exact name. "
        "Paginate with 'page' and 'per_page'; the result includes 'pagination' and "
        "'next_page'.",
        lambda: {
            "zone_id": _zone_id_prop(),
            "type": _dns_type_prop(),
            "name": _s("Exact DNS record name filter.", minLength=1, maxLength=255),
            **_pagination_props(),
        },
        ("zone_id",),
    ),
    _Tool(
        "get_dns_record",
        "Get one DNS record in a zone by zone_id and record_id.",
        lambda: {"zone_id": _zone_id_prop(), "record_id": _record_id_prop()},
        ("zone_id", "record_id"),
    ),
    _Tool(
        "create_dns_record",
        "Side effect: create a DNS record in a zone. Requires type, name and content; ttl "
        "(1 for automatic or 60-86400 seconds), proxied and priority are optional. Returns "
        "the created record.",
        lambda: {
            "zone_id": _zone_id_prop(),
            "type": _dns_type_prop(),
            "name": _dns_name_prop(),
            "content": _dns_content_prop(),
            "ttl": _ttl_prop(),
            "proxied": _proxied_prop(),
            "priority": _priority_prop(),
        },
        ("zone_id", "type", "name", "content"),
    ),
    _Tool(
        "update_dns_record",
        "Side effect: partially update a DNS record in a zone (PATCH). Provide at least one "
        "of type, name, content, ttl, proxied or priority. Returns the updated record.",
        lambda: {
            "zone_id": _zone_id_prop(),
            "record_id": _record_id_prop(),
            "type": _dns_type_prop(),
            "name": _dns_name_prop(),
            "content": _dns_content_prop(),
            "ttl": _ttl_prop(),
            "proxied": _proxied_prop(),
            "priority": _priority_prop(),
        },
        ("zone_id", "record_id"),
    ),
    _Tool(
        "delete_dns_record",
        "DESTRUCTIVE: permanently delete a DNS record in a zone by zone_id and record_id. "
        "Traffic for the affected hostnames may stop resolving. Cannot be undone.",
        lambda: {"zone_id": _zone_id_prop(), "record_id": _record_id_prop()},
        ("zone_id", "record_id"),
    ),
    _Tool(
        "purge_cache",
        "DESTRUCTIVE: purge cached content for a zone from Cloudflare's edge cache. Provide "
        "exactly one selector: 'purge_everything': true (entire cache), 'files' (list of "
        "URLs) or 'tags' (list of cache tags). Purges propagate asynchronously and cannot "
        "be undone.",
        lambda: {
            "zone_id": _zone_id_prop(),
            "purge_everything": _b("Purge the entire cache for the zone."),
            "files": _string_list_prop(
                "URLs to purge (1-500 items, max 4096 characters each).",
                max_items=MAX_PURGE_FILES,
                max_len=MAX_PURGE_URL_CHARS,
            ),
            "tags": _string_list_prop(
                "Cache tags to purge (1-500 items, max 1024 characters each).",
                max_items=MAX_PURGE_TAGS,
                max_len=MAX_PURGE_TAG_CHARS,
            ),
        },
        ("zone_id",),
    ),
    _Tool(
        "list_zone_settings",
        "List the settings (SSL, security level, cache level, ...) configured for a zone.",
        lambda: {"zone_id": _zone_id_prop()},
        ("zone_id",),
    ),
    _Tool(
        "get_zone_setting",
        "Get one setting of a zone by setting id (e.g. 'ssl', 'always_use_https', "
        "'min_tls_version').",
        lambda: {"zone_id": _zone_id_prop(), "setting_id": _setting_id_prop()},
        ("zone_id", "setting_id"),
    ),
    _Tool(
        "list_workers",
        "List the Workers scripts in an account. Paginate with 'page' and 'per_page'; the "
        "result includes 'pagination' and 'next_page'.",
        lambda: {"account_id": _account_id_prop(), **_pagination_props()},
        ("account_id",),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class CloudflarePlugin(MCPPlugin):
    """Cloudflare connector backed by one stored API token."""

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
            return ConnectResult(status=Status.NOT_CONNECTED, message="No Cloudflare API token.")
        status = self._probe()
        messages = {
            Status.CONNECTED: "Connected with the stored Cloudflare API token.",
            Status.AUTH_EXPIRED: "Cloudflare rejected the API token.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "Cloudflare is unavailable.")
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
            raise _Fail(_AUTH_EXPIRED, "No Cloudflare API token is stored. Connect the plugin.")
        return token

    def _headers(self) -> dict[str, str]:
        token = self._require_token()
        if "\r" in token or "\n" in token:
            raise _Fail(_AUTH_EXPIRED, "The stored Cloudflare API token is invalid.")
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        try:
            headers = self._headers()
        except _Fail:
            return Status.AUTH_EXPIRED
        try:
            response = _request(
                "GET",
                _url("/user/tokens/verify"),
                headers=headers,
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
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Cloudflare is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(code, _decode_json(response))
        return response

    def _envelope(self, response: Any, *, allow_empty: bool = False) -> dict[str, Any]:
        body = _decode_json(response)
        if body is None:
            if allow_empty:
                return {"success": True, "result": None}
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Cloudflare returned an invalid response.", True)
        if not isinstance(body, dict) or not isinstance(body.get("success"), bool):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Cloudflare returned an invalid response.", True)
        if body["success"] is not True:
            raise _Fail(
                _UPSTREAM_ERROR,
                "Cloudflare reported an unsuccessful request"
                f"{_codes_suffix(body)}.",
            )
        return body

    def _read(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._send("GET", path, params=params)
        return self._envelope(response)

    def _write(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        response = self._send(method, path, json_body=json_body)
        return self._envelope(response, allow_empty=allow_empty)

    def _list(
        self, path: str, key: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        body = self._read(path, params)
        items = _result_list(body)
        meta = _result_info(body)
        return {
            key: items,
            "count": len(items),
            "pagination": meta,
            "next_page": _next_page(meta),
        }

    # --- handlers: account / token -----------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        base: dict[str, Any] = {
            "mode": AuthMode.API_KEY.value,
            "base_url": _base_url(),
        }
        if self._token() is None:
            return {
                **base,
                "credential_present": False,
                "connected": False,
                "token_status": None,
            }
        body = self._read("/user/tokens/verify")
        result = body.get("result")
        status = _safe_status(result.get("status")) if isinstance(result, dict) else None
        return {
            **base,
            "credential_present": True,
            "connected": True,
            "token_status": status,
        }

    def _tool_list_accounts(self, args: dict[str, Any]) -> dict[str, Any]:
        page, per_page = _page_args(args)
        params = {"page": page, "per_page": per_page}
        return self._list("/accounts", "accounts", params)

    # --- handlers: zones ---------------------------------------------

    def _tool_list_zones(self, args: dict[str, Any]) -> dict[str, Any]:
        page, per_page = _page_args(args)
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        name = _opt_str(args, "name", max_len=255)
        if name is not None:
            _reject_control(name, "name")
            params["name"] = name
        account_id = _opt_id_arg(args, "account_id")
        if account_id is not None:
            params["account.id"] = account_id
        return self._list("/zones", "zones", params)

    def _tool_get_zone(self, args: dict[str, Any]) -> dict[str, Any]:
        zone = _id_arg(args, "zone_id")
        return {"zone": _result_dict(self._read(f"/zones/{_seg(zone)}"))}

    # --- handlers: DNS records ---------------------------------------

    def _tool_list_dns_records(self, args: dict[str, Any]) -> dict[str, Any]:
        zone = _id_arg(args, "zone_id")
        page, per_page = _page_args(args)
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if args.get("type") is not None:
            params["type"] = _enum_arg(args, "type", _DNS_TYPES)
        name = _opt_str(args, "name", max_len=255)
        if name is not None:
            _reject_control(name, "name")
            params["name"] = name
        return self._list(f"/zones/{_seg(zone)}/dns_records", "records", params)

    def _tool_get_dns_record(self, args: dict[str, Any]) -> dict[str, Any]:
        zone = _id_arg(args, "zone_id")
        record = _id_arg(args, "record_id")
        body = self._read(f"/zones/{_seg(zone)}/dns_records/{_seg(record)}")
        return {"record": _result_dict(body)}

    def _tool_create_dns_record(self, args: dict[str, Any]) -> dict[str, Any]:
        zone = _id_arg(args, "zone_id")
        body: dict[str, Any] = {
            "type": _enum_arg(args, "type", _DNS_TYPES),
            "name": _dns_name_arg(args, "name"),
            "content": _dns_content_arg(args, "content"),
        }
        if args.get("ttl") is not None:
            body["ttl"] = _ttl_arg(args)
        if args.get("proxied") is not None:
            body["proxied"] = _bool_arg(args, "proxied", False)
        if args.get("priority") is not None:
            body["priority"] = _priority_arg(args)
        written = self._write(
            "POST", f"/zones/{_seg(zone)}/dns_records", json_body=body
        )
        return {"record": _result_dict(written)}

    def _tool_update_dns_record(self, args: dict[str, Any]) -> dict[str, Any]:
        zone = _id_arg(args, "zone_id")
        record = _id_arg(args, "record_id")
        body: dict[str, Any] = {}
        if args.get("type") is not None:
            body["type"] = _enum_arg(args, "type", _DNS_TYPES)
        if args.get("name") is not None:
            body["name"] = _dns_name_arg(args, "name")
        if args.get("content") is not None:
            body["content"] = _dns_content_arg(args, "content")
        if args.get("ttl") is not None:
            body["ttl"] = _ttl_arg(args)
        if args.get("proxied") is not None:
            body["proxied"] = _bool_arg(args, "proxied", False)
        if args.get("priority") is not None:
            body["priority"] = _priority_arg(args)
        if not body:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide at least one field to update: type, name, content, ttl, "
                "proxied or priority.",
            )
        path = f"/zones/{_seg(zone)}/dns_records/{_seg(record)}"
        return {"record": _result_dict(self._write("PATCH", path, json_body=body))}

    def _tool_delete_dns_record(self, args: dict[str, Any]) -> dict[str, Any]:
        zone = _id_arg(args, "zone_id")
        record = _id_arg(args, "record_id")
        self._write(
            "DELETE",
            f"/zones/{_seg(zone)}/dns_records/{_seg(record)}",
            allow_empty=True,
        )
        return {"deleted": True, "zone_id": zone, "record_id": record}

    # --- handlers: cache purge ---------------------------------------

    def _tool_purge_cache(self, args: dict[str, Any]) -> dict[str, Any]:
        zone = _id_arg(args, "zone_id")
        body, mode, item_count = _purge_body(args)
        self._write("POST", f"/zones/{_seg(zone)}/purge_cache", json_body=body)
        return {
            "purged": True,
            "zone_id": zone,
            "mode": mode,
            "item_count": item_count,
        }

    # --- handlers: zone settings / workers ---------------------------

    def _tool_list_zone_settings(self, args: dict[str, Any]) -> dict[str, Any]:
        zone = _id_arg(args, "zone_id")
        body = self._read(f"/zones/{_seg(zone)}/settings")
        items = _result_list(body)
        return {"settings": items, "count": len(items)}

    def _tool_get_zone_setting(self, args: dict[str, Any]) -> dict[str, Any]:
        zone = _id_arg(args, "zone_id")
        setting = _setting_id_arg(args, "setting_id")
        body = self._read(f"/zones/{_seg(zone)}/settings/{_seg(setting)}")
        return {"setting": _result_dict(body)}

    def _tool_list_workers(self, args: dict[str, Any]) -> dict[str, Any]:
        account = _id_arg(args, "account_id")
        page, per_page = _page_args(args)
        params = {"page": page, "per_page": per_page}
        return self._list(
            f"/accounts/{_seg(account)}/workers/scripts", "workers", params
        )
