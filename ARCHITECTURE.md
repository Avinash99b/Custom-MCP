# Custom MCP implementation contract

This repository implements the owner's supplied Architecture & Build
Specification. This file summarizes the cross-phase contracts so work does not
accidentally diverge. Where earlier revisions described Redis or one credential
per plugin, the multi-account SQLite design below overrides them.

## Scope and boundaries

Single owner, single instance, trusted in-process synchronous Python plugins.
Python 3.11+, Starlette/Uvicorn, exactly pinned FastMCP, `requests`,
`jsonschema`, `python-multipart`, `cryptography`. Dashboard is static
HTML/vanilla JavaScript/CSS with no Node/build step. Never sandbox or introduce
multi-tenancy as part of the MVP.

One app process runs in one container with one uvicorn worker. Startup fails if
more than one worker is configured or another process holds the exclusive lock
file `DATA_DIR/instance.lock`. Everything persistent lives under `DATA_DIR`
(6 GB block disk mounted by the operator); startup fails if `DATA_DIR` is not
writable. SQLite `DATA_DIR/state.db` (WAL, `synchronous=FULL`) is the single
state database; plugin ZIPs, extracted code and scratch remain files. Database
work stays off the event loop and writes serialize through one writer.

Credentials are encrypted with AES-256-GCM before reaching SQLite using a fresh
nonce per write and associated data binding plugin slug, account id and key
name. The master key comes only from `CREDENTIALS_MASTER_KEY`, is read once at
startup and removed from `os.environ`; missing keys or unreadable existing rows
fail startup. There is no default key. Plugins are trusted in-process code and
can still read the remaining environment; this is not a sandbox.

Packages are independent ZIPs exposing one stateless streamable-HTTP MCP server
per slug at `/mcp/{slug}/`; both trailing-slash forms work. Tools remain listed
for cached/loaded plugins even when disconnected. Calls while disconnected
return:

```text
[not_connected] Plugin '{slug}' is not connected. Reconnect it in the dashboard.
```

Authentication is exclusively in `auth/`, through a swappable `Authenticator`
ABC and pure ASGI middleware. Other handlers read `request.state.principal`.
Only healthz, login, static assets, and slug-bound OAuth callbacks are public.
MCP uses owner bearer; dashboard uses SQLite sessions; cookie unsafe requests
require a matching Origin or Referer. Secret comparison uses
`hmac.compare_digest` on bytes. No credentials in browser persistence, API JSON,
logs or unencrypted files.

## SDK and accounts

Top-level dependency-free `mcp_plugin_sdk` exports `MCPPlugin`, `PluginContext`,
`Storage`, `AuthMode`, `Status`, `Tool`, `ConnectResult`, `ToolError`, `ToolResult`.
Auth modes: `none`, `api_key`, `oauth`. Connection statuses: `connected`,
`not_connected`, `oauth_required`, `auth_expired`, `error` (transient).
`PluginContext` also exposes a read-only `account_id` property resolving the
active account for the current call.

Each plugin has one instance and one or more accounts. Account ids match
`^[a-z0-9][a-z0-9-]{0,39}$` and are unique within a plugin; each has a label,
note, auth mode and per-account status/health. Credentials that existed before
multi-account support belong to `default`. The active account is a per-call
`contextvars` value carried into plugin worker threads, never stored on the
plugin object or in a module global. `ctx.secrets` and `ctx.storage` resolve the
plugin and active account. Lifecycle hooks (`connect`, `ping`, `refresh`,
`on_disconnect`, OAuth hooks) run in one account's context. Error and log
redaction covers secret values from all accounts. Plugins that cache values on
`self` must key them by `ctx.account_id` or avoid caching.

The core injects an account argument into every exposed tool schema. It is
named `account`, or `mcp_account` when the tool already declares `account`; the
plugin's own arguments are never overwritten. With one account it is optional;
with several it is required. Missing/unknown values return structured errors
listing valid ids. With several accounts the tool description lists each id,
label and note and listings refresh when accounts change. The injected argument
is removed before validating against the original schema and calling the
plugin. This applies to `/mcp/{slug}/`, `call_tool`, `search_tool` and `callTool`
inside `run_script`.

## Storage and encryption

SQLite schema stores core key-value namespaces (logs lists, OAuth state with
600 s TTL, sessions with configured TTL, result handles with TTL, installed
plugins set and commit receipts), structured plugin data and encrypted secrets
per `(slug, account_id, key)`, and account metadata/health. Expired rows are
removed on read and by a periodic cleanup task. Log rows are capped at 200 per
plugin; stored results are capped per value at `RESULT_MAX_KB` and in total at
`RESULT_TOTAL_MAX_MB` (default 500 MB). Large artifacts stay as files under
`DATA_DIR`.

Storage keys match `[A-Za-z0-9_.:-]{1,128}`, serialized JSON values <=1 MiB.
Plugin code can read, not set/delete, keys starting `core.`. Core credentials are
`core.api_key`, `core.oauth_client_id`, optional `core.oauth_client_secret`;
write before calling credential hooks. Plugin tokens use nonreserved names.
Decrypted secrets are cached in memory for at most 30 seconds and invalidated on
writes/deletes/account changes. OAuth refresh writes the rotated refresh token
before the new access token. Candidate replacement commits apply their delta in
one SQLite transaction, rolling back atomically on failure, with transient
idempotent commit receipts.

## Packages and runtime

Manifest: slug `name` matching `[a-z0-9][a-z0-9-]{0,39}`, display_name defaults
name, description defaults empty, semantic MAJOR.MINOR.PATCH version, dotted
`module:ClassName` entry, nonempty auth_modes subset; none cannot coexist with
others. Optional min_core_version must not exceed installed core version.

ZIP validation is unchanged: bounded entries/sizes/ratios, no traversal,
symlinks or special files; extraction stays under owned scratch. AST import lint
only warns. Plugins load into isolated `mcp_plugin_{slug}` packages. The host
mediates every hook in a shared executor with per-plugin semaphore, timeouts,
normalized exceptions and malformed-return checks; leaked workers count against
per-plugin concurrency.

Runtime caches redacted tool schemas in the state database. Startup discovers
packages, extracts them and creates cached-tool runtimes without importing
plugin code; listing and search use cached schemas. Code loads on first use (a
tool call, connect, or explicit ensure) and can be unloaded after
`PLUGIN_IDLE_SECONDS` (default 300) while preserving cached schemas and never
unloading a runtime with an in-flight call or leaked worker. Unload memory
delta is logged.

Global tool admission allows `MAX_TOOL_CALLS=2` running and `TOOL_QUEUE_MAX=8`
waiting for `TOOL_QUEUE_WAIT_SECONDS=10`, then returns a retryable `busy` error.
Calls made by a running script belong to the script slot, bypass the global
queue, and are limited to two in parallel. Scripts default to
`SCRIPT_MAX_CONCURRENT=1` and `SCRIPT_MEMORY_MB=32`. A cgroup/RSS memory soft
limit (`MEMORY_SOFT_LIMIT_MB`, default 80% of container limit or 400) first
unloads idle plugins, then refuses new scripts, then returns busy for new calls.

Install reject mode conflicts 409. Replace retains old files/state, unloads old,
loads new, rolls back on load failure, preserves per-account credentials/data/
auth modes on success, and reconnects. Reload re-extracts stored package; remove
shuts down (not on_disconnect) and deletes plugin code/state/logs/accounts.
Disconnect acts on one account (default endpoints act on `default`): calls
`on_disconnect`, wipes that account's session secrets (preserving
`core.oauth_client_id`/`core.oauth_client_secret`), sets account status
`not_connected` and auth_mode null. Deleting an account removes its secrets,
data, status and pending OAuth state.

## REST and UI

All `/api/*` have Cache-Control:no-store. JSON errors:
`{"error":{"code":"snake_case","message":"safe human description"}}`.
Unhandled exceptions -> generic500 internal_error.

Routes include plugin list/detail/logs/import/delete/connect/disconnect/reload,
account list/create/update/delete/connect/disconnect/ping, multiplex toggle,
backup/restore, public OAuth callback, login/logout/session, dashboard/static/
healthz. Details expose manifest, load/status/auth info, cached tools/schemas,
accounts with labels, notes, status and credential **key names only** (never
values), endpoint/callback URLs, warnings and last 50 redacted logs.

Static SPA uses textContent/DOM APIs, never innerHTML with server data. CSP:
default-src 'self'; frame-ancestors 'none', nosniff. Detail dialog lists accounts
with label, note, status and key names and supports add/edit/connect/disconnect/
delete. Connect/disconnect retain mode-aware forms and OAuth redirects.

## Health and OAuth per account

A slow jittered timer (default `PING_INTERVAL_SECONDS=900`) checks one account
at a time with `PING_TIMEOUT_SECONDS`; checks are also available on demand.
Status, failure counters, last ping time and last error are per account, so a
failure on one account never changes another. CONNECTED resets counters/error;
ERROR/timeout/exception transient increments transient count only;
NOT_CONNECTED is hard; AUTH_EXPIRED refreshes under the account context/lock;
at `PING_FAIL_THRESHOLD` hard failures set per-account status.

OAuth redirect URI remains `/mcp/{slug}/oauth/callback`; account id lives only
in the server-side single-use state row `{slug, account_id, created_at}` with
600 s TTL. Callback consumes state atomically (`getdel`), verifies slug/account,
runs `on_oauth_result` in that account's context and redirects only to
`/#/plugins/{slug}?oauth=success|failed`. PKCE verifier remains in account data
`pkce:{state}` TTL600 and is redacted. Derived tokens live in account secrets.
Disconnect preserves OAuth app credentials for one-click Sign In.

## Backup and restore

New backups are format version 2 ZIPs built via SpooledTemporaryFile and
streamed. `backup.json` records `format_version: 2`, `encrypted: true`, an
AES-GCM encrypted `check_value`, and per-plugin account metadata. Secrets are
exported as base64 ciphertext (already encrypted with the master key); data is
plaintext JSON. Restore validates the whole archive, decrypts the check value
and every secret envelope before changing anything; a wrong key returns 422 and
modifies nothing. Restoring creates/replaces accounts, data, secrets (raw
ciphertext verified with the same key), statuses, runs `on_restore`, and
reconnects each account with its stored auth mode. Legacy version 1
plaintext archives are still accepted and their credentials are restored into
the `default` account. Losing `CREDENTIALS_MASTER_KEY` loses every credential;
keep an offline copy outside the disk.

## MCP multiplexer

Root multiplexer at `/mcp` (and `/mcp/`) exposes `search_tool`, `call_tool` and
`run_script`. Search reads cached/mounted tool schemas without loading plugin
code. `call_tool` resolves qualified or unique bare names, expands result
`$ref`s, injects/resolves the account argument, validates against the original
plugin schema, enforces connection status for that account and dispatches via
the host under the account context. `run_script` runs QuickJS per run on its own
thread with loops/await/Promise.all, `callTool`, `saveResult`, `getResult` and
`console.log`; saved results live in SQLite with TTL and global size cap.
Per-plugin `multiplex_enabled` opt-out remains stored in plugin meta and
preserved across lifecycle changes.
