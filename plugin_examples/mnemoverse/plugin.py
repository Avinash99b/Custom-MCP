"""Mnemoverse connector plugin (tenant API key via the ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_mnemoverse``
and resolves ``MnemoversePlugin`` from the manifest entry
``plugin:MnemoversePlugin``. It advertises only ``api_key`` auth: the owner
supplies a Mnemoverse tenant API key (``mk_live_...``), the core stores it at
``core.api_key`` and this plugin sends it on every upstream request as:

    X-Api-Key: <key>

All requests target ``https://core.mnemoverse.com/api/v1`` by default,
overridable with ``CUSTOM_MCP_MNEMOVERSE_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout.
* UUID path segments, room ids and query values are validated and quoted with
  ``urllib.parse.quote(value, safe="")``; raw input is never interpolated.
* Arguments are validated defensively before any network call. Numeric page
  limits are bounded, metadata is size-checked, ISO timestamps are shape-checked
  and CR/LF are rejected in header-bound values.
* Minimal account state is kept: no credential, status, or result is cached on
  ``self`` or in module globals, and the key is read from ``ctx.secrets`` on
  every call.
* No API key is ever put in a tool result, description, schema, storage value
  or log line. Vault listing strips every field except value-free metadata.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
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
BASE_URL_ENV = "CUSTOM_MCP_MNEMOVERSE_BASE_URL"
DEFAULT_BASE_URL = "https://core.mnemoverse.com/api/v1"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

MAX_OUTPUT_CHARS = 150_000
MAX_BATCH_ITEMS = 100
MAX_CONCEPTS = 256
MAX_FEEDBACK_CONCEPTS = 256
MAX_METADATA_BYTES = 65_536
MAX_LIST_LIMIT = 100
DEFAULT_RECENT_LIMIT = 20
MAX_TOP_K = 500
DEFAULT_TOP_K = 10
DEFAULT_GRAPH_LIMIT = 100
MAX_GRAPH_LIMIT = 500
MAX_GRAPH_SEEDS = 20
MAX_GRAPH_SEED_CHARS = 200
MAX_IDEMPOTENCY_KEY_CHARS = 240
MAX_CURSOR_CHARS = 512
MAX_ROOM_ID_CHARS = 128

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

_READ_STRATEGIES = ("auto", "precise", "multi_hop", "temporal", "exhaustive")
_READ_ORDERS = ("relevance", "recency")
_RECENT_BASES = ("event", "added")
_INVITE_SCOPES = ("read", "read_write")
_AUTHOR_FIELDS = ("principal", "agent", "agent_name", "client_env", "is_external")

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_ROOM_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_IDEMPOTENCY_RE = re.compile(r"[A-Za-z0-9._:-]{1,240}")
_CURSOR_RE = re.compile(r"[A-Za-z0-9_=-]{1,512}")
_SAFE_ERROR_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_SAFE_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_ISO_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:[Zz]|[+-]\d{2}:\d{2})?"
)
_ALIAS_RE = re.compile(r"[A-Za-z0-9._-]{1,200}")

_VAULT_METADATA_FIELDS = ("alias", "context", "created_at", "concepts", "retired_at")
_VAULT_RETIRE_FIELDS = ("alias", "atom_id", "retired_at")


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
    configured = os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL)
    base = configured.strip().rstrip("/")
    return base or DEFAULT_BASE_URL


def _url(path: str) -> str:
    """Join the configured base URL with a leading-slash API path."""
    return f"{_base_url()}{path}"


def _seg(value: str) -> str:
    """Percent-encode a path segment so it cannot reshape the URL."""
    return quote(value, safe="")


def _has_crlf(value: str) -> bool:
    return "\r" in value or "\n" in value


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
    except (ValueError, TypeError, AttributeError):
        return None


def _safe_error_code(response: Any) -> str | None:
    """Extract only a validated machine-readable error code from an error body."""
    body = _decode_json(response)
    if not isinstance(body, dict):
        return None
    code = body.get("code")
    if isinstance(code, str) and _SAFE_ERROR_CODE_RE.fullmatch(code):
        return code
    return None


def _safe_token(value: Any) -> str | None:
    """Keep a short machine-safe token, dropping arbitrary upstream prose."""
    if isinstance(value, str) and _SAFE_TOKEN_RE.fullmatch(value):
        return value
    return None


def _raise_for_status(code: int, response: Any) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Mnemoverse rejected the API key, or it cannot access this resource.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Mnemoverse resource was not found.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Mnemoverse API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Mnemoverse API is unavailable.", True)
    safe_code = _safe_error_code(response)
    if safe_code is not None:
        raise _Fail(
            _UPSTREAM_ERROR,
            f"The Mnemoverse API rejected the request ({safe_code}).",
        )
    raise _Fail(
        _UPSTREAM_ERROR,
        f"The Mnemoverse API rejected the request (status {code}).",
    )


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _req_str(
    args: dict[str, Any],
    key: str,
    *,
    min_len: int = 1,
    max_len: int,
    strip_check: bool = False,
) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if len(value) < min_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at least {min_len} characters.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    if strip_check and not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    return value


def _opt_str(
    args: dict[str, Any],
    key: str,
    *,
    max_len: int,
    allow_empty: bool = True,
) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    if not allow_empty and not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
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


def _opt_enum_arg(
    args: dict[str, Any], key: str, allowed: tuple[str, ...]
) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _int_arg(
    args: dict[str, Any],
    key: str,
    *,
    minimum: int,
    maximum: int,
    default: int | None = None,
    clamp_max: bool = False,
) -> int:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer.")
    if value < minimum:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at least {minimum}.")
    if value > maximum:
        if clamp_max:
            return maximum
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {maximum}.")
    return value


def _number_arg(
    args: dict[str, Any],
    key: str,
    *,
    minimum: float,
    maximum: float,
    default: float | None = None,
) -> float:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a number.")
    number = float(value)
    if number < minimum or number > maximum:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be between {minimum} and {maximum}."
        )
    return number


def _opt_number_arg(
    args: dict[str, Any], key: str, *, minimum: float
) -> float | None:
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a number.")
    number = float(value)
    if number < minimum:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at least {minimum}.")
    return number


def _uuid_value(value: Any, label: str) -> str:
    if not isinstance(value, str) or _UUID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{label}' must be a UUID.")
    return value


def _uuid_arg(args: dict[str, Any], key: str) -> str:
    return _uuid_value(args.get(key), key)


def _uuid_list(value: Any, label: str, *, minimum: int, maximum: int) -> list[str]:
    if not isinstance(value, list):
        raise _Fail(_INVALID_ARGUMENTS, f"'{label}' must be a list of UUIDs.")
    if len(value) < minimum:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{label}' must contain at least {minimum} item(s)."
        )
    if len(value) > maximum:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{label}' must contain at most {maximum} items."
        )
    return [_uuid_value(item, f"{label}[]") for item in value]


def _string_list(
    value: Any,
    label: str,
    *,
    minimum: int = 0,
    maximum: int,
    item_max_len: int | None = None,
    item_strip_check: bool = False,
) -> list[str]:
    if not isinstance(value, list):
        raise _Fail(_INVALID_ARGUMENTS, f"'{label}' must be a list of strings.")
    if len(value) < minimum:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{label}' must contain at least {minimum} item(s)."
        )
    if len(value) > maximum:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{label}' must contain at most {maximum} items."
        )
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise _Fail(_INVALID_ARGUMENTS, f"'{label}' must contain only strings.")
        if item_max_len is not None and len(item) > item_max_len:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"Each item in '{label}' must be at most {item_max_len} characters.",
            )
        if item_strip_check and not item.strip():
            raise _Fail(
                _INVALID_ARGUMENTS, f"'{label}' items must be non-empty strings."
            )
        result.append(item)
    return result


def _iso_arg(args: dict[str, Any], key: str) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an ISO 8601 timestamp.")
    if _ISO_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an ISO 8601 timestamp.")
    normalized = value.replace("Z", "+00:00").replace("z", "+00:00")
    try:
        datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be an ISO 8601 timestamp."
        ) from exc
    return value


def _concept_filter_arg(args: dict[str, Any], key: str, *, max_len: int = 200) -> str | None:
    value = _opt_str(args, key, max_len=max_len, allow_empty=False)
    if value is None:
        return None
    if "\x00" in value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _metadata_arg(args: dict[str, Any]) -> dict[str, Any] | None:
    value = args.get("metadata")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _Fail(_INVALID_ARGUMENTS, "'metadata' must be an object.")
    try:
        encoded = json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as exc:
        raise _Fail(
            _INVALID_ARGUMENTS, "'metadata' must be strict JSON-serializable data."
        ) from exc
    if len(encoded) > MAX_METADATA_BYTES:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'metadata' must serialize to at most {MAX_METADATA_BYTES} bytes.",
        )
    return value


def _author_arg(args: dict[str, Any]) -> dict[str, Any] | None:
    value = args.get("author")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _Fail(_INVALID_ARGUMENTS, "'author' must be an object.")
    unknown = [key for key in value if key not in _AUTHOR_FIELDS]
    if unknown:
        raise _Fail(_INVALID_ARGUMENTS, "'author' contains unsupported fields.")
    author: dict[str, Any] = {}
    for key in _AUTHOR_FIELDS:
        if key not in value:
            continue
        field_value = value[key]
        if key == "is_external":
            if field_value is None:
                continue
            if not isinstance(field_value, bool):
                raise _Fail(_INVALID_ARGUMENTS, "'author.is_external' must be a boolean.")
            author[key] = field_value
        else:
            if field_value is None:
                continue
            if not isinstance(field_value, str):
                raise _Fail(_INVALID_ARGUMENTS, f"'author.{key}' must be a string.")
            if len(field_value) > 500 or "\x00" in field_value:
                raise _Fail(
                    _INVALID_ARGUMENTS, f"'author.{key}' is invalid."
                )
            author[key] = field_value
    return author


def _write_item(item: Any, *, allow_supersedes: bool) -> dict[str, Any]:
    """Validate and build one memory write body from an args/item mapping."""
    if not isinstance(item, dict):
        raise _Fail(_INVALID_ARGUMENTS, "Each memory write item must be an object.")
    allowed = {
        "content",
        "concepts",
        "domain",
        "fingerprint",
        "metadata",
        "external_ref",
        "occurred_at",
        "author",
    }
    if allow_supersedes:
        allowed.add("supersedes")
    unknown = [key for key in item if key not in allowed]
    if unknown:
        raise _Fail(_INVALID_ARGUMENTS, "A memory write item contains unsupported fields.")

    content = item.get("content")
    if not isinstance(content, str):
        raise _Fail(_INVALID_ARGUMENTS, "'content' must be a string.")
    if not 1 <= len(content) <= 10_000:
        raise _Fail(_INVALID_ARGUMENTS, "'content' must be 1-10000 characters.")
    body: dict[str, Any] = {"content": content}

    if item.get("concepts") is not None:
        body["concepts"] = _string_list(
            item["concepts"], "concepts", maximum=MAX_CONCEPTS
        )

    domain_value = item.get("domain")
    if domain_value is not None:
        if not isinstance(domain_value, str):
            raise _Fail(_INVALID_ARGUMENTS, "'domain' must be a string.")
        if not 1 <= len(domain_value) <= 100:
            raise _Fail(_INVALID_ARGUMENTS, "'domain' must be 1-100 characters.")
        body["domain"] = domain_value

    fingerprint = _opt_str(item, "fingerprint", max_len=512)
    if fingerprint is not None:
        body["fingerprint"] = fingerprint

    metadata = _metadata_arg(item)
    if metadata is not None:
        body["metadata"] = metadata

    external_ref = _opt_str(item, "external_ref", max_len=255)
    if external_ref is not None:
        if external_ref.startswith("secret:"):
            raise _Fail(
                _INVALID_ARGUMENTS,
                "'external_ref' may not start with 'secret:'.",
            )
        if "\x00" in external_ref:
            raise _Fail(_INVALID_ARGUMENTS, "'external_ref' contains unsupported characters.")
        body["external_ref"] = external_ref

    occurred_at = _iso_arg(item, "occurred_at")
    if occurred_at is not None:
        body["occurred_at"] = occurred_at

    author = _author_arg(item)
    if author is not None:
        body["author"] = author

    if allow_supersedes and item.get("supersedes") is not None:
        supersedes = _uuid_list(
            item["supersedes"], "supersedes", minimum=1, maximum=32
        )
        if len(set(supersedes)) != len(supersedes):
            raise _Fail(_INVALID_ARGUMENTS, "'supersedes' ids must be distinct.")
        if isinstance(domain_value, str) and domain_value.startswith("xroom:"):
            raise _Fail(
                _INVALID_ARGUMENTS,
                "'supersedes' is not allowed with an 'xroom:' domain.",
            )
        body["supersedes"] = supersedes

    return body


def _idempotency_key_arg(args: dict[str, Any]) -> str | None:
    value = args.get("idempotency_key")
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, "'idempotency_key' must be a string.")
    if not value:
        raise _Fail(_INVALID_ARGUMENTS, "'idempotency_key' must be non-empty.")
    if len(value) > MAX_IDEMPOTENCY_KEY_CHARS:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'idempotency_key' must be at most {MAX_IDEMPOTENCY_KEY_CHARS} characters.",
        )
    if _has_crlf(value) or "\x00" in value:
        raise _Fail(
            _INVALID_ARGUMENTS, "'idempotency_key' contains unsupported characters."
        )
    if _IDEMPOTENCY_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            "'idempotency_key' must use only letters, digits, '.', '_', ':' or '-'.",
        )
    return value


def _room_id_arg(args: dict[str, Any], key: str = "room_id") -> str:
    value = _req_str(args, key, max_len=MAX_ROOM_ID_CHARS)
    if _ROOM_ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a valid room id.")
    return value


def _delete_domain_arg(args: dict[str, Any], key: str = "domain") -> str:
    value = _req_str(args, key, min_len=1, max_len=100, strip_check=True)
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must not contain CR, LF or other control characters.",
        )
    return value


def _alias_arg(args: dict[str, Any], key: str = "alias") -> str:
    value = _req_str(args, key, min_len=1, max_len=200)
    if _ALIAS_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must match ^[A-Za-z0-9._-]{{1,200}}$.",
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
        "hint": "Result was too large. Narrow the request or reduce the limit.",
    }


# --------------------------------------------------------------------------
# JSON-Schema fragments (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _b(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _e(desc: str, values: tuple[str, ...], default: str | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string", "enum": list(values), "description": desc}
    if default is not None:
        schema["default"] = default
    return schema


def _uuid_prop(desc: str) -> dict[str, Any]:
    return _s(
        desc,
        format="uuid",
        minLength=14,
        maxLength=36,
        pattern=(
            "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
            "[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
        ),
    )


def _room_id_prop() -> dict[str, Any]:
    return _s(
        "Room id (room_<ulid>).",
        minLength=1,
        maxLength=MAX_ROOM_ID_CHARS,
        pattern="^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
    )


def _date_time_prop(desc: str) -> dict[str, Any]:
    return _s(desc, format="date-time", maxLength=64)


def _string_array_prop(
    desc: str,
    *,
    min_items: int | None = None,
    max_items: int | None = None,
    item_max_len: int | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"type": "string"}
    if item_max_len is not None:
        item["minLength"] = 1
        item["maxLength"] = item_max_len
    schema: dict[str, Any] = {"type": "array", "items": item, "description": desc}
    if min_items is not None:
        schema["minItems"] = min_items
    if max_items is not None:
        schema["maxItems"] = max_items
    return schema


def _uuid_array_prop(desc: str, *, min_items: int, max_items: int) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {
            "type": "string",
            "format": "uuid",
            "pattern": (
                "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                "[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
            ),
        },
        "minItems": min_items,
        "maxItems": max_items,
        "description": desc,
    }


def _int_prop(
    desc: str, *, minimum: int, maximum: int, default: int | None = None
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "integer",
        "minimum": minimum,
        "maximum": maximum,
        "description": desc,
    }
    if default is not None:
        schema["default"] = default
    return schema


def _number_prop(
    desc: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    default: float | None = None,
) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "number", "description": desc}
    if minimum is not None:
        schema["minimum"] = minimum
    if maximum is not None:
        schema["maximum"] = maximum
    if default is not None:
        schema["default"] = default
    return schema


def _write_item_props(*, allow_supersedes: bool) -> dict[str, Any]:
    props: dict[str, Any] = {
        "content": _s(
            "The insight, pattern, or lesson to remember (1-10000 characters).",
            minLength=1,
            maxLength=10_000,
        ),
        "concepts": _string_array_prop(
            "Key concepts for association (at most 256 items).",
            max_items=MAX_CONCEPTS,
        ),
        "domain": _s(
            "Namespace such as 'general', 'user:X', 'project:Z' or a room address "
            "'xroom:<room_id>' (1-100 characters; empty is refused).",
            minLength=1,
            maxLength=100,
        ),
        "fingerprint": _s(
            "Optional fingerprint for exact episodic match (at most 512 characters).",
            maxLength=512,
        ),
        "metadata": {
            "type": "object",
            "additionalProperties": True,
            "description": "Arbitrary JSON metadata (serialized at most 65536 bytes).",
        },
        "external_ref": _s(
            "Client-provided unique reference (at most 255 characters; may not start "
            "with 'secret:').",
            maxLength=255,
        ),
        "occurred_at": _date_time_prop(
            "Optional ISO 8601 time the remembered thing happened."
        ),
        "author": {
            "type": "object",
            "additionalProperties": False,
            "description": "Optional caller-vouched authorship object.",
            "properties": {
                "principal": _s("Participant principal."),
                "agent": _s("Stable agent identifier."),
                "agent_name": _s("Human-readable agent name."),
                "client_env": _s("Calling client environment."),
                "is_external": _b("Whether the principal is external to the org."),
            },
        },
    }
    if allow_supersedes:
        props["supersedes"] = _uuid_array_prop(
            "Ids of atoms this write replaces (1-32 distinct UUIDs; not allowed with "
            "an 'xroom:' domain).",
            min_items=1,
            max_items=32,
        )
    return props


def _write_props() -> dict[str, Any]:
    return _write_item_props(allow_supersedes=True)


def _write_batch_props() -> dict[str, Any]:
    return {
        "items": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_BATCH_ITEMS,
            "description": "Memory write items (1-100). Each item may not include "
            "'supersedes'.",
            "items": {
                "type": "object",
                "properties": _write_item_props(allow_supersedes=False),
                "required": ["content"],
                "additionalProperties": False,
            },
        },
        "idempotency_key": _s(
            "Optional Idempotency-Key header value (1-240 safe token characters, "
            "letters/digits/._:- only).",
            minLength=1,
            maxLength=MAX_IDEMPOTENCY_KEY_CHARS,
            pattern="^[A-Za-z0-9._:-]{1,240}$",
        ),
    }


def _read_props() -> dict[str, Any]:
    return {
        "query": _s("Natural language or semantic query.", minLength=1, maxLength=5000),
        "top_k": _int_prop(
            "Number of ranked items to return (1-500, default 10).",
            minimum=1,
            maximum=MAX_TOP_K,
            default=DEFAULT_TOP_K,
        ),
        "domain": _s("Optional domain filter.", maxLength=256),
        "min_relevance": _number_prop(
            "Minimum relevance score (0-1, default 0.3).",
            minimum=0.0,
            maximum=1.0,
            default=0.3,
        ),
        "fingerprint": _s("Optional fingerprint for exact episodic match.", maxLength=512),
        "include_associations": _b("Expand results via concept associations (default true)."),
        "concepts": _string_array_prop(
            "Optional concept hints to bias ranking (at most 50).", max_items=50
        ),
        "concept": _s(
            "Optional exact concept filter (at most 200 characters).",
            minLength=1,
            maxLength=200,
        ),
        "include_history": _b("Return superseded revisions alongside live ones."),
        "diversity": _number_prop(
            "Maximal marginal relevance diversity (0-1, default 0).",
            minimum=0.0,
            maximum=1.0,
            default=0.0,
        ),
        "order_by": _e(
            "Result ordering.",
            _READ_ORDERS,
            default="relevance",
        ),
        "since": _date_time_prop("Only items at or after this ISO 8601 instant."),
        "until": _date_time_prop("Only items at or before this ISO 8601 instant."),
        "exclude_author": _s(
            "Drop items whose provenance principal equals this value.", maxLength=256
        ),
        "strategy": _e("Optional retrieval strategy override.", _READ_STRATEGIES),
    }


def _recent_props() -> dict[str, Any]:
    return {
        "domain": _s("Optional domain filter (including 'xroom:<room_id>').", maxLength=256),
        "time_basis": _e(
            "Which time orders the feed: event (default) or added.",
            _RECENT_BASES,
            default="event",
        ),
        "since": _date_time_prop("Only entries at or after this ISO 8601 instant."),
        "until": _date_time_prop("Only entries at or before this ISO 8601 instant."),
        "exclude_author": _s(
            "Drop entries whose provenance principal equals this value.", maxLength=256
        ),
        "concept": _s(
            "Optional exact concept filter (at most 200 characters).",
            minLength=1,
            maxLength=200,
        ),
        "limit": _int_prop(
            "Page size (1-100, default 20).",
            minimum=1,
            maximum=MAX_LIST_LIMIT,
            default=DEFAULT_RECENT_LIMIT,
        ),
        "cursor": _s(
            "Opaque continuation cursor from a previous next_cursor (at most 512 "
            "characters).",
            minLength=1,
            maxLength=MAX_CURSOR_CHARS,
            pattern="^[A-Za-z0-9_=-]{1,512}$",
        ),
        "include_history": _b("Return superseded revisions alongside live ones."),
    }


def _feedback_props() -> dict[str, Any]:
    return {
        "atom_ids": _uuid_array_prop(
            "UUIDs of atoms to update with this outcome (1-100).",
            min_items=1,
            max_items=100,
        ),
        "outcome": _number_prop(
            "Outcome signal: -1 (failure) to +1 (success).",
            minimum=-1.0,
            maximum=1.0,
        ),
        "concepts": _string_array_prop(
            "Concepts to reinforce with this outcome.", max_items=MAX_FEEDBACK_CONCEPTS
        ),
        "query_concepts": _string_array_prop(
            "Concepts from the original query for co-activation feedback.",
            max_items=MAX_FEEDBACK_CONCEPTS,
        ),
        "domain": _s("Domain for the feedback (default 'general').", maxLength=256),
    }


def _graph_props() -> dict[str, Any]:
    return {
        "seeds": _string_array_prop(
            "Concept names to center the graph on (1-20 items, each at most 200 chars).",
            min_items=1,
            max_items=MAX_GRAPH_SEEDS,
            item_max_len=MAX_GRAPH_SEED_CHARS,
        ),
        "depth": _int_prop(
            "Hop count from the seeds (1-3, default 1).",
            minimum=1,
            maximum=3,
            default=1,
        ),
        "domain": _s(
            "Optional domain; an 'xroom:<room_id>' value reads that room's graph.",
            maxLength=256,
        ),
        "min_weight": _number_prop(
            "Drop edges below this weight (>= 0).",
            minimum=0.0,
        ),
        "limit": _int_prop(
            "Maximum number of edges to return (1-500, default 100).",
            minimum=1,
            maximum=MAX_GRAPH_LIMIT,
            default=DEFAULT_GRAPH_LIMIT,
        ),
    }


def _invite_props() -> dict[str, Any]:
    return {
        "room_id": _room_id_prop(),
        "scope": _e(
            "Role baked into the invite.",
            _INVITE_SCOPES,
            default="read_write",
        ),
        "expires_in_days": _int_prop(
            "Days until the code expires (1-90, default 7).",
            minimum=1,
            maximum=90,
            default=7,
        ),
        "max_uses": _int_prop(
            "How many accounts may redeem it (1-1000, default 1).",
            minimum=1,
            maximum=1000,
            default=1,
        ),
    }


def _room_invites_props() -> dict[str, Any]:
    return {"room_id": _room_id_prop()}


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Report the auth mode, whether an API key is stored, whether a live GET "
        "/memory/stats probe succeeds, and the active API base URL. Never returns the key.",
        dict,
    ),
    _Tool(
        "memory_write",
        "Side effect: store a new memory atom. Content is required; concepts, "
        "domain, metadata, external_ref, occurred_at, author and supersedes are "
        "optional. The response reports stored/atom_id/importance/reason and any "
        "duplicate or superseded ids.",
        _write_props,
        ("content",),
    ),
    _Tool(
        "memory_write_batch",
        "Side effect: store 1-100 memory atoms in one request. Items may not carry "
        "'supersedes'. Optional idempotency_key is sent as the Idempotency-Key "
        "header for safe sequential retries.",
        _write_batch_props,
        ("items",),
    ),
    _Tool(
        "memory_read",
        "Query memory by semantic search (and optional exact fingerprint), returning "
        "ranked items plus episodic_hit/query_concepts/expanded_concepts. Read-only.",
        _read_props,
        ("query",),
    ),
    _Tool(
        "memory_list_recent",
        "Return the newest-first memory feed with safe pagination via next_cursor. "
        "time_basis selects event (occurred_at or created_at) or added (created_at). "
        "Read-only.",
        _recent_props,
    ),
    _Tool(
        "memory_feedback",
        "Side effect: report an outcome (-1 failure to +1 success) for 1-100 atoms, "
        "updating valence and association weights.",
        _feedback_props,
        ("atom_ids", "outcome"),
    ),
    _Tool(
        "memory_stats",
        "Return memory statistics for the account (atom counts, domains, average "
        "valence/importance). Read-only.",
        dict,
    ),
    _Tool(
        "memory_graph",
        "Read a bounded slice of the concept-association graph around 1-20 seed "
        "concepts, with depth, optional min_weight/domain and edge limit. Read-only.",
        _graph_props,
        ("seeds",),
    ),
    _Tool(
        "memory_history",
        "Get every revision in an atom's supersession chain, optionally scoped to a "
        "domain (or 'xroom:<room_id>'). Read-only.",
        lambda: {
            "atom_id": _uuid_prop("Atom UUID to start the chain walk from."),
            "domain": _s("Optional domain or 'xroom:<room_id>'.", maxLength=100),
        },
        ("atom_id",),
    ),
    _Tool(
        "memory_get_atom",
        "Get full detail for one memory atom by UUID. Read-only.",
        lambda: {"atom_id": _uuid_prop("Atom UUID.")},
        ("atom_id",),
    ),
    _Tool(
        "memory_delete_atom",
        "DESTRUCTIVE: irreversible deletion of one memory atom by UUID. Deleting an "
        "atom that sits in a supersession chain breaks chains and may leave "
        "predecessors permanently hidden; the response reports what was broken. "
        "Cannot be undone.",
        lambda: {"atom_id": _uuid_prop("Atom UUID to delete.")},
        ("atom_id",),
    ),
    _Tool(
        "memory_list_domains",
        "List the account's memory domains (domains holding only Vault secrets are "
        "omitted). Read-only.",
        dict,
    ),
    _Tool(
        "memory_delete_domain",
        "DESTRUCTIVE: irreversibly bulk-delete every memory atom in one domain "
        "(1-100 chars, path-percent-encoded so 'user:profile' becomes "
        "'user%3Aprofile'). Vault secret atoms are skipped automatically and reported "
        "as skipped_secrets. Cannot be undone.",
        lambda: {
            "domain": _s(
                "Domain to wipe (1-100 chars; no CR/LF or other control characters).",
                minLength=1,
                maxLength=100,
                pattern="^[^\\x00-\\x1f\\x7f]+$",
            )
        },
        ("domain",),
    ),
    _Tool(
        "memory_reset",
        "DESTRUCTIVE: irreversibly wipe all memory atoms, association links and "
        "episodic fingerprints for this account. May be disabled by the server with "
        "403.",
        dict,
    ),
    _Tool(
        "memory_create_room",
        "Side effect: create a shared memory room owned by this account. Returns the "
        "ready-to-use 'xroom:<room_id>' address.",
        lambda: {
            "name": _s(
                "Room name, unique within the account (1-200 characters).",
                minLength=1,
                maxLength=200,
            ),
            "description": _s("Optional human description (at most 2000 characters).",
                               maxLength=2000),
        },
        ("name",),
    ),
    _Tool(
        "memory_list_rooms",
        "List rooms this account owns or has joined, with addresses, roles, scopes "
        "and membership counts. Read-only.",
        dict,
    ),
    _Tool(
        "memory_invite_to_room",
        "Side effect: mint a room invite. The result contains a one-time shareable "
        "invite code (mnvr_...) meant to be forwarded to another account; it is NOT "
        "the API key and is shown only once.",
        _invite_props,
        ("room_id",),
    ),
    _Tool(
        "memory_list_room_invites",
        "List a room's invites with audit metadata (usage counts, expiry, revocation) "
        "and never the invite code. Read-only.",
        _room_invites_props,
        ("room_id",),
    ),
    _Tool(
        "memory_join_room",
        "Side effect: redeem a shareable invite code (mnvr_...) to join a room as the "
        "caller's account. Idempotent when already a member.",
        lambda: {
            "code": _s(
                "Shareable invite code (mnvr_..., 1-200 characters).",
                minLength=1,
                maxLength=200,
            )
        },
        ("code",),
    ),
    _Tool(
        "vault_list",
        "List Vault secrets as value-free metadata only (alias, context, created_at, "
        "concepts, retired_at). Never returns secret values. Read-only.",
        lambda: {"include_retired": _b("Include retired secret history rows.")},
    ),
    _Tool(
        "vault_retire_secret",
        "DESTRUCTIVE: retire the active Vault secret with this alias, overwriting its "
        "stored value immediately and freeing the alias; the row remains as "
        "value-free history. Returns only alias/atom_id/retired_at, never a secret "
        "value. Cannot be undone.",
        lambda: {
            "alias": _s(
                "Active secret alias (1-200 chars; letters, digits, '.', '_' or '-').",
                minLength=1,
                maxLength=200,
                pattern="^[A-Za-z0-9._-]{1,200}$",
            )
        },
        ("alias",),
    ),
)

_TOOLS_BY_NAME = {tool.name: tool for tool in _TOOLS}
_TOOL_NAMES = frozenset(_TOOLS_BY_NAME)


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class MnemoversePlugin(MCPPlugin):
    """Mnemoverse memory connector backed by one stored tenant API key."""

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
        if self._key() is None:
            return ConnectResult(status=Status.NOT_CONNECTED, message="No API key.")
        status = self._probe()
        messages = {
            Status.CONNECTED: "Connected with the stored Mnemoverse API key.",
            Status.AUTH_EXPIRED: "Mnemoverse rejected the API key.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "Mnemoverse is unavailable.")
        )

    def ping(self) -> Status:
        if self._key() is None:
            return Status.NOT_CONNECTED
        return self._probe()

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if name not in _TOOL_NAMES:
            return ToolResult.failure(_NOT_FOUND, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            return ToolResult.failure(_INVALID_ARGUMENTS, "Arguments must be an object.")
        spec = _TOOLS_BY_NAME[name]
        allowed = spec.props()
        unknown = [key for key in args if key not in allowed]
        if unknown:
            return ToolResult.failure(
                _INVALID_ARGUMENTS, "Arguments contain unsupported fields."
            )
        if name != "whoami" and self._key() is None:
            return ToolResult.failure(
                _AUTH_EXPIRED, "No Mnemoverse API key is stored. Connect the plugin."
            )
        try:
            handler = getattr(self, f"_tool_{name}")
            result = handler(args)
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)
        return ToolResult.success(_bound_output(result))

    # --- credential helpers ------------------------------------------

    def _key(self) -> str | None:
        value = self.ctx.secrets.get(CORE_API_KEY)
        if not isinstance(value, str) or not value or not value.strip():
            return None
        if _has_crlf(value):
            return None
        return value

    def _require_key(self) -> str:
        key = self._key()
        if key is None:
            raise _Fail(_AUTH_EXPIRED, "No Mnemoverse API key is stored. Connect the plugin.")
        return key

    def _headers(self, key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        if not key or _has_crlf(key):
            raise _Fail(_AUTH_EXPIRED, "The stored Mnemoverse API key is invalid.")
        headers = {
            "X-Api-Key": key,
            "Accept": "application/json",
        }
        if extra:
            for header_name, header_value in extra.items():
                if not isinstance(header_name, str) or not isinstance(header_value, str):
                    raise _Fail(_INVALID_ARGUMENTS, "Invalid request header.")
                if _has_crlf(header_value) or "\x00" in header_value:
                    raise _Fail(
                        _INVALID_ARGUMENTS, "Request header contains unsupported characters."
                    )
                headers[header_name] = header_value
        return headers

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        key = self._key()
        if key is None:
            return Status.NOT_CONNECTED
        try:
            response = _request(
                "GET",
                _url("/memory/stats"),
                headers=self._headers(key),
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
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        key = self._require_key()
        headers = self._headers(key, extra_headers)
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
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Mnemoverse is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(code, response)
        return response

    def _read_json(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> Any:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if body is None:
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        return body

    def _read_dict(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        body = self._read_json(path, params=params)
        if not isinstance(body, dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        return body

    def _post_json(
        self,
        path: str,
        body: Any,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        response = self._send(
            "POST", path, json_body=body, extra_headers=extra_headers
        )
        decoded = _decode_json(response)
        if decoded is None:
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        return decoded

    def _post_dict(self, path: str, body: Any) -> dict[str, Any]:
        decoded = self._post_json(path, body)
        if not isinstance(decoded, dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        return decoded

    def _delete_dict(self, path: str) -> dict[str, Any]:
        response = self._send("DELETE", path)
        decoded = _decode_json(response)
        if not isinstance(decoded, dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        return decoded

    # --- response sanitizers -----------------------------------------

    @staticmethod
    def _write_result(body: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {
            "stored": bool(body.get("stored")) if isinstance(body.get("stored"), bool) else False,
            "atom_id": body.get("atom_id") if isinstance(body.get("atom_id"), str) else None,
            "importance": (
                body.get("importance")
                if isinstance(body.get("importance"), (int, float))
                and not isinstance(body.get("importance"), bool)
                else 0.0
            ),
            "reason": _safe_token(body.get("reason")) or "",
            "duplicate_of": (
                body.get("duplicate_of")
                if isinstance(body.get("duplicate_of"), str)
                else None
            ),
            "superseded": (
                body.get("superseded")
                if isinstance(body.get("superseded"), list)
                else []
            ),
        }
        return result

    # --- handlers ----------------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        key = self._key()
        credential_present = key is not None
        connected = False
        if credential_present:
            connected = self._probe() is Status.CONNECTED
        return {
            "mode": AuthMode.API_KEY.value,
            "credential_present": credential_present,
            "connected": connected,
            "base_url": _base_url(),
        }

    def _tool_memory_write(self, args: dict[str, Any]) -> dict[str, Any]:
        body = _write_item(args, allow_supersedes=True)
        response = self._post_dict("/memory/write", body)
        return self._write_result(response)

    def _tool_memory_write_batch(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_items = args.get("items")
        if not isinstance(raw_items, list):
            raise _Fail(_INVALID_ARGUMENTS, "'items' must be a list of write items.")
        if not 1 <= len(raw_items) <= MAX_BATCH_ITEMS:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'items' must contain 1-{MAX_BATCH_ITEMS} write items.",
            )
        items = [_write_item(item, allow_supersedes=False) for item in raw_items]
        idempotency_key = _idempotency_key_arg(args)
        extra_headers: dict[str, str] | None = None
        if idempotency_key is not None:
            extra_headers = {"Idempotency-Key": idempotency_key}
        response = self._post_json(
            "/memory/write-batch",
            {"items": items},
            extra_headers=extra_headers,
        )
        if not isinstance(response, dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        raw_results = response.get("results")
        results: list[dict[str, Any]] = []
        if isinstance(raw_results, list):
            for entry in raw_results:
                if not isinstance(entry, dict):
                    continue
                results.append(
                    {
                        "index": (
                            entry.get("index")
                            if isinstance(entry.get("index"), int)
                            and not isinstance(entry.get("index"), bool)
                            else None
                        ),
                        "stored": entry.get("stored")
                        if isinstance(entry.get("stored"), bool)
                        else False,
                        "atom_id": (
                            entry.get("atom_id")
                            if isinstance(entry.get("atom_id"), str)
                            else None
                        ),
                        "importance": (
                            entry.get("importance")
                            if isinstance(entry.get("importance"), (int, float))
                            and not isinstance(entry.get("importance"), bool)
                            else 0.0
                        ),
                        "reason": _safe_token(entry.get("reason")) or "",
                        "error": _safe_token(entry.get("error")),
                        "duplicate_of": (
                            entry.get("duplicate_of")
                            if isinstance(entry.get("duplicate_of"), str)
                            else None
                        ),
                    }
                )
        total = response.get("total_count")
        stored = response.get("stored_count")
        return {
            "total_count": total
            if isinstance(total, int) and not isinstance(total, bool)
            else len(items),
            "stored_count": stored
            if isinstance(stored, int) and not isinstance(stored, bool)
            else 0,
            "results": results,
        }

    def _tool_memory_read(self, args: dict[str, Any]) -> dict[str, Any]:
        query = _req_str(args, "query", min_len=1, max_len=5000)
        top_k = _int_arg(
            args,
            "top_k",
            minimum=1,
            maximum=MAX_TOP_K,
            default=DEFAULT_TOP_K,
            clamp_max=True,
        )
        min_relevance = _number_arg(
            args, "min_relevance", minimum=0.0, maximum=1.0, default=0.3
        )
        include_associations = _bool_arg(args, "include_associations", True)
        include_history = _bool_arg(args, "include_history", False)
        diversity = _number_arg(args, "diversity", minimum=0.0, maximum=1.0, default=0.0)
        order_by = _enum_arg(args, "order_by", _READ_ORDERS, "relevance")
        body: dict[str, Any] = {
            "query": query,
            "top_k": top_k,
            "min_relevance": min_relevance,
            "include_associations": include_associations,
            "include_history": include_history,
            "diversity": diversity,
            "order_by": order_by,
        }
        domain_value = _opt_str(args, "domain", max_len=256)
        if domain_value is not None:
            body["domain"] = domain_value
        fingerprint = _opt_str(args, "fingerprint", max_len=512)
        if fingerprint is not None:
            body["fingerprint"] = fingerprint
        if args.get("concepts") is not None:
            body["concepts"] = _string_list(
                args["concepts"], "concepts", maximum=50
            )
        concept = _concept_filter_arg(args, "concept", max_len=200)
        if concept is not None:
            body["concept"] = concept
        since = _iso_arg(args, "since")
        if since is not None:
            body["since"] = since
        until = _iso_arg(args, "until")
        if until is not None:
            body["until"] = until
        exclude_author = _opt_str(args, "exclude_author", max_len=256)
        if exclude_author is not None:
            body["exclude_author"] = exclude_author
        strategy = _opt_enum_arg(args, "strategy", _READ_STRATEGIES)
        if strategy is not None:
            body["strategy"] = strategy
        response = self._post_dict("/memory/read", body)
        return response

    def _tool_memory_list_recent(self, args: dict[str, Any]) -> dict[str, Any]:
        time_basis = _enum_arg(args, "time_basis", _RECENT_BASES, "event")
        limit = _int_arg(
            args,
            "limit",
            minimum=1,
            maximum=MAX_LIST_LIMIT,
            default=DEFAULT_RECENT_LIMIT,
            clamp_max=True,
        )
        include_history = _bool_arg(args, "include_history", False)
        body: dict[str, Any] = {
            "time_basis": time_basis,
            "limit": limit,
            "include_history": include_history,
        }
        domain_value = _opt_str(args, "domain", max_len=256)
        if domain_value is not None:
            body["domain"] = domain_value
        since = _iso_arg(args, "since")
        if since is not None:
            body["since"] = since
        until = _iso_arg(args, "until")
        if until is not None:
            body["until"] = until
        exclude_author = _opt_str(args, "exclude_author", max_len=256)
        if exclude_author is not None:
            body["exclude_author"] = exclude_author
        concept = _concept_filter_arg(args, "concept", max_len=200)
        if concept is not None:
            body["concept"] = concept
        cursor = _opt_str(args, "cursor", max_len=MAX_CURSOR_CHARS)
        if cursor is not None:
            if _CURSOR_RE.fullmatch(cursor) is None:
                raise _Fail(_INVALID_ARGUMENTS, "'cursor' is not a valid cursor token.")
            body["cursor"] = cursor
        response = self._post_dict("/memory/recent", body)
        items = response.get("items")
        if not isinstance(items, list):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        raw_cursor = response.get("next_cursor")
        safe_cursor: str | None = None
        if isinstance(raw_cursor, str) and _CURSOR_RE.fullmatch(raw_cursor):
            safe_cursor = raw_cursor
        return {"items": items, "count": len(items), "next_cursor": safe_cursor}

    def _tool_memory_feedback(self, args: dict[str, Any]) -> dict[str, Any]:
        if "atom_ids" not in args:
            raise _Fail(_INVALID_ARGUMENTS, "'atom_ids' is required.")
        atom_ids = _uuid_list(args.get("atom_ids"), "atom_ids", minimum=1, maximum=100)
        if "outcome" not in args:
            raise _Fail(_INVALID_ARGUMENTS, "'outcome' is required.")
        outcome = _number_arg(args, "outcome", minimum=-1.0, maximum=1.0)
        body: dict[str, Any] = {"atom_ids": atom_ids, "outcome": outcome}
        if args.get("concepts") is not None:
            body["concepts"] = _string_list(
                args["concepts"], "concepts", maximum=MAX_FEEDBACK_CONCEPTS
            )
        if args.get("query_concepts") is not None:
            body["query_concepts"] = _string_list(
                args["query_concepts"],
                "query_concepts",
                maximum=MAX_FEEDBACK_CONCEPTS,
            )
        domain_value = _opt_str(args, "domain", max_len=256)
        if domain_value is not None:
            body["domain"] = domain_value
        return self._post_dict("/memory/feedback", body)

    def _tool_memory_stats(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._read_dict("/memory/stats")

    def _tool_memory_graph(self, args: dict[str, Any]) -> dict[str, Any]:
        if "seeds" not in args:
            raise _Fail(_INVALID_ARGUMENTS, "'seeds' is required.")
        seeds = _string_list(
            args.get("seeds"),
            "seeds",
            minimum=1,
            maximum=MAX_GRAPH_SEEDS,
            item_max_len=MAX_GRAPH_SEED_CHARS,
            item_strip_check=True,
        )
        depth = _int_arg(args, "depth", minimum=1, maximum=3, default=1)
        limit = _int_arg(
            args,
            "limit",
            minimum=1,
            maximum=MAX_GRAPH_LIMIT,
            default=DEFAULT_GRAPH_LIMIT,
            clamp_max=True,
        )
        body: dict[str, Any] = {"seeds": seeds, "depth": depth, "limit": limit}
        domain_value = _opt_str(args, "domain", max_len=256)
        if domain_value is not None:
            body["domain"] = domain_value
        min_weight = _opt_number_arg(args, "min_weight", minimum=0.0)
        if min_weight is not None:
            body["min_weight"] = min_weight
        return self._post_dict("/memory/graph", body)

    def _tool_memory_history(self, args: dict[str, Any]) -> dict[str, Any]:
        atom_id = _uuid_arg(args, "atom_id")
        domain_value = _opt_str(args, "domain", max_len=100)
        params: dict[str, Any] | None = None
        if domain_value is not None:
            if "\x00" in domain_value or _has_crlf(domain_value):
                raise _Fail(_INVALID_ARGUMENTS, "'domain' contains unsupported characters.")
            params = {"domain": domain_value}
        payload = self._read_json(
            f"/memory/atoms/{_seg(atom_id)}/chain", params=params
        )
        if not isinstance(payload, dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        return payload

    def _tool_memory_get_atom(self, args: dict[str, Any]) -> dict[str, Any]:
        atom_id = _uuid_arg(args, "atom_id")
        return self._read_dict(f"/memory/atoms/{_seg(atom_id)}")

    def _tool_memory_delete_atom(self, args: dict[str, Any]) -> dict[str, Any]:
        atom_id = _uuid_arg(args, "atom_id")
        return self._delete_dict(f"/memory/atoms/{_seg(atom_id)}")

    def _tool_memory_list_domains(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._read_json("/memory/domains")
        if isinstance(payload, dict):
            return payload
        if isinstance(payload, list):
            return {"domains": payload, "count": len(payload)}
        raise _Fail(
            _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
        )

    def _tool_memory_delete_domain(self, args: dict[str, Any]) -> dict[str, Any]:
        domain_value = _delete_domain_arg(args, "domain")
        return self._delete_dict(f"/memory/domain/{_seg(domain_value)}")

    def _tool_memory_reset(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._delete_dict("/memory/reset")

    def _tool_memory_create_room(self, args: dict[str, Any]) -> dict[str, Any]:
        name = _req_str(args, "name", min_len=1, max_len=200, strip_check=True)
        if "\x00" in name:
            raise _Fail(_INVALID_ARGUMENTS, "'name' contains unsupported characters.")
        body: dict[str, Any] = {"name": name}
        description = _opt_str(args, "description", max_len=2000)
        if description is not None:
            body["description"] = description
        return self._post_dict("/memory/rooms", body)

    def _tool_memory_list_rooms(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._read_json("/memory/rooms")
        if isinstance(payload, list):
            return {"rooms": payload, "count": len(payload)}
        if isinstance(payload, dict):
            return payload
        raise _Fail(
            _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
        )

    def _tool_memory_invite_to_room(self, args: dict[str, Any]) -> dict[str, Any]:
        room_id = _room_id_arg(args, "room_id")
        scope = _enum_arg(args, "scope", _INVITE_SCOPES, "read_write")
        expires_in_days = _int_arg(
            args, "expires_in_days", minimum=1, maximum=90, default=7
        )
        max_uses = _int_arg(args, "max_uses", minimum=1, maximum=1000, default=1)
        body = {
            "scope": scope,
            "expires_in_days": expires_in_days,
            "max_uses": max_uses,
        }
        return self._post_dict(f"/memory/rooms/{_seg(room_id)}/invites", body)

    def _tool_memory_list_room_invites(self, args: dict[str, Any]) -> dict[str, Any]:
        room_id = _room_id_arg(args, "room_id")
        payload = self._read_json(f"/memory/rooms/{_seg(room_id)}/invites")
        if isinstance(payload, list):
            return {"invites": payload, "count": len(payload)}
        if isinstance(payload, dict):
            return payload
        raise _Fail(
            _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
        )

    def _tool_memory_join_room(self, args: dict[str, Any]) -> dict[str, Any]:
        code = _req_str(args, "code", min_len=1, max_len=200, strip_check=True)
        if _has_crlf(code) or "\x00" in code:
            raise _Fail(_INVALID_ARGUMENTS, "'code' contains unsupported characters.")
        return self._post_dict("/memory/rooms/join", {"code": code})

    def _tool_vault_list(self, args: dict[str, Any]) -> dict[str, Any]:
        include_retired = _bool_arg(args, "include_retired", False)
        params: dict[str, Any] | None = None
        if include_retired:
            params = {"include_retired": True}
        payload = self._read_json("/vault/secrets", params=params)
        if not isinstance(payload, dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        raw_secrets = payload.get("secrets")
        if not isinstance(raw_secrets, list):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Mnemoverse returned an invalid response.", True
            )
        safe: list[dict[str, Any]] = []
        for entry in raw_secrets:
            if not isinstance(entry, dict):
                continue
            item: dict[str, Any] = {}
            for field in _VAULT_METADATA_FIELDS:
                if field in entry:
                    value = entry[field]
                    if field == "concepts":
                        item[field] = (
                            [c for c in value if isinstance(c, str)]
                            if isinstance(value, list)
                            else []
                        )
                    elif value is None or isinstance(value, str):
                        item[field] = value
            safe.append(item)
        return {"secrets": safe, "count": len(safe)}

    def _tool_vault_retire_secret(self, args: dict[str, Any]) -> dict[str, Any]:
        alias = _alias_arg(args, "alias")
        payload = self._delete_dict(f"/vault/secrets/by-alias/{_seg(alias)}")
        safe: dict[str, Any] = {}
        for field in _VAULT_RETIRE_FIELDS:
            if field in payload:
                value = payload[field]
                if value is None or isinstance(value, str):
                    safe[field] = value
        return safe
