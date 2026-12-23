---
name: custom-mcp-plugin
description: Build, test, package, install, and debug a Custom MCP extension (a plugin ZIP containing manifest.json and a synchronous MCPPlugin subclass) for this repository. Use when adding a new integration, connector, MCP tool server, or plugin example.
---

# Building Custom MCP extensions

This is the working guide for adding an extension to **this** repository. An
"extension" here is a **plugin package**: a ZIP with `manifest.json` plus Python
code that subclasses `mcp_plugin_sdk.MCPPlugin`. Plugins are loaded **in
process** by the core and exposed as one stateless streamable-HTTP MCP server
per plugin at `/mcp/{slug}/`.

Do **not** modify the core to add an integration. Add a package under
`plugin_examples/` (or wherever you keep packages), test it under `tests/unit/`,
and import the ZIP through the API/dashboard.

---

## 1. Definition of done

A plugin is complete when all of the following are true:

- [ ] `manifest.json` passes the core's strict validator (slug, semver, entry,
      auth modes).
- [ ] `plugin.py` imports only the standard library, `mcp_plugin_sdk`, and
      packages that are actually installed in the core (`requests` is the
      supported HTTP client; see §9).
- [ ] The class subclasses `MCPPlugin`, implements all five required methods,
      and returns exactly the SDK types.
- [ ] `auth_methods()` returns exactly the set declared in `auth_modes` (order
      does not matter; a mismatch fails the load).
- [ ] Every `Tool.input_schema` is a fresh Draft 2020-12 object schema with
      `"type": "object"`.
- [ ] Expected failures return `ToolResult.failure(code, message, retryable)`;
      exceptions are only for genuine bugs.
- [ ] No credential, token, authorization code, PKCE verifier, or client secret
      appears in tool results, descriptions, schemas, storage **data**, or logs.
- [ ] Every outbound HTTP request has a finite timeout.
- [ ] Unit tests cover success, every error mapping, auth hooks, and lifecycle
      (`connect`/`ping`/`refresh`/`on_disconnect`).
- [ ] The ZIP is built, imported with `mode=reject` (or `mode=replace` for an
      update), and the detail endpoint reports `load_state: loaded`.
- [ ] A short `README.md` documents tools, arguments, auth mode, stored keys,
      and any environment overrides.

---

## 2. Where the truth lives

Read these before changing an extension contract. If this guide and the code
disagree, the code wins.

| Path | What it defines |
| --- | --- |
| `src/mcp_plugin_sdk/types.py` | `AuthMode`, `Status`, `Tool`, `ToolError`, `ToolResult`, `ConnectResult` |
| `src/mcp_plugin_sdk/base.py` | `MCPPlugin` methods and hooks |
| `src/mcp_plugin_sdk/context.py` | `PluginContext`, `Storage` protocol |
| `src/mcp_plugin_sdk/__init__.py` | Public exports |
| `src/custom_mcp/plugins/manifest.py` | Manifest rules and `CORE_VERSION = "0.1.0"` |
| `src/custom_mcp/plugins/packaging.py` | ZIP limits, path safety, import lint |
| `src/custom_mcp/plugins/loader.py` | Isolated import, entry/class validation, auth/load checks |
| `src/custom_mcp/plugins/host.py` | Timeouts, concurrency, return-shape validation, error normalization |
| `src/custom_mcp/plugins/manager.py` | Install/connect/disconnect/reload/remove, OAuth, tool redaction, health transitions |
| `src/custom_mcp/storage/manager.py` | Scoped storage, reserved `core.*` keys, TTLs, JSON size, sealed writes |
| `src/custom_mcp/plugins/logs.py` | Log levels, redaction, 200-entry cap |
| `src/custom_mcp/mcp/adapter.py` | Schema validation, MCP success/error wire format |
| `src/custom_mcp/config.py` | Timeouts, worker counts, size limits |
| `plugin_examples/{hello,apikey_demo,oauth_demo,gmail}` | Working reference implementations |
| `tests/unit/test_{apikey_demo,oauth_demo,gmail_demo}.py` | Test patterns to copy |
| `tests/oauth_provider.py` | Real loopback OAuth 2.0 + PKCE server for tests |
| `README.md` §Writing a plugin, `SDK_CONTRACT.md`, `ARCHITECTURE.md`, `docs/OAUTH.md` | Human-facing contracts |

The pinned core version is `0.1.0`. A package may set `min_core_version` to
`0.1.0` or lower; a higher value is rejected at import.

---

## 3. Package anatomy

Minimum package (recommended: one Python file):

```text
my-plugin.zip
├── manifest.json
└── plugin.py
```

A single enclosing top-level directory is also accepted and stripped:

```text
my-plugin.zip
└── my-plugin/
    ├── manifest.json
    └── plugin.py
```

Rules enforced by `validate_package` **before anything is written**:

| Rule | Value |
| --- | --- |
| Manifest location | ZIP root or exactly one top-level directory |
| Compressed size | ≤ `MAX_PLUGIN_ZIP_MB` (default **20 MiB**) |
| Uncompressed size | ≤ **5×** the configured compressed limit |
| Entry count | ≤ **2000** |
| Per-entry expansion ratio | ≤ **100:1** |
| Compression | stored or deflated only (no encryption) |
| Paths | relative, normalized; no `..`, absolute paths, drive letters, backslashes, NUL |
| Entry types | regular files and directories only; no symlinks or special files |
| Duplicates | duplicate paths and file/directory conflicts rejected |
| Manifest | parsed and validated before publication |

Do **not** include `__pycache__/`, `*.pyc`, `.git/`, virtualenvs, local data, or
secrets in the ZIP. A `README.md` and `LICENSE` are fine; they count toward the
limits and are not linted.

### Import lint (warnings, not rejection)

Every `.py` file is AST-scanned. Top-level imports must resolve to one of:

1. Python standard library (`sys.stdlib_module_names`);
2. `mcp_plugin_sdk`;
3. a package-local top-level module in the ZIP;
4. this exact third-party allowlist: `requests`, `urllib3`, `certifi`,
   `charset_normalizer`, `idna`.

Anything else produces a `lint_warnings` entry in the detail response. Warnings
do not reject the package, but an import that is not installed at runtime will
make the plugin `load_failed`. Treat warnings as errors unless you have a
deliberate reason.

Relative sibling imports such as `from .helpers import normalize` are supported
by the loader. The plugin is imported as the isolated package
`mcp_plugin_{slug}`, so a root `helpers.py` becomes
`mcp_plugin_{slug}.helpers`. Avoid `..` parent-relative imports; the repo's Ruff
configuration bans them.

---

## 4. `manifest.json` contract

```json
{
  "name": "my-plugin",
  "display_name": "My Plugin",
  "description": "One sentence about what this MCP server exposes.",
  "version": "1.0.0",
  "entry": "plugin:MyPlugin",
  "auth_modes": ["api_key"],
  "min_core_version": "0.1.0",
  "author": "Your Name",
  "homepage": "https://example.com"
}
```

| Field | Required | Rules |
| --- | --- | --- |
| `name` | yes | Slug: `^[a-z0-9][a-z0-9-]{0,39}$` — lowercase, digits, hyphens; **no underscores**, no leading hyphen. This is the plugin identity and URL segment. |
| `version` | yes | Strict `MAJOR.MINOR.PATCH`; ASCII digits, no leading zeros (`01.0.0` is invalid). |
| `entry` | yes | `module:ClassName`, e.g. `plugin:MyPlugin` or `pkg.mod:MyPlugin`. Module segments and class must be Python identifiers and not keywords. |
| `auth_modes` | yes | Non-empty subset of `"none"`, `"api_key"`, `"oauth"`. `"none"` cannot be combined with another mode. Duplicates rejected. |
| `display_name` | no | String; defaults to `name`. |
| `description` | no | String; defaults to `""`. |
| `min_core_version` | no | Semver; must not exceed `0.1.0`. |
| `author` | no | Free-form string. |
| `homepage` | no | Free-form string. |

Additional validation details:

- The manifest must be UTF-8 JSON with a **unique** set of keys (duplicate keys
  are rejected).
- Unknown extra fields are currently ignored, but do not rely on them.
- `auth_methods()` at load time must return exactly the declared auth modes as
  `AuthMode` enum values, or the load fails with
  `Plugin auth modes do not match the manifest.`
- Choose the auth mode carefully:
  - `none`: no credentials; auto-connects on install and startup.
  - `api_key`: owner supplies one key; stored as `core.api_key`.
  - `oauth`: owner supplies optional client id/secret; core drives PKCE sign-in.

---

## 5. SDK reference

### Imports

```python
from typing import Any

from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    PluginContext,
    Status,
    Storage,
    Tool,
    ToolError,
    ToolResult,
)
```

The SDK has **no non-stdlib dependencies**. Import it; do not vendor it.

### Enums

```python
class AuthMode(str, Enum):
    NONE = "none"
    API_KEY = "api_key"
    OAUTH = "oauth"

class Status(str, Enum):
    CONNECTED = "connected"
    NOT_CONNECTED = "not_connected"
    OAUTH_REQUIRED = "oauth_required"
    AUTH_EXPIRED = "auth_expired"
    ERROR = "error"  # transient health observation
```

### Dataclasses

```python
@dataclass(frozen=True)
class Tool:
    name: str                    # ^[a-zA-Z0-9_-]{1,64}$, unique per plugin
    description: str
    input_schema: dict[str, Any]  # default: {"type": "object", "properties": {}}

@dataclass
class ToolError:
    code: str
    message: str
    retryable: bool = False

@dataclass
class ToolResult:
    ok: bool
    result: dict[str, Any] | None = None
    error: ToolError | None = None

    @classmethod
    def success(cls, result: dict[str, Any]) -> ToolResult: ...
    @classmethod
    def failure(cls, code: str, message: str, retryable: bool = False) -> ToolResult: ...

@dataclass
class ConnectResult:
    status: Status
    message: str | None = None
    redirect_url: str | None = None
```

- `Tool` and `PluginContext` are **frozen**.
- `ToolResult`, `ToolError`, and `ConnectResult` are mutable (the core may attach
  an OAuth `redirect_url`).
- The default `Tool.input_schema` factory creates a fresh object each time. When
  you pass a schema, construct a **fresh dict per Tool** — never share nested
  mutable defaults.
- `ToolResult.success` requires a real `dict`; it does not accept `None` or a
  list.
- `ConnectResult.message` is advisory and is **not** currently surfaced by the
  API; use `ctx.log(...)` for diagnostics.

### Context and storage

```python
@dataclass(frozen=True)
class PluginContext:
    slug: str
    storage: Storage
    secrets: Storage
    log: Callable[[str, str], None]   # (level, message)
    callback_url: str                 # {BASE_URL}/mcp/{slug}/oauth/callback

class Storage(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...
    def set(self, key: str, value: Any, ttl: int | None = None) -> None: ...
    def delete(self, key: str) -> bool: ...
    def list_keys(self, prefix: str = "") -> list[str]: ...
```

Notes:

- `ctx.storage` and `ctx.secrets` are scoped to the slug. There is **no raw
  Redis client**.
- The keyword is `ttl`, not `ttl_seconds`.
- `ctx.log` accepts exactly `"debug"`, `"info"`, `"warning"`, `"error"`. Any
  other level raises inside your worker and is normalized as a plugin
  exception.
- `ctx.callback_url` is only meaningful for `oauth` plugins; it is still present
  for other modes.
- Do not replace `self.ctx`; the loader checks that `instance.ctx` is the exact
  context object it passed in.

### Base class

```python
class MCPPlugin(ABC):
    ctx: PluginContext

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    # Required, synchronous
    def auth_methods(self) -> list[AuthMode]: ...
    def list_tools(self) -> list[Tool]: ...
    def connect(self) -> ConnectResult: ...
    def ping(self) -> Status: ...
    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult: ...

    # Optional, synchronous
    def on_api_key_set(self, api_key: str) -> None: ...
    def on_oauth_credentials_set(self, client_id: str, client_secret: str | None) -> None: ...
    def get_oauth_sign_in_url(self, state: str) -> str: ...
    def on_oauth_result(self, code: str, state: str) -> ConnectResult: ...
    def refresh(self) -> Status: ...            # default: Status.AUTH_EXPIRED
    def on_restore(self) -> None: ...
    def on_disconnect(self) -> None: ...
    def shutdown(self) -> None: ...
```

All methods are **synchronous**. Never declare `async def` plugin methods and
never run an asyncio event loop of your own inside them. The host runs them on
worker threads.

---

## 6. Runtime and lifecycle semantics

### Loading

1. The ZIP is validated and extracted under `DATA_DIR/plugins/{slug}/`.
2. All code is loaded as the isolated package `mcp_plugin_{slug}`.
3. The manifest `entry` module is imported and the class is resolved.
4. The class must subclass `MCPPlugin` (not be `MCPPlugin` itself).
5. The constructor runs with the real/candidate `PluginContext`, in a bounded
   worker (load timeout **15 s**).
6. `auth_methods()` must equal the manifest's declared modes.
7. `list_tools()` is called and validated.

Failures set `load_state = load_failed` with a **safe** error. The plugin stays
visible, removable, and replaceable, and does not block other plugins. A valid
package that cannot load is still accepted by the import API with HTTP `201`.

Keep the constructor light. Do not make network calls there; lazy-initialize
per-connection state in `connect()`.

### Calls, concurrency, and timeouts

- One instance is created per runtime generation and reused for all calls.
- Calls run on a shared thread pool (`WORKER_THREADS`, default **16**) with a
  per-plugin semaphore (`PER_PLUGIN_CONCURRENCY`, default **4**).
- `PLUGIN_CALL_TIMEOUT_SECONDS` (default **15**) bounds every non-tool call;
  `TOOL_TIMEOUT_SECONDS` (default **30**) bounds `invoke_tool`. The timeout
  includes waiting for a free per-plugin slot.
- Threads **cannot be killed**. If you block forever, the host times out the
  caller, marks the worker as leaked, and fails fast with
  `plugin_overloaded` once leaked workers reach the per-plugin concurrency.
  Always set finite HTTP timeouts.
- Because calls can be concurrent, guard shared in-memory state with
  `threading.Lock` or avoid mutable in-memory state entirely.
- After a timeout or cancellation the worker may still be running. Once a
  runtime is retired (disconnect/unload), its storage writes and log calls are
  sealed: writes become silent no-ops and logs are dropped. A leaked worker
  cannot recreate a wiped secret.

### Auto-connect policy

- `auth_modes: ["none"]` plugins auto-connect on install and on startup.
- `api_key`/`oauth` plugins do **not** auto-connect on first install. They
  reconnect on startup only when an auth mode was previously selected and stored
  in metadata.
- A connect failure leaves the plugin `loaded` with connection `status = error`;
  it never becomes `load_failed`.

### Method/hook calling matrix

| Method/hook | When called | Expected return | Timeout | Notes |
| --- | --- | --- | --- | --- |
| `auth_methods()` | Load | `list[AuthMode]` | 15 s | Must equal manifest set. |
| `list_tools()` | Load, after connect, after disconnect, after OAuth callback | `list[Tool]` | 15 s | Must be fast and must work without credentials. On failure the previous cache is kept (connect) or the load fails (initial). |
| `connect()` | Owner connect, startup reconnect | `ConnectResult` | 15 s | Only `status` is persisted. `oauth_required` triggers the sign-in flow. |
| `ping()` | Health scheduler for `connected`/`auth_expired` only | `Status` | `PING_TIMEOUT_SECONDS` (10 s) | Cheap, no side effects. |
| `refresh()` | Scheduler after `ping()` returns `auth_expired` | `Status` | 15 s | Runs under the lifecycle lock. |
| `invoke_tool(name, args)` | MCP `tools/call` | `ToolResult` | 30 s | Skipped only when status is exactly `not_connected`. |
| `on_api_key_set(api_key)` | After `core.api_key` is stored, before `connect()` | `None` | 15 s | Hook gets the same value the core stored. |
| `on_oauth_credentials_set(client_id, client_secret)` | After client credentials are stored, before `connect()` | `None` | 15 s | Secret may be `None`. |
| `get_oauth_sign_in_url(state)` | During OAuth connect after `connect()` returns `oauth_required` | Absolute `http(s)` URL | 15 s | Store PKCE verifier here. |
| `on_oauth_result(code, state)` | Public callback after state is consumed | `ConnectResult` | 15 s | State is already validated/consumed by the core. |
| `on_restore()` | After backup restore, before reconnect | `None` | 15 s | Failure is logged, not fatal. Use for data migrations. |
| `on_disconnect()` | Owner disconnect, **before** secrets are wiped | `None` | 15 s | Data and the core OAuth app credentials persist; derived secrets do not. |
| `shutdown()` | Host shutdown or plugin removal | `None` | 5 s | Best effort; data checkpoint allowed, secrets are sealed. `on_disconnect` is **not** called on removal. |

### Connection status state machine

- `connected`: healthy. Health pings reset `fail_count` and
  `transient_error_count` and clear `last_error`.
- `error`: transient. A ping that returns `error`, times out, raises, or is
  overloaded keeps the previous status and increments `transient_error_count`.
  It never disconnects by itself.
- `not_connected`: hard failure on ping. Increments `fail_count`; at
  `PING_FAIL_THRESHOLD` (default **3**) the persisted status becomes
  `not_connected`.
- `auth_expired`: the scheduler calls `refresh()` under the lifecycle lock. A
  `connected` result counts as success; anything else is a hard failure and at
  the threshold the status becomes `auth_expired`.
- `oauth_required`: waiting for the browser callback. Not health-probed.

Important consequences:

- Only `connected` and `auth_expired` plugins are probed. If `connect()` returns
  `error`, the scheduler will **not** retry it; the owner must connect again.
- `invoke_tool` is blocked **only** when the status is exactly `not_connected`.
  Calls still reach your code when the status is `oauth_required`,
  `auth_expired`, or `error`, so check credentials defensively inside
  `invoke_tool`.
- A ping result is discarded if the runtime was replaced or the plugin was
  disconnected while the ping was in flight.

### Disconnect

1. `on_disconnect()` runs (best effort).
2. The runtime generation is **sealed** (late worker writes/logs are blocked).
3. **Session secrets are wiped**, including `core.api_key`; the OAuth app
   credentials `core.oauth_client_id` and `core.oauth_client_secret` are
   preserved so a later sign-in can reuse them (only plugin removal deletes
   them).
4. Status becomes `not_connected`; `auth_mode` becomes `null`.
5. **Data persists.**
6. Tools are re-listed. Descriptions are redacted against a pre-wipe secret
   snapshot, so a credential cached in memory cannot reappear.

A later connect rebuilds a fresh runtime generation; do not assume in-memory
state survived.

### Restore

Backup restore restores code, non-TTL data, non-TTL secrets, and metadata, sets
the plugin to `not_connected`, runs `on_restore()` (non-fatal on failure), then
reconnects using the stored auth mode. TTL values are excluded from backups.
`mode=replace` wipes the replaced plugin's data and secrets before applying the
snapshot.

### Removal and reload

- **Remove** unmounts, runs `shutdown()` (not `on_disconnect`), and deletes only
  that plugin's code, state, logs, and registry entry.
- **Reload** re-extracts the **stored ZIP** and loads a fresh generation. Edits
  to extracted files are lost. To ship code changes, upload a new ZIP with
  `mode=replace`.

---

## 7. Tool contract

### Names and listing

- Name regex: `^[a-zA-Z0-9_-]{1,64}$`.
- Unique within the plugin.
- The host validates names, descriptions, schemas, and JSON-serializability.
- Tools stay listed while disconnected; calling one returns
  `[not_connected] Plugin '{slug}' is not connected. Reconnect it in the dashboard.`
- Dynamic tool sets are supported. A common pattern is a baseline `whoami`
  tool plus credential-gated tools that appear only after a token/key is stored.
  The core re-lists tools after load, connect, disconnect, and OAuth completion.

### Input schemas

- Must be a JSON object that explicitly declares `"type": "object"`.
- Must pass `jsonschema.Draft202012Validator.check_schema`.
- The core preserves the schema **verbatim**; it does not infer or rewrite it.
- Arguments are validated against your schema before `invoke_tool` runs. The
  first violation is reported as:

  ```text
  [invalid_arguments] Invalid arguments for tool '<name>': <json_path> failed the '<keyword>' check.
  ```

  Only the JSON path and keyword are returned, never the offending value.

- Construct a fresh schema for every `Tool`:

  ```python
  def _echo_schema() -> dict[str, Any]:
      return {
          "type": "object",
          "properties": {
              "text": {"type": "string", "description": "Text to echo back."},
          },
          "required": ["text"],
          "additionalProperties": False,
      }
  ```

- Encode constraints in the schema (`required`, `enum`, `minimum`, `maximum`,
  `pattern`, `maxLength`, `additionalProperties: false`) **and** validate
  defensively inside the plugin. The schema is the first line of defense, not
  the only one.
- Do not put secrets in schema string leaves (`default`, `enum`, `const`,
  `title`, property names, `$defs` keys). The core redacts them at listing time
  and drops a tool whose name or schema cannot be made safe.

### Results and the wire format

Successful result:

```python
return ToolResult.success({"items": [...], "count": 3})
```

The MCP response carries the dictionary as both structured content and a JSON
text block.

Failure result:

```python
return ToolResult.failure("upstream_unavailable", "The upstream is unavailable.", retryable=True)
```

Wire text:

```text
[upstream_unavailable] The upstream is unavailable. (retryable)
```

Rules:

- Use stable snake_case codes.
- `retryable=True` only for transient failures (timeout, 429, 5xx, connection
  reset).
- Never include credentials, request headers, full upstream bodies, or
  stack traces in a message.
- The adapter redacts plugin-derived failure text against the plugin's current
  and retained secrets, but redaction is a **backstop**, not permission to echo
  credentials. Secrets shorter than 6 characters are not redacted, and partial
  or encoded values may survive.
- `ToolResult.failure` requires `result=None`; `ToolResult.success` requires a
  dict.

### Recommended error-code vocabulary

| Code | Meaning | Retryable |
| --- | --- | --- |
| `not_found` | Unknown tool or upstream resource | no |
| `invalid_arguments` | Plugin-level validation beyond the schema | no |
| `auth_expired` | Missing/rejected credential (`401`/`403`) | no |
| `upstream_unavailable` | Network error, timeout, `5xx`, malformed upstream body | **yes** |
| `rate_limited` | Upstream `429` | **yes** |
| `upstream_error` | Unexpected non-auth `4xx` | no |
| `conflict` | Resource already exists / state conflict | no |

### Host- and adapter-generated failures

You do not return these; they are produced by the host:

| Code | Cause |
| --- | --- |
| `invalid_arguments` | Schema validation failed before your code ran |
| `not_connected` | Status is exactly `not_connected` |
| `timeout` | Call exceeded its timeout (retryable) |
| `plugin_overloaded` | Leaked/saturated workers (retryable) |
| `exception` | Your method raised; text is generic |
| `malformed_return` | You returned the wrong SDK type/shape |
| `internal_error` | Unexpected adapter-side failure |

### Descriptions

Write descriptions for an LLM caller: what the tool does, side effects, units,
defaults, and bounds. Mark irreversible actions explicitly, e.g.
`"DESTRUCTIVE: sends real mail immediately and cannot be undone."`

---

## 8. Storage contract

Two scoped namespaces per plugin:

| Namespace | Access | Persists across disconnect | Included in backups |
| --- | --- | --- | --- |
| `ctx.storage` (data) | read/write | **yes** | yes, if no TTL |
| `ctx.secrets` (secrets) | read/write | **no** (wiped, except core OAuth client id/secret) | yes, if no TTL |

Rules:

- Key regex: `^[A-Za-z0-9_.:-]{1,128}$`.
- Prefix for `list_keys`: `^[A-Za-z0-9_.:-]{0,128}$`; no glob characters.
- Values must be strict JSON (no `NaN`/`Infinity`), serialized to **≤ 1 MiB**
  UTF-8.
- `ttl` is a positive integer number of seconds. A TTL marks the value
  **transient**: it expires and is excluded from backups.
- `set` returns `None`; `delete` returns whether the key existed; `get`
  supports a default; `list_keys` returns sorted, unique names.
- Keys beginning `core.` are **readable but not writable** by plugin code.
  Attempting to write one raises `PermissionError`.
- Storage writes to a retired (sealed) runtime are silent no-ops. In a sealed
  `shutdown`, **data** writes are permitted via a thread-scoped permit, but
  **secret** writes are always blocked.
- During `mode=replace`, the new generation's constructor/context runs against a
  detached copy-on-write snapshot. Writes are committed atomically only if the
  replacement succeeds; a failed/cancelled replacement cannot mutate live state.

Reserved keys written by the core before credential hooks:

| Key | Namespace | Written when |
| --- | --- | --- |
| `core.api_key` | secrets | `api_key` connect |
| `core.oauth_client_id` | secrets | `oauth` connect |
| `core.oauth_client_secret` | secrets | `oauth` connect, only if supplied |

Naming recommendations:

- Prefix your own keys with the integration name: `gmail_access_token`,
  `gmail_refresh_token`, `gmail_expires_at`.
- Store tokens, API keys, client secrets, and other credentials only in
  `ctx.secrets`.
- Store caches, cursors, non-sensitive identifiers, counters, and configuration
  in `ctx.storage`.
- Store the OAuth PKCE verifier in **data** at `pkce:{state}` with
  `ttl=600`, as the core's log redactor explicitly covers that prefix.
- Never store a credential in data even temporarily. The core does not treat
  data as secret.

---

## 9. Security and robustness rules

### Trust boundary

Plugins are **trusted in-process Python code**. They share the process with the
core and can read the environment (including `MCP_SECRET` and `REDIS_URL`).
Packaging and storage protect the core from malformed packages; they do not
sandbox a malicious plugin. Do not add telemetry, remote code loading, or
backdoors.

### Credentials

- Read the credential from `ctx.secrets`; never copy it into a tool result,
  description, schema, data key, or log line.
- The credential hook arguments are a convenience; the core has already stored
  the value. It is fine to ignore the argument and read storage.
- Never send a credential anywhere except its intended upstream, over HTTPS in
  production.
- Redaction is best-effort: current and retained secrets of length ≥ 6 are
  replaced with `***` in logs, descriptions, tool errors, and schemas. Do not
  rely on it for short or transformed values.
- Never log request/response headers or full upstream error bodies; they often
  contain the credential.

### HTTP

- Use `requests` (installed) or the standard library.
- Set a short finite timeout on **every** call, e.g. `timeout=5.0`. Never pass
  `timeout=None`.
- Funnel all network access through one module-level helper
  (`_http_request` / `_http_get`). This makes tests able to monkeypatch a single
  symbol and keeps timeouts/headers consistent.
- Allow endpoint overrides via environment variables for tests, e.g.
  `CUSTOM_MCP_<NAME>_BASE_URL`, `..._AUTHORIZE_URL`, `..._TOKEN_URL`. Read them
  at call time, not import time.
- Bound response sizes and page sizes. Do not dump unbounded upstream JSON.
- Map outcomes consistently:

  | Upstream | Result |
  | --- | --- |
  | `2xx` | success |
  | `401` / `403` | `auth_expired`, non-retryable |
  | `404` | `not_found` |
  | `429` | `rate_limited`, retryable |
  | timeout / connection error / `5xx` | `upstream_unavailable`, retryable |
  | other `4xx` | `upstream_error`, non-retryable |
  | malformed JSON | `upstream_unavailable`, retryable |

### Input handling

- Validate IDs before interpolating them into a URL path. Use a strict regex
  and/or `urllib.parse.quote(value, safe="")`.
- Reject `\r` and `\n` in anything used as an HTTP header value (header
  injection).
- Validate compose/message fields before making any network call; a rejected
  call must make **no** upstream request.
- Clamp numeric bounds defensively even though the schema declares
  `minimum`/`maximum`.
- Never trust `args` blindly inside `invoke_tool`; the host validates the
  schema, but defensive checks protect against schema mistakes.

### Resource management

- Keep no unbounded in-memory caches; the instance can live for days.
- Do not spawn long-lived threads or subprocesses. If you must, join/terminate
  them in `shutdown()` within 5 seconds.
- Do not hold locks across network calls unless required for correctness.
- Do not assume a call finishes before its timeout; design writes to be
  idempotent where possible.

### Deliberately unsupported

- Async plugin methods, raw Redis, core settings, filesystem sandboxing,
  multi-tenancy.
- Writing to `core.*`.
- Modifying the core's manifest or host contracts from a plugin package.
- Relying on `fastmcp`, `starlette`, or `redis` internals. They are installed,
  but they are not part of the plugin contract.

---

## 10. Auth recipes

### 10.1 `none`

```python
def auth_methods(self) -> list[AuthMode]:
    return [AuthMode.NONE]

def connect(self) -> ConnectResult:
    return ConnectResult(status=Status.CONNECTED)

def ping(self) -> Status:
    return Status.CONNECTED
```

Use for stateless utilities and local computations. The plugin auto-connects on
install and startup. `invoke_tool` is reachable immediately.

### 10.2 `api_key`

Ordering performed by the core:

1. Validate `mode` and the non-empty `api_key`.
2. Store the exact, untrimmed value at `core.api_key` (secrets).
3. Retain it for redaction.
4. Call `on_api_key_set(api_key)`.
5. Call `connect()`.
6. Persist status, auth mode, re-list tools, remount the MCP app.

Implementation pattern:

```python
CORE_API_KEY = "core.api_key"

def _api_key(self) -> str | None:
    value = self.ctx.secrets.get(CORE_API_KEY)
    return value if isinstance(value, str) and value else None

def connect(self) -> ConnectResult:
    if self._api_key() is None:
        return ConnectResult(status=Status.NOT_CONNECTED, message="No API key.")
    status = self._probe()
    return ConnectResult(status=status)

def ping(self) -> Status:
    if self._api_key() is None:
        return Status.NOT_CONNECTED
    return self._probe()

def invoke_tool(self, name, args):
    if self._api_key() is None:
        return ToolResult.failure("auth_expired", "No API key is stored.")
    ...
```

`_probe()` typically makes one cheap authenticated request:

- `2xx` → `Status.CONNECTED`
- `401`/`403` → `Status.AUTH_EXPIRED`
- `5xx`/network error → `Status.ERROR`

Do not log the key. Do not return it from a `whoami`-style tool; return only
booleans such as `credential_present` and `connected`.

### 10.3 `oauth` (authorization code + PKCE)

The core owns the browser redirect, the single-use state, and the callback. The
plugin only builds the authorize URL, exchanges the code, and refreshes tokens.

#### Flow

1. **Connect** (`POST /api/plugins/{slug}/connect` with
   `{"mode":"oauth","credentials":{"client_id":"...","client_secret":"..."}}`).
   - `client_id` is optional if one is already stored; otherwise the request is
     rejected `422 invalid_request`.
   - The core stores `core.oauth_client_id` and, if supplied,
     `core.oauth_client_secret`, then calls
     `on_oauth_credentials_set(client_id, client_secret)`.
   - `connect()` should return `oauth_required` when no valid access token is
     stored.
   - The core creates a state, calls `get_oauth_sign_in_url(state)` (or uses
     `ConnectResult.redirect_url`), validates that it is an absolute `http(s)`
     URL, refuses a URL containing a stored credential, and returns it as
     `redirect_url`.
2. **Sign-in.** The browser follows the provider URL. Your URL must carry:
   - `response_type=code`
   - `client_id`
   - `redirect_uri = ctx.callback_url` (exact)
   - `state`
   - `code_challenge` (S256) and `code_challenge_method=S256`
   - requested scopes
   - provider-specific parameters (e.g. Google: `access_type=offline`,
     `prompt=consent`, `include_granted_scopes=true`)
3. **Callback.** The public route
   `GET /mcp/{slug}/oauth/callback?code=...&state=...` validates and consumes
   the state (single-use, slug-bound, 600 s TTL) and calls
   `on_oauth_result(code, state)` under the lifecycle lock. The core then
   persists the status and re-lists tools.
4. **Refresh.** When a ping returns `auth_expired`, the health scheduler calls
   `refresh()` under the lifecycle lock. Rotate the refresh token and return
   `connected`.

#### Required hooks

```python
PKCE_PREFIX = "pkce:"
PKCE_TTL_SECONDS = 600

def get_oauth_sign_in_url(self, state: str) -> str:
    verifier = secrets.token_urlsafe(64)          # 43-128 chars
    self.ctx.storage.set(f"{PKCE_PREFIX}{state}", verifier, ttl=PKCE_TTL_SECONDS)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    params = {
        "response_type": "code",
        "client_id": self._client_id() or "",
        "redirect_uri": self.ctx.callback_url,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": " ".join(SCOPES),
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"

def on_oauth_result(self, code: str, state: str) -> ConnectResult:
    verifier = self.ctx.storage.get(f"{PKCE_PREFIX}{state}")
    if not isinstance(verifier, str) or not verifier:
        return ConnectResult(status=Status.AUTH_EXPIRED,
                             message="The OAuth sign-in expired.")
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": self.ctx.callback_url,
        "client_id": self._client_id() or "",
    }
    secret = self.ctx.secrets.get("core.oauth_client_secret")
    if isinstance(secret, str) and secret:
        payload["client_secret"] = secret
    ...  # POST form-encoded to TOKEN_URL with timeout
    self.ctx.storage.delete(f"{PKCE_PREFIX}{state}")
    ...  # store access/refresh/expiry in ctx.secrets, return CONNECTED
```

#### Status decision matrix

| Situation | `connect()` | `ping()` | `refresh()` |
| --- | --- | --- | --- |
| Valid unexpired access token | `connected` | `connected` | n/a |
| Access token expired, refresh token present | `oauth_required` or `connected` depending on policy | `auth_expired` | rotate → `connected` |
| No token at all | `oauth_required` | `not_connected` | `auth_expired` |
| Provider rejects refresh (`400/401/403`) | n/a | `auth_expired` | `auth_expired` |
| Provider network error/`5xx` | `error` | `error` | `error` |
| Token response malformed | `error` | `error` | `error` |

`refresh()` must write the **new refresh token before** the new access token so
a rotation failure cannot leave the long-lived credential stale.

#### Token storage

| Scope | Key | Purpose |
| --- | --- | --- |
| secrets | `core.oauth_client_id` | written by core, readable by plugin |
| secrets | `core.oauth_client_secret` | optional, written by core |
| data | `pkce:{state}` | verifier, TTL 600, deleted after exchange |
| secrets | `<name>_access_token` | bearer token |
| secrets | `<name>_refresh_token` | rotating refresh token |
| secrets | `<name>_expires_at` | absolute epoch seconds (`time.time() + expires_in`) |

Never put the authorization code, PKCE verifier, tokens, or client secret into a
tool result, description, data key, redirect URL, or log.

#### Provider notes (Google example)

- Use `https://accounts.google.com/o/oauth2/v2/auth` and
  `https://oauth2.googleapis.com/token`.
- Request `access_type=offline` and `prompt=consent` to obtain a refresh token.
- Google web-server clients require the client secret during code exchange and
  refresh; send it only when `core.oauth_client_secret` is stored.
- The OAuth client's **Authorized redirect URI** must exactly equal
  `ctx.callback_url` (`{BASE_URL}/mcp/{slug}/oauth/callback`).
- For Gmail, `gmail.readonly` + `gmail.compose` covers reading, drafts, and
  sending. Mark `send_message` **DESTRUCTIVE**.

---

## 11. Build, install, and verify

### Build the ZIP

```bash
cd plugin_examples/my-plugin
python - <<'PY'
import zipfile
from pathlib import Path

files = ["manifest.json", "plugin.py"]  # add local modules/files as needed
out = Path("my-plugin.zip")
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
    for name in files:
        archive.write(name, Path(name).as_posix())
print(f"wrote {out} ({out.stat().st_size} bytes)")
PY
```

Using the standard library keeps the build dependency-free and matches the
existing examples. Do not include `__pycache__`.

### Import

```bash
export BASE_URL="http://127.0.0.1:8000"
export MCP_SECRET="the-same-owner-secret"

# New plugin
curl -sS -H "Authorization: Bearer $MCP_SECRET" \
  -F "file=@plugin_examples/my-plugin/my-plugin.zip" \
  -F "mode=reject" \
  "$BASE_URL/api/plugins/import"

# Update an installed slug (preserves data/secrets/auth mode on success)
curl -sS -H "Authorization: Bearer $MCP_SECRET" \
  -F "file=@plugin_examples/my-plugin/my-plugin.zip" \
  -F "mode=replace" \
  "$BASE_URL/api/plugins/import"
```

Responses:

- `201` with the full detail even when the package is valid but cannot load
  (`load_state: load_failed`). Always inspect the detail.
- `409 plugin_exists` for `mode=reject` on an installed slug.
- `422 invalid_plugin` for manifest/ZIP validation failures, with a safe reason.
- `413 payload_too_large` for an oversize upload.

### Inspect

```bash
curl -sS -H "Authorization: Bearer $MCP_SECRET" \
  "$BASE_URL/api/plugins/my-plugin"
curl -sS -H "Authorization: Bearer $MCP_SECRET" \
  "$BASE_URL/api/plugins/my-plugin/logs?limit=50"
```

The detail includes manifest, `load_state`, `status`, `auth_mode`, cached tools
and schemas, credential **key names only**, endpoint/callback URLs, `lint_warnings`,
and redacted logs.

### Connect

```bash
# none
curl -sS -X POST -H "Authorization: Bearer $MCP_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"mode":"none","credentials":{}}' \
  "$BASE_URL/api/plugins/my-plugin/connect"

# api_key
curl -sS -X POST -H "Authorization: Bearer $MCP_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"mode":"api_key","credentials":{"api_key":"sk-..."}}' \
  "$BASE_URL/api/plugins/my-plugin/connect"

# oauth (client_id/secret optional if already stored)
curl -sS -X POST -H "Authorization: Bearer $MCP_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"mode":"oauth","credentials":{"client_id":"...","client_secret":"..."}}' \
  "$BASE_URL/api/plugins/my-plugin/connect"
```

For OAuth, the response is `oauth_required` plus `redirect_url`; open it in a
browser to complete sign-in.

Other lifecycle calls:

```bash
POST   /api/plugins/{slug}/disconnect
POST   /api/plugins/{slug}/reload
DELETE /api/plugins/{slug}
```

### Call over MCP

The server is stateless streamable HTTP at `{BASE_URL}/mcp/{slug}/` (both
trailing-slash forms work). Authentication is the owner bearer token only; a
dashboard cookie is rejected. Use an MCP client (it performs `initialize`), for
example the Python client used by this repo's tests:

```python
import asyncio

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


async def main() -> None:
    url = f"{BASE_URL}/mcp/my-plugin/"
    headers = {"Authorization": f"Bearer {MCP_SECRET}"}
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print([tool.name for tool in tools.tools])
            result = await session.call_tool("echo", {"text": "hello"})
            print(result.structuredContent)


asyncio.run(main())
```

Raw HTTP clients must send `Accept: application/json, text/event-stream` and
follow the MCP streamable-HTTP protocol (including `initialize`). Behind an
HTTPS reverse proxy, disable buffering for `/mcp` streams.

### Dashboard

`/` serves the dashboard after owner login. The plugin grid imports/replaces
ZIPs; the detail dialog shows URLs (with copy buttons), tools/schemas,
credential key names, warnings, logs, and connect/disconnect/reload/remove
actions. Backups under Settings contain **plaintext credentials**.

---

## 12. Testing an extension

Tests import your plugin module **directly** from source (not through the host)
and drive it with an in-memory `Storage` implementation. This is the pattern in
`tests/unit/test_apikey_demo.py`, `test_oauth_demo.py`, and `test_gmail_demo.py`.

### Test harness template

Create `tests/unit/test_my_plugin.py`:

```python
"""Unit tests for the my-plugin example."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

from mcp_plugin_sdk import PluginContext

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "my-plugin"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"


class MemoryStorage:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.ttls: dict[str, int | None] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.values[key] = value
        self.ttls[key] = ttl

    def delete(self, key: str) -> bool:
        self.ttls.pop(key, None)
        if key in self.values:
            del self.values[key]
            return True
        return False

    def list_keys(self, prefix: str = "") -> list[str]:
        return sorted(key for key in self.values if key.startswith(prefix))


@pytest.fixture(scope="module")
def example() -> Any:
    spec = importlib.util.spec_from_file_location("my_plugin_under_test", PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


@pytest.fixture
def plugin(example: Any) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="my-plugin",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/my-plugin/oauth/callback",
    )
    return example.MyPlugin(ctx), storage, secrets, logs
```

Use a `FakeResponse` with `status_code` and `json()` and monkeypatch your single
HTTP helper. Never hit the real network in unit tests.

### Minimum test cases

1. **Manifest**: parse `manifest.json` with
   `custom_mcp.plugins.manifest.parse_manifest`; assert slug/version/entry/auth
   modes. This catches typos before packaging.
2. **Load**: construct the plugin; assert `auth_methods()` matches the manifest.
3. **Tool listing**: names are unique, match the regex, every schema has
   `type: object`, and `Draft202012Validator.check_schema` passes.
4. **Every tool**: one success case and each documented failure branch.
5. **Schema boundaries**: missing required arg, wrong type, out-of-range number,
   extra property (with `additionalProperties: false`).
6. **Dynamic tools**: credential-gated tools appear only when the credential is
   present.
7. **API-key hooks**: `on_api_key_set` sees `core.api_key` already stored.
8. **OAuth flow**: against `tests/oauth_provider.py` (`MockOAuthProvider`), verify
   the authorize URL carries S256 PKCE, the verifier is stored with TTL 600, the
   exchange stores tokens in secrets, the verifier is deleted, and `refresh()`
   rotates tokens. Point your module's endpoint env vars at
   `provider.base_url`.
9. **Lifecycle**: `connect()`/`ping()` status matrix; `refresh()` maps
   `400/401/403` → `auth_expired`, network/`5xx` → `error`.
10. **No leakage**: scan every tool result, description, schema, data value, and
    captured log line for the test credential; assert absent.
11. **Timeouts**: assert your HTTP helper is called with a finite `timeout`.
12. **Destructive tools**: assert the description contains `DESTRUCTIVE`.

### Run the checks

```bash
uv run pytest -q tests/unit/test_my_plugin.py
uv run pytest -q                 # full suite
uv run ruff check .              # includes plugin_examples and tests
uv run mypy                      # runs strict mypy over src and tests
```

`mypy` is configured for `src` and `tests`; a plugin under `plugin_examples/`
is exercised through its test module. Add type annotations anyway — the test
fixtures use `Any` deliberately, but your plugin functions should be typed.

For a full OAuth integration run:

```bash
uv run pytest -q tests/integration/test_oauth.py
uv run pytest -q tests/integration/test_mcp_wire.py
uv run pytest -q tests/integration/test_connect.py
```

These drive the real app, host, loader, router, callback route, health scheduler,
and loopback OAuth provider with fake Redis.

---

## 13. Annotated starter plugin

This compiles as-is; replace the tool and upstream logic.

```python
"""My plugin: a Custom MCP extension (auth mode: none)."""

from __future__ import annotations

import threading
from typing import Any

from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    PluginContext,
    Status,
    Tool,
    ToolResult,
)

CALL_COUNT_KEY = "call_count"


def _echo_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Text to echo back."},
        },
        "required": ["text"],
        "additionalProperties": False,
    }


class MyPlugin(MCPPlugin):
    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._lock = threading.Lock()

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.NONE]

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name="echo",
                description="Return the supplied text unchanged.",
                input_schema=_echo_schema(),
            )
        ]

    def connect(self) -> ConnectResult:
        return ConnectResult(status=Status.CONNECTED)

    def ping(self) -> Status:
        return Status.CONNECTED

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if name != "echo":
            return ToolResult.failure("not_found", f"Unknown tool: {name}")
        text = args.get("text")
        if not isinstance(text, str):
            return ToolResult.failure(
                "invalid_arguments", "The 'text' argument must be a string."
            )
        with self._lock:
            count = int(self.ctx.storage.get(CALL_COUNT_KEY, 0))
            self.ctx.storage.set(CALL_COUNT_KEY, count + 1)
        return ToolResult.success({"text": text, "call_count": count + 1})
```

Manifest for it:

```json
{
  "name": "my-plugin",
  "display_name": "My Plugin",
  "description": "Echo text and count calls.",
  "version": "1.0.0",
  "entry": "plugin:MyPlugin",
  "auth_modes": ["none"],
  "min_core_version": "0.1.0"
}
```

For an `api_key` or `oauth` implementation, start from
`plugin_examples/apikey_demo/plugin.py` or
`plugin_examples/oauth_demo/plugin.py` respectively. `plugin_examples/gmail/`
is the most complete real-world OAuth connector.

---

## 14. Authoring workflow

1. **Pick the slug and auth mode.** Slug is permanent identity; changing it
   creates a new plugin. Prefer `api_key`/`oauth` if the upstream requires
   credentials.
2. **Read the closest example.** `hello` for pure logic, `apikey_demo` for
   credential gating, `oauth_demo` for the full PKCE flow, `gmail` for a real
   provider with destructive actions.
3. **Create `plugin_examples/<slug>/`** with `manifest.json`, `plugin.py`, and
   `README.md`.
4. **Write the manifest.** Validate constraints mentally: lowercase hyphenated
   slug, strict semver, `plugin:Class`, exact auth modes.
5. **Implement the five required methods.** Keep `list_tools()` fast and
   credential-agnostic. Implement `connect()`/`ping()` status mapping before
   adding tools.
6. **Add tools.** One fresh schema per tool; validate arguments defensively;
   return structured failures; never echo credentials.
7. **Route HTTP through one helper.** Set finite timeouts; add env overrides for
   endpoints; map `401/403`, `404`, `429`, `5xx`, and network errors.
8. **Add optional hooks.** `on_api_key_set`, `on_oauth_credentials_set`,
   `get_oauth_sign_in_url`, `on_oauth_result`, `refresh`, `on_restore`,
   `on_disconnect`, `shutdown` as applicable.
9. **Write unit tests** from the template above; cover success, errors, hooks,
   lifecycle, and leakage.
10. **Build the ZIP** with the stdlib script.
11. **Import** with `mode=reject`; inspect the detail and logs until
    `load_state: loaded` and the expected tools appear.
12. **Connect** and exercise a real `tools/call` through an MCP client.
13. **Document** tools, arguments, auth, stored keys, env overrides, and
    destructive behavior in the plugin README.
14. **Run** `pytest`, `ruff`, and `mypy` before committing.

---

## 15. Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `422 invalid_plugin: invalid slug ...` | Underscore/uppercase in `name` | Use `^[a-z0-9][a-z0-9-]{0,39}$`. |
| `422 invalid_plugin: invalid version ...` | Leading zero or two-part version | Use `MAJOR.MINOR.PATCH`. |
| `422 invalid_plugin: invalid entry ...` | Missing `module:Class` or keyword segment | Use `plugin:Class`. |
| `422 invalid_plugin: package is missing manifest.json` | Manifest nested deeper than one directory | Put it at root or in exactly one top-level dir. |
| `409 plugin_exists` | Slug already installed with `mode=reject` | Re-import with `mode=replace`. |
| `load_failed` with `Plugin auth modes do not match the manifest.` | `auth_methods()` and `auth_modes` differ | Make the sets identical. |
| `load_failed` with `The manifest entry is not an MCPPlugin subclass.` | Wrong class, wrong module, or class not exported | Fix `entry`; ensure the class subclasses `MCPPlugin`. |
| `load_failed` with an import error | A dependency is not installed or a local module is missing | Use stdlib/`requests`/SDK; include every local file in the ZIP. |
| Tools missing after load | `list_tools()` raised, or tools were dropped by redaction | Check logs and `lint_warnings`; remove secrets from names/schemas. |
| Tool call returns `[not_connected] ...` | Status is `not_connected` | Connect the plugin (or make a `none` plugin auto-connect). |
| Tool call returns `[invalid_arguments] ...` | Schema validation failed | Fix the caller args or the schema. Remember the plugin never ran. |
| Tool call returns `[timeout] ...` | Call exceeded the host timeout | Add/repair HTTP timeouts; make the call cheaper. |
| Tool call returns `[plugin_overloaded] ...` | Too many leaked/saturated workers | Reduce blocking; avoid `timeout=None`; wait for leaks to finish. |
| Tool call returns `[exception] Plugin raised an exception.` | Your code raised | Check logs (safe text is generic); reproduce in a unit test. |
| OAuth connect returns `422 invalid_request` | No `client_id` supplied and none stored | Supply a client id once. |
| OAuth redirect is replaced by `status = error` | URL was not absolute `http(s)` or contained a stored secret | Build a clean URL with `urlencode`; never embed credentials. |
| OAuth callback always `?oauth=failed` | Missing/forged/expired/replayed/slug-mismatched state, or provider error | Restart connect; use `ctx.callback_url` exactly; do not invent state. |
| OAuth connects but tools stay minimal | Access token not stored, or `list_tools()` failed | Store tokens in `ctx.secrets`; keep `list_tools()` non-raising. |
| Tokens disappear after disconnect | By design: disconnect wipes derived secrets (OAuth client id/secret are kept for reuse) | Sign in again; data and OAuth app credentials persist, derived tokens do not. |
| Aided values survive in logs | Redaction only covers current/retained secrets ≥ 6 chars | Never log credentials; remove the log line. |
| `PermissionError` writing a key | Attempted to write `core.*` | Only the core writes reserved keys; read them instead. |
| `InvalidValueError` / storage failure | Non-JSON value or > 1 MiB | Store JSON-serializable, smaller values. |
| Reload does not pick up edits | Reload re-extracts the stored ZIP | Build a new ZIP and import with `mode=replace`. |
| Health never recovers from `error` | Only `connected`/`auth_expired` are probed | Connect manually; consider returning `auth_expired` when refreshable. |

---

## 16. Quick reference card

```text
Slug:        ^[a-z0-9][a-z0-9-]{0,39}$
Version:     ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$
Entry:       module:ClassName (identifiers, no keywords)
Auth modes:  none | api_key | oauth  (none is exclusive)
Tool name:   ^[a-zA-Z0-9_-]{1,64}$ (unique per plugin)
Schema:      {"type":"object", ...}, Draft 2020-12, preserved verbatim
Storage key: ^[A-Za-z0-9_.:-]{1,128}$
Value:       strict JSON, ≤ 1 MiB
Log levels:  debug | info | warning | error
Max logs:    200 newest per plugin
ZIP:         ≤ 20 MiB compressed (default), ≤ 5x uncompressed, ≤ 2000 entries
Endpoint:    {BASE_URL}/mcp/{slug}/
Callback:    {BASE_URL}/mcp/{slug}/oauth/callback
Auth:        Authorization: Bearer <MCP_SECRET>  (MCP only; cookie rejected)
Detail:      GET /api/plugins/{slug}
Logs:        GET /api/plugins/{slug}/logs?limit=N
Import:      POST /api/plugins/import  (multipart file, mode=reject|replace)
```

Default limits and timeouts (`src/custom_mcp/config.py`):

| Setting | Default |
| --- | --- |
| `PLUGIN_CALL_TIMEOUT_SECONDS` | 15 |
| `TOOL_TIMEOUT_SECONDS` | 30 |
| `PING_INTERVAL_SECONDS` | 60 |
| `PING_TIMEOUT_SECONDS` | 10 |
| `PING_FAIL_THRESHOLD` | 3 |
| `WORKER_THREADS` | 16 |
| `PER_PLUGIN_CONCURRENCY` | 4 |
| `MAX_PLUGIN_ZIP_MB` | 20 |
| `MAX_BACKUP_MB` | 200 |

When in doubt, copy the closest working example, keep the change small, and run
the same checks the repository runs: `pytest`, `ruff check .`, and `mypy`.
