"""HTTP / cURL plugin: simple bounded HTTP requests to arbitrary http(s) URLs.

The host loads this module as the isolated package ``mcp_plugin_curl`` and
resolves ``CurlPlugin`` from the manifest entry ``plugin:CurlPlugin``. It
advertises only ``none`` auth: there are no credentials, no storage writes and
no account state. Tools are stateless and run synchronously on host workers.

Design notes
------------
* Every outbound request funnels through the single module-level
  :func:`_http_request` helper so tests can monkeypatch one symbol. Every call
  carries a finite timeout and streams the response with a bounded read.
* URLs must be absolute ``http`` or ``https`` URLs, at most 2048 characters,
  with no whitespace or control characters. Header names are validated as HTTP
  tokens, values reject CR/LF/control characters, and headers/params/bodies are
  all bounded before any network request is made.
* Request headers and request bodies are caller secrets: they are never logged
  and never included in tool results or error messages. Response headers are
  bounded and filtered (no Set-Cookie/Authorization/hop-by-hop headers).
* HTTP 4xx/5xx responses are still successful tool results with ``ok=false``
  and the status code/body; only transport/timeout/TLS/redirect failures become
  ``ToolResult.failure`` values.
* Response bodies are returned as decoded text with replacement characters.
  A parsed ``json`` field is added only for non-truncated, small JSON responses
  with a JSON content type.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
import time
from typing import Any, NoReturn
from urllib.parse import urlsplit, urlunsplit

import requests

from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    Status,
    Tool,
    ToolResult,
)

#: Allowed request methods (normalized to uppercase).
ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")

#: Input bounds.
MAX_URL_LENGTH = 2048
MAX_HEADERS = 50
MAX_HEADERS_BYTES = 64 * 1024
MAX_PARAMS = 50
MAX_PARAMS_BYTES = 64 * 1024
MAX_BODY_BYTES = 256 * 1024

#: Timeout bounds (seconds).
DEFAULT_TIMEOUT_SECONDS = 15.0
MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 30.0

#: Response body bounds (bytes).
DEFAULT_MAX_RESPONSE_BYTES = 262144
MIN_RESPONSE_BYTES = 1
MAX_RESPONSE_BYTES = 1048576
JSON_PARSE_MAX_BYTES = 262144
READ_CHUNK_SIZE = 8192

#: Response header output bounds.
MAX_RESPONSE_HEADERS = 100
MAX_RESPONSE_HEADER_VALUE_CHARS = 4096
MAX_RESPONSE_HEADERS_BYTES = 32 * 1024

#: Error codes.
_INVALID_ARGUMENTS = "invalid_arguments"
_NOT_FOUND = "not_found"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_UPSTREAM_ERROR = "upstream_error"

#: HTTP token grammar (RFC 7230 tchar).
_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

#: Response headers that are never returned to the caller.
_EXCLUDED_RESPONSE_HEADERS = frozenset(
    {
        "authorization",
        "connection",
        "cookie",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "set-cookie",
        "set-cookie2",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "www-authenticate",
    }
)


class _Fail(Exception):
    """An expected, structured tool failure with a safe message."""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def _fail(code: str, message: str, retryable: bool = False) -> NoReturn:
    raise _Fail(code, message, retryable)


# --------------------------------------------------------------------------
# HTTP plumbing
# --------------------------------------------------------------------------


def _http_request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    follow_redirects: bool = True,
    stream: bool = True,
) -> Any:
    """Perform one upstream HTTP call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself. The timeout is
    clamped defensively and is always finite; ``stream=True`` keeps the response
    body from being loaded into memory before the bounded reader sees it.
    """
    bounded_timeout = max(MIN_TIMEOUT_SECONDS, min(MAX_TIMEOUT_SECONDS, float(timeout)))
    return requests.request(
        method,
        url,
        params=params,
        headers=headers,
        json=json_body,
        data=raw_body,
        timeout=bounded_timeout,
        allow_redirects=follow_redirects,
        stream=stream,
    )


def _read_bounded(response: Any, limit: int) -> tuple[bytes, bool]:
    """Read at most ``limit`` response bytes; return ``(bytes, truncated)``."""
    chunks: list[bytes] = []
    total = 0
    truncated = False
    iter_content = getattr(response, "iter_content", None)
    if callable(iter_content):
        for chunk in iter_content(chunk_size=READ_CHUNK_SIZE):
            if not chunk:
                continue
            if isinstance(chunk, str):
                piece = chunk.encode("utf-8", errors="replace")
            else:
                piece = bytes(chunk)
            remaining = limit + 1 - total
            if remaining <= 0:
                truncated = True
                break
            if len(piece) > remaining:
                chunks.append(piece[:remaining])
                total += remaining
            else:
                chunks.append(piece)
                total += len(piece)
            if total > limit:
                truncated = True
                break
        raw = b"".join(chunks)
        if len(raw) > limit:
            raw = raw[:limit]
            truncated = True
        return raw, truncated
    content = getattr(response, "content", b"")
    if isinstance(content, str):
        raw = content.encode("utf-8", errors="replace")
    elif isinstance(content, (bytes, bytearray)):
        raw = bytes(content)
    else:
        raw = b""
    if len(raw) > limit:
        return raw[:limit], True
    return raw, False


def _sanitize_header_value(value: str) -> str:
    """Replace control characters and bound a response header value."""
    cleaned = "".join(
        " " if ord(char) < 0x20 or ord(char) == 0x7F else char for char in value
    )
    return cleaned[:MAX_RESPONSE_HEADER_VALUE_CHARS]


def _response_headers(headers: Any) -> tuple[dict[str, str], str | None]:
    """Return bounded, filtered response headers plus the content type."""
    if headers is None:
        return {}, None
    try:
        items = list(headers.items())
    except (AttributeError, TypeError):
        return {}, None
    output: dict[str, str] = {}
    content_type: str | None = None
    total = 0
    for raw_key, raw_value in items:
        key = str(raw_key)
        if not key:
            continue
        lower = key.lower()
        value = _sanitize_header_value(str(raw_value))
        if lower == "content-type" and content_type is None:
            content_type = value[:256]
        if lower in _EXCLUDED_RESPONSE_HEADERS:
            continue
        if _TOKEN_RE.fullmatch(key) is None:
            continue
        if len(output) >= MAX_RESPONSE_HEADERS:
            break
        entry_size = len(key.encode("utf-8")) + len(value.encode("utf-8")) + 4
        if total + entry_size > MAX_RESPONSE_HEADERS_BYTES:
            break
        output[key] = value
        total += entry_size
    return output, content_type


def _decode_body(raw: bytes, encoding: Any) -> str:
    """Decode response bytes to text with replacement characters."""
    chosen = encoding if isinstance(encoding, str) and encoding else "utf-8"
    try:
        return raw.decode(chosen, errors="replace")
    except (LookupError, UnicodeError):
        return raw.decode("utf-8", errors="replace")


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"unsupported JSON constant: {value}")


def _parse_json_body(
    raw: bytes, truncated: bool, content_type: str | None
) -> tuple[bool, Any]:
    """Optionally parse a small, complete JSON response body."""
    if truncated or content_type is None or "json" not in content_type.lower():
        return False, None
    if len(raw) > JSON_PARSE_MAX_BYTES:
        return False, None
    try:
        parsed = json.loads(
            raw.decode("utf-8"), parse_constant=_reject_json_constant
        )
        serialized = json.dumps(parsed, allow_nan=False, ensure_ascii=False).encode(
            "utf-8"
        )
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError, TypeError, RecursionError):
        return False, None
    if len(serialized) > JSON_PARSE_MAX_BYTES:
        return False, None
    return True, parsed


def _sanitize_url_for_output(value: Any, fallback: str) -> str:
    """Remove control characters, credentials and excess length from a URL."""
    chosen = value if isinstance(value, str) and value else fallback
    cleaned = "".join(
        char for char in chosen if ord(char) >= 0x20 and ord(char) != 0x7F
    )
    try:
        parts = urlsplit(cleaned)
        netloc = parts.netloc
        if "@" in netloc:
            netloc = netloc.rsplit("@", 1)[1]
        cleaned = urlunsplit(
            (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
        )
    except ValueError:
        pass
    return cleaned[:MAX_URL_LENGTH]


def _run_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None,
    params: dict[str, Any] | None,
    json_body: Any,
    raw_body: str | None,
    timeout: float,
    max_response_bytes: int,
    follow_redirects: bool,
) -> dict[str, Any]:
    """Execute a validated request and build the bounded result payload."""
    started = time.monotonic()
    response: Any = None
    try:
        response = _http_request(
            method,
            url,
            params=params,
            headers=headers,
            json_body=json_body,
            raw_body=raw_body,
            timeout=timeout,
            follow_redirects=follow_redirects,
            stream=True,
        )
        status_code = int(response.status_code)
        raw, truncated = _read_bounded(response, max_response_bytes)
        encoding = getattr(response, "encoding", None)
        final_url_raw = getattr(response, "url", None)
        raw_headers = getattr(response, "headers", None)
    except requests.Timeout as exc:
        raise _Fail(
            _UPSTREAM_UNAVAILABLE, "The HTTP request timed out.", True
        ) from exc
    except requests.exceptions.InvalidURL as exc:
        raise _Fail(_INVALID_ARGUMENTS, "The URL is invalid.") from exc
    except requests.exceptions.InvalidSchema as exc:
        raise _Fail(
            _INVALID_ARGUMENTS, "Only http and https URLs are supported."
        ) from exc
    except requests.exceptions.SSLError as exc:
        raise _Fail(_UPSTREAM_ERROR, "The TLS connection could not be verified.") from exc
    except requests.TooManyRedirects as exc:
        raise _Fail(_UPSTREAM_ERROR, "The request exceeded the redirect limit.") from exc
    except requests.ConnectionError as exc:
        raise _Fail(
            _UPSTREAM_UNAVAILABLE, "The upstream connection failed.", True
        ) from exc
    except requests.RequestException as exc:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The HTTP request failed.", True) from exc
    finally:
        if response is not None:
            close = getattr(response, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()

    elapsed_ms = round((time.monotonic() - started) * 1000, 2)
    response_headers, content_type = _response_headers(raw_headers)
    body = _decode_body(raw, encoding)
    has_json, parsed_json = _parse_json_body(raw, truncated, content_type)
    result: dict[str, Any] = {
        "status_code": status_code,
        "ok": 200 <= status_code < 400,
        "url": _sanitize_url_for_output(final_url_raw, url),
        "method": method,
        "elapsed_ms": elapsed_ms,
        "headers": response_headers,
        "content_type": content_type,
        "body": body,
        "truncated": truncated,
        "body_bytes": len(raw),
    }
    if has_json:
        result["json"] = parsed_json
    return result


# --------------------------------------------------------------------------
# Validation helpers (all run before any network request)
# --------------------------------------------------------------------------


def _reject_unknown(args: dict[str, Any], allowed: frozenset[str]) -> None:
    for key in args:
        if key not in allowed:
            _fail(_INVALID_ARGUMENTS, "Unexpected argument for this tool.")


def _method_arg(args: dict[str, Any], *, default: str = "GET") -> str:
    value = args.get("method", default)
    if value is None:
        value = default
    if not isinstance(value, str):
        _fail(_INVALID_ARGUMENTS, "'method' must be a string.")
    method = value.upper()
    if method not in ALLOWED_METHODS:
        _fail(
            _INVALID_ARGUMENTS,
            "'method' must be one of: " + ", ".join(ALLOWED_METHODS) + ".",
        )
    return method


def _validate_url(value: Any) -> str:
    if not isinstance(value, str) or not value:
        _fail(_INVALID_ARGUMENTS, "'url' must be a non-empty absolute http(s) URL.")
    if len(value) > MAX_URL_LENGTH:
        _fail(
            _INVALID_ARGUMENTS,
            f"'url' must be at most {MAX_URL_LENGTH} characters.",
        )
    for char in value:
        if char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F:
            _fail(
                _INVALID_ARGUMENTS,
                "'url' must not contain whitespace or control characters.",
            )
    if "\\" in value:
        _fail(_INVALID_ARGUMENTS, "'url' contains unsupported characters.")
    try:
        parsed = urlsplit(value)
    except ValueError:
        _fail(_INVALID_ARGUMENTS, "'url' is not a valid absolute URL.")
    if parsed.scheme.lower() not in ("http", "https"):
        _fail(_INVALID_ARGUMENTS, "Only http and https URLs are supported.")
    if not parsed.netloc or not parsed.hostname:
        _fail(_INVALID_ARGUMENTS, "'url' must include a host.")
    if len(parsed.hostname) > 253:
        _fail(_INVALID_ARGUMENTS, "'url' host is too long.")
    try:
        port = parsed.port
    except ValueError:
        _fail(_INVALID_ARGUMENTS, "'url' has an invalid port.")
    if port is not None and not 1 <= port <= 65535:
        _fail(_INVALID_ARGUMENTS, "'url' has an invalid port.")
    return value


def _validate_headers(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        _fail(_INVALID_ARGUMENTS, "'headers' must be an object.")
    if len(value) > MAX_HEADERS:
        _fail(
            _INVALID_ARGUMENTS,
            f"'headers' must have at most {MAX_HEADERS} entries.",
        )
    output: dict[str, str] = {}
    for key, raw_value in value.items():
        if (
            not isinstance(key, str)
            or not key
            or _TOKEN_RE.fullmatch(key) is None
        ):
            _fail(
                _INVALID_ARGUMENTS,
                "'headers' contains an invalid header name.",
            )
        if not isinstance(raw_value, str):
            _fail(_INVALID_ARGUMENTS, "'headers' values must be strings.")
        for char in raw_value:
            code = ord(char)
            if code == 0x7F or (code < 0x20 and char != "\t"):
                _fail(
                    _INVALID_ARGUMENTS,
                    "'headers' values must not contain control characters or CR/LF.",
                )
        output[key] = raw_value
    try:
        serialized = json.dumps(output, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        _fail(_INVALID_ARGUMENTS, "'headers' could not be serialized.")
    if len(serialized) > MAX_HEADERS_BYTES:
        _fail(
            _INVALID_ARGUMENTS,
            f"'headers' serialized size must be at most {MAX_HEADERS_BYTES} bytes.",
        )
    return output


def _validate_param_scalar(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(_INVALID_ARGUMENTS, "'params' numbers must be finite.")
        return value
    _fail(
        _INVALID_ARGUMENTS,
        "'params' values must be strings, numbers, booleans, or arrays of those.",
    )


def _validate_params(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        _fail(_INVALID_ARGUMENTS, "'params' must be an object.")
    if len(value) > MAX_PARAMS:
        _fail(
            _INVALID_ARGUMENTS,
            f"'params' must have at most {MAX_PARAMS} entries.",
        )
    output: dict[str, Any] = {}
    for key, raw_value in value.items():
        if not isinstance(key, str) or not key:
            _fail(_INVALID_ARGUMENTS, "'params' keys must be non-empty strings.")
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in key):
            _fail(
                _INVALID_ARGUMENTS,
                "'params' keys must not contain control characters.",
            )
        if isinstance(raw_value, (list, tuple)):
            if len(raw_value) > 100:
                _fail(_INVALID_ARGUMENTS, "'params' array values are too long.")
            output[key] = [_validate_param_scalar(item) for item in raw_value]
        else:
            output[key] = _validate_param_scalar(raw_value)
    try:
        serialized = json.dumps(
            output, allow_nan=False, ensure_ascii=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        _fail(_INVALID_ARGUMENTS, "'params' could not be serialized.")
    if len(serialized) > MAX_PARAMS_BYTES:
        _fail(
            _INVALID_ARGUMENTS,
            f"'params' serialized size must be at most {MAX_PARAMS_BYTES} bytes.",
        )
    return output


def _validate_body(args: dict[str, Any]) -> tuple[Any, str | None]:
    has_json = args.get("json_body") is not None
    has_raw = args.get("raw_body") is not None
    if has_json and has_raw:
        _fail(
            _INVALID_ARGUMENTS,
            "'json_body' and 'raw_body' are mutually exclusive.",
        )
    if has_json:
        value = args["json_body"]
        try:
            serialized = json.dumps(
                value, allow_nan=False, ensure_ascii=False
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError):
            _fail(
                _INVALID_ARGUMENTS,
                "'json_body' must be JSON-serializable with finite numbers.",
            )
        if len(serialized) > MAX_BODY_BYTES:
            _fail(
                _INVALID_ARGUMENTS,
                f"'json_body' serialized size must be at most {MAX_BODY_BYTES} bytes.",
            )
        return value, None
    if has_raw:
        raw = args["raw_body"]
        if not isinstance(raw, str):
            _fail(_INVALID_ARGUMENTS, "'raw_body' must be a string.")
        try:
            encoded = raw.encode("utf-8")
        except UnicodeEncodeError:
            _fail(_INVALID_ARGUMENTS, "'raw_body' is not valid UTF-8 text.")
        if len(encoded) > MAX_BODY_BYTES:
            _fail(
                _INVALID_ARGUMENTS,
                f"'raw_body' must be at most {MAX_BODY_BYTES} bytes.",
            )
        return None, raw
    return None, None


def _timeout_arg(args: dict[str, Any]) -> float:
    value = args.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if value is None:
        value = DEFAULT_TIMEOUT_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(_INVALID_ARGUMENTS, "'timeout_seconds' must be a number.")
    numeric = float(value)
    if not math.isfinite(numeric):
        _fail(_INVALID_ARGUMENTS, "'timeout_seconds' must be finite.")
    return max(MIN_TIMEOUT_SECONDS, min(MAX_TIMEOUT_SECONDS, numeric))


def _max_response_arg(args: dict[str, Any]) -> int:
    value = args.get("max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES)
    if value is None:
        value = DEFAULT_MAX_RESPONSE_BYTES
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(_INVALID_ARGUMENTS, "'max_response_bytes' must be an integer.")
    return max(MIN_RESPONSE_BYTES, min(MAX_RESPONSE_BYTES, value))


def _follow_redirects_arg(args: dict[str, Any]) -> bool:
    value = args.get("follow_redirects", True)
    if value is None:
        return True
    if not isinstance(value, bool):
        _fail(_INVALID_ARGUMENTS, "'follow_redirects' must be a boolean.")
    return value


# --------------------------------------------------------------------------
# JSON-Schema fragments (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _url_prop() -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 1,
        "maxLength": MAX_URL_LENGTH,
        "description": (
            "Absolute http:// or https:// URL to request (max 2048 characters). "
            "Must include a host and must not contain whitespace or control characters."
        ),
    }


def _method_prop() -> dict[str, Any]:
    return {
        "type": "string",
        "enum": list(ALLOWED_METHODS),
        "default": "GET",
        "description": (
            "HTTP method (case-insensitive, normalized uppercase; default GET). "
            "Allowed: GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS."
        ),
    }


def _headers_prop() -> dict[str, Any]:
    return {
        "type": "object",
        "maxProperties": MAX_HEADERS,
        "propertyNames": {
            "type": "string",
            "pattern": "^[!#$%&'*+\\-.^_`|~0-9A-Za-z]+$",
        },
        "additionalProperties": {"type": "string"},
        "description": (
            f"Optional request headers object (max {MAX_HEADERS} entries, serialized "
            "<= 64 KiB). Names must be valid HTTP tokens; values must be strings "
            "without CR/LF or control characters. Request headers are never logged "
            "or echoed in results."
        ),
    }


def _params_prop() -> dict[str, Any]:
    scalar = {"type": ["string", "number", "boolean"]}
    return {
        "type": "object",
        "maxProperties": MAX_PARAMS,
        "additionalProperties": {
            "anyOf": [
                scalar,
                {"type": "array", "items": scalar, "maxItems": 100},
            ]
        },
        "description": (
            f"Optional query parameters object (max {MAX_PARAMS} entries, serialized "
            "<= 64 KiB). Values may be strings, finite numbers, booleans, or arrays "
            "of those; values are encoded safely by the HTTP client, never "
            "interpolated raw into the URL."
        ),
    }


def _json_body_prop() -> dict[str, Any]:
    return {
        "description": (
            "Optional JSON request body: any JSON-serializable value with finite "
            "numbers (serialized UTF-8 <= 256 KiB). Mutually exclusive with "
            "'raw_body'. To send the JSON literal null use 'raw_body'."
        ),
    }


def _raw_body_prop() -> dict[str, Any]:
    return {
        "type": "string",
        "maxLength": MAX_BODY_BYTES,
        "description": (
            "Optional raw request body string (UTF-8 <= 256 KiB). Mutually "
            "exclusive with 'json_body'."
        ),
    }


def _timeout_prop() -> dict[str, Any]:
    return {
        "type": "number",
        "minimum": MIN_TIMEOUT_SECONDS,
        "maximum": MAX_TIMEOUT_SECONDS,
        "default": DEFAULT_TIMEOUT_SECONDS,
        "description": (
            "Request timeout in seconds (1-30, default 15; clamped defensively). "
            "Every request uses a finite timeout."
        ),
    }


def _max_response_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": MIN_RESPONSE_BYTES,
        "maximum": MAX_RESPONSE_BYTES,
        "default": DEFAULT_MAX_RESPONSE_BYTES,
        "description": (
            "Maximum response body bytes to read and return (1-1048576, default "
            "262144 = 256 KiB; clamped defensively). Larger bodies are truncated "
            "and flagged with truncated=true."
        ),
    }


def _follow_redirects_prop() -> dict[str, Any]:
    return {
        "type": "boolean",
        "default": True,
        "description": "Whether to follow HTTP redirects automatically (default true).",
    }


def _http_request_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "method": _method_prop(),
            "url": _url_prop(),
            "headers": _headers_prop(),
            "params": _params_prop(),
            "json_body": _json_body_prop(),
            "raw_body": _raw_body_prop(),
            "timeout_seconds": _timeout_prop(),
            "max_response_bytes": _max_response_prop(),
            "follow_redirects": _follow_redirects_prop(),
        },
        "required": ["url"],
        "additionalProperties": False,
    }


def _http_get_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "url": _url_prop(),
            "headers": _headers_prop(),
            "params": _params_prop(),
            "timeout_seconds": _timeout_prop(),
            "max_response_bytes": _max_response_prop(),
            "follow_redirects": _follow_redirects_prop(),
        },
        "required": ["url"],
        "additionalProperties": False,
    }


def _http_post_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "url": _url_prop(),
            "headers": _headers_prop(),
            "params": _params_prop(),
            "json_body": _json_body_prop(),
            "raw_body": _raw_body_prop(),
            "timeout_seconds": _timeout_prop(),
            "max_response_bytes": _max_response_prop(),
            "follow_redirects": _follow_redirects_prop(),
        },
        "required": ["url"],
        "additionalProperties": False,
    }


_REQUEST_KEYS = frozenset(
    {
        "method",
        "url",
        "headers",
        "params",
        "json_body",
        "raw_body",
        "timeout_seconds",
        "max_response_bytes",
        "follow_redirects",
    }
)
_GET_KEYS = frozenset(
    {
        "url",
        "headers",
        "params",
        "timeout_seconds",
        "max_response_bytes",
        "follow_redirects",
    }
)
_POST_KEYS = frozenset(
    {
        "url",
        "headers",
        "params",
        "json_body",
        "raw_body",
        "timeout_seconds",
        "max_response_bytes",
        "follow_redirects",
    }
)


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class CurlPlugin(MCPPlugin):
    """Stateless cURL-style HTTP client with bounded responses."""

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.NONE]

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name="http_request",
                description=(
                    "Perform an arbitrary HTTP request (method, URL, optional headers, "
                    "query params and body) and return the response. Response bodies are "
                    "returned as decoded text (UTF-8 with replacement characters), "
                    "bounded by max_response_bytes; a parsed 'json' field is included "
                    "only for non-truncated, small JSON responses with a JSON content "
                    "type. HTTP 4xx/5xx statuses return a successful result with "
                    "ok=false and status_code; network/timeout/TLS errors fail. Request "
                    "headers and bodies are never logged or echoed. WARNING: can contact "
                    "arbitrary http(s) URLs, including internal network hosts."
                ),
                input_schema=_http_request_schema(),
            ),
            Tool(
                name="http_get",
                description=(
                    "Convenience GET request (GET only; no request body). Returns the "
                    "response with status_code, ok, url, headers, content_type, body "
                    "text, truncated, body_bytes and elapsed_ms; response bodies are "
                    "returned as text and optionally parsed into 'json' when small, "
                    "complete and JSON-typed. HTTP 4xx/5xx statuses return ok=false "
                    "with the status/body; network/timeout errors fail. WARNING: can "
                    "contact arbitrary http(s) URLs, including internal network hosts."
                ),
                input_schema=_http_get_schema(),
            ),
            Tool(
                name="http_post",
                description=(
                    "Convenience POST request with an optional JSON body ('json_body', "
                    "any JSON value) or raw string body ('raw_body'); the two are "
                    "mutually exclusive. Returns status_code, ok, url, headers, "
                    "content_type, body text (bounded), truncated, body_bytes and "
                    "elapsed_ms, with optional parsed 'json' for small complete JSON "
                    "responses. HTTP 4xx/5xx statuses return ok=false with status/body; "
                    "network/timeout errors fail. Request headers/bodies are never "
                    "logged. WARNING: can contact arbitrary http(s) URLs, including "
                    "internal network hosts."
                ),
                input_schema=_http_post_schema(),
            ),
        ]

    def connect(self) -> ConnectResult:
        return ConnectResult(status=Status.CONNECTED)

    def ping(self) -> Status:
        return Status.CONNECTED

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if name not in ("http_request", "http_get", "http_post"):
            return ToolResult.failure(_NOT_FOUND, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            return ToolResult.failure(_INVALID_ARGUMENTS, "Arguments must be an object.")
        try:
            if name == "http_request":
                result = self._tool_http_request(args)
            elif name == "http_get":
                result = self._tool_http_get(args)
            else:
                result = self._tool_http_post(args)
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)
        return ToolResult.success(result)

    def _tool_http_request(self, args: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown(args, _REQUEST_KEYS)
        method = _method_arg(args)
        url = _validate_url(args.get("url"))
        headers = _validate_headers(args.get("headers"))
        params = _validate_params(args.get("params"))
        json_body, raw_body = _validate_body(args)
        timeout = _timeout_arg(args)
        max_response_bytes = _max_response_arg(args)
        follow_redirects = _follow_redirects_arg(args)
        return _run_request(
            method,
            url,
            headers=headers,
            params=params,
            json_body=json_body,
            raw_body=raw_body,
            timeout=timeout,
            max_response_bytes=max_response_bytes,
            follow_redirects=follow_redirects,
        )

    def _tool_http_get(self, args: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown(args, _GET_KEYS)
        url = _validate_url(args.get("url"))
        headers = _validate_headers(args.get("headers"))
        params = _validate_params(args.get("params"))
        timeout = _timeout_arg(args)
        max_response_bytes = _max_response_arg(args)
        follow_redirects = _follow_redirects_arg(args)
        return _run_request(
            "GET",
            url,
            headers=headers,
            params=params,
            json_body=None,
            raw_body=None,
            timeout=timeout,
            max_response_bytes=max_response_bytes,
            follow_redirects=follow_redirects,
        )

    def _tool_http_post(self, args: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown(args, _POST_KEYS)
        url = _validate_url(args.get("url"))
        headers = _validate_headers(args.get("headers"))
        params = _validate_params(args.get("params"))
        json_body, raw_body = _validate_body(args)
        timeout = _timeout_arg(args)
        max_response_bytes = _max_response_arg(args)
        follow_redirects = _follow_redirects_arg(args)
        return _run_request(
            "POST",
            url,
            headers=headers,
            params=params,
            json_body=json_body,
            raw_body=raw_body,
            timeout=timeout,
            max_response_bytes=max_response_bytes,
            follow_redirects=follow_redirects,
        )
