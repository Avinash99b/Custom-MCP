# HTTP / cURL plugin example

A stateless, `none`-auth plugin that makes simple cURL-style HTTP requests to
arbitrary `http://` and `https://` URLs. It uses `requests` and exposes three
tools:

| Tool | Method | Arguments |
| --- | --- | --- |
| `http_request` | any allowed method | `url` (required), `method`, `headers`, `params`, `json_body`, `raw_body`, `timeout_seconds`, `max_response_bytes`, `follow_redirects` |
| `http_get` | `GET` only | `url` (required), `headers`, `params`, `timeout_seconds`, `max_response_bytes`, `follow_redirects` |
| `http_post` | `POST` only | `url` (required), `headers`, `params`, `json_body`, `raw_body`, `timeout_seconds`, `max_response_bytes`, `follow_redirects` |

## Security warning

**This plugin can make outbound HTTP(S) requests to arbitrary URLs, including
hosts on internal networks, localhost and cloud metadata endpoints.** It has no
URL allowlist or network sandbox. Enable and use it carefully, only by trusted
owners, and treat its tool access as equivalent to giving the caller a generic
HTTP client from the server's network position.

## Auth, storage and environment

- Auth mode: `none` (no credentials; `connect()` and `ping()` return
  `CONNECTED`, and the plugin auto-connects).
- Stored keys: none. The plugin never reads or writes `ctx.storage` or
  `ctx.secrets` and keeps no per-account state on the instance or module.
- Environment overrides: none; there is no base URL. Every tool takes a full
  absolute URL.
- Request headers and request bodies are caller-supplied secrets: they are
  never logged, never included in tool results, and never included in error
  messages.

## Arguments

- `url` — required absolute `http://` or `https://` URL, max 2048 characters.
  Must include a host and must not contain whitespace or control characters
  (including CR/LF). Relative URLs, other schemes (`file:`, `ftp:`, ...),
  malformed URLs and embedded backslashes are rejected before any request.
- `method` — `http_request` only; case-insensitive, normalized to uppercase,
  default `GET`. Allowed: `GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`,
  `OPTIONS`.
- `headers` — optional object, max 50 entries and 64 KiB serialized. Header
  names must be valid HTTP tokens; values must be strings without CR/LF or
  control characters.
- `params` — optional query-parameter object, max 50 entries and 64 KiB
  serialized. Values may be strings, finite numbers, booleans, or arrays of
  those. Values are passed to `requests` as `params` and are never interpolated
  raw into the URL.
- `json_body` — optional JSON request body, any JSON-serializable value with
  finite numbers, serialized UTF-8 <= 256 KiB. Mutually exclusive with
  `raw_body`; sending both is rejected before any request.
- `raw_body` — optional raw string body, UTF-8 <= 256 KiB. Mutually exclusive
  with `json_body`. Use `"null"` to send the JSON literal `null`.
- `timeout_seconds` — number 1–30, default 15, clamped defensively. Every
  outbound request has a finite timeout.
- `max_response_bytes` — integer 1–1048576 (1 MiB), default 262144 (256 KiB),
  clamped defensively. The response body is read with streaming
  (`iter_content`) and at most `max_response_bytes` bytes are retained.
- `follow_redirects` — boolean, default `true`.

Unknown arguments are rejected (`additionalProperties: false` in the schemas and
defensive validation inside the plugin). Every validation failure returns
`invalid_arguments` and makes **no** HTTP request.

## Result

Successful tool calls return:

| Field | Meaning |
| --- | --- |
| `status_code` | HTTP status code (integer). |
| `ok` | `true` for 2xx/3xx, `false` for 4xx/5xx (and other non-2xx/3xx). |
| `url` | Final URL if available, sanitized (control characters removed, userinfo stripped, bounded to 2048 chars); falls back to the requested URL. |
| `method` | Normalized uppercase method actually used. |
| `elapsed_ms` | Wall-clock duration of the request/read in milliseconds. |
| `headers` | Response headers as an object, filtered and bounded: `Set-Cookie`, `Set-Cookie2`, `Authorization`, `Cookie`, `WWW-Authenticate`, `Proxy-Authenticate` and hop-by-hop headers (`Connection`, `Keep-Alive`, `TE`, `Trailer`, `Transfer-Encoding`, `Upgrade`, `Proxy-Authorization`) are omitted; at most 100 entries, values at most 4096 chars and total about 32 KiB. Request headers are never merged into this object. |
| `content_type` | Response `Content-Type` value (bounded), or `null` if absent. |
| `body` | Response body decoded as text (using the response encoding, falling back to UTF-8, with replacement characters for invalid/binary bytes). Bodies are returned as text intentionally; bound the size with `max_response_bytes`. |
| `truncated` | `true` when the upstream body exceeded `max_response_bytes` and was cut off. |
| `body_bytes` | Number of bytes in the returned `body` (<= `max_response_bytes`). |
| `json` | Present only when `content_type` contains `json`, the body is not truncated, parsing succeeds with finite JSON values, and the parsed serialization is <= 256 KiB. Otherwise omitted. |

**HTTP 4xx/5xx statuses are not tool failures**: they return
`ToolResult.success` with `ok: false`, the status code, filtered headers and
(bounded) body so the caller can inspect the response. Only transport-level
problems return `ToolResult.failure`:

- timeout, connection failure, read error or other request failure →
  `upstream_unavailable` (retryable)
- TLS verification error or too many redirects → `upstream_error` (not
  retryable)
- invalid URL/schema-level arguments → `invalid_arguments` (before network)
- unknown tool → `not_found`

Error messages are fixed safe strings and never contain request headers, bodies,
URLs or upstream exception text.

## Manifest

```json
{
  "name": "curl",
  "display_name": "HTTP / cURL",
  "description": "Simple cURL-style HTTP requests (GET/POST/PUT/PATCH/DELETE/HEAD/OPTIONS) to arbitrary http(s) URLs with bounded responses.",
  "version": "1.0.0",
  "entry": "plugin:CurlPlugin",
  "auth_modes": ["none"],
  "min_core_version": "0.1.0",
  "author": "Custom MCP"
}
```

## Build a package ZIP

Build outside the repository (for example `/tmp/opencode/curl.zip`) with the
Python standard library:

```bash
cd plugin_examples/curl
python - <<'PY'
import zipfile
from pathlib import Path

out = Path("/tmp/opencode/curl.zip")
out.parent.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
    for name in ("manifest.json", "plugin.py", "README.md"):
        archive.write(name, Path(name).as_posix())
print(f"wrote {out}")
PY
```

Validate it with the core validator:

```bash
uv run python - <<'PY'
from pathlib import Path
from custom_mcp.plugins.packaging import validate_package

validated = validate_package(Path("/tmp/opencode/curl.zip").read_bytes(), max_size_bytes=20 * 1024 * 1024)
print(validated.manifest.name, validated.manifest.entry, validated.warnings)
PY
```

Import `curl.zip` through the dashboard or `POST /api/plugins/import`, then call
the tools over MCP at `{BASE_URL}/mcp/curl/`. Because the auth mode is `none`,
the plugin connects automatically on install and startup.
