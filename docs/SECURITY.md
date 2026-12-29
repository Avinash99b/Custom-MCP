# Security model and checklist

Custom MCP exposes hot-swappable ZIP plugins as streamable-HTTP MCP endpoints
behind separate MCP bearer (`MCP_SECRET`) and dashboard login (`DASHBOARD_PASS`)
secrets. This document maps implemented security controls
to source and tests, and lists accepted limitations.

## Trust model in one paragraph

There is exactly one authenticated owner and one supported running instance.
Plugins are **trusted in-process Python code**: same process, same OS
permissions, same event loop/worker pool as the core. The packaging and storage
layers protect the *core's* state and filesystem from malformed packages, and
per-account context/secrets prevent accidental cross-account leakage in
well-behaved plugins, but they do not sandbox a malicious plugin. Never install
a plugin you do not trust. The master key is read once at startup and deleted
from `os.environ`; plugins can still read other environment variables and
process memory.

## Control checklist

| # | Control | Implemented in | Tested in |
|---|---------|----------------|-----------|
| 1 | Public-route allowlist (only `/healthz`, `/login`, `/static/*`, public OAuth callback) | `auth/middleware.py`, `main.py` | `tests/unit/test_public_paths.py`, `tests/integration/test_app.py` |
| 2 | Bearer-only MCP (session cookie never authenticates MCP) | `auth/middleware.py` | `tests/integration/test_app.py` |
| 3 | Cookie CSRF Origin/Referer matching | `auth/middleware.py` | `tests/unit/test_origin.py`, `tests/integration/test_app.py` |
| 4 | Constant-time comparison with separate `MCP_SECRET` (bearer) and `DASHBOARD_PASS` (login) | `auth/secret.py`, `config.py` | `tests/unit/test_secret.py`, `tests/unit/test_config.py` |
| 5 | Login rate limiting (per peer IP) | `auth/ratelimit.py`, `api/auth.py` | `tests/unit/test_ratelimit.py`, `tests/integration/test_app.py` |
| 6 | Hardened session cookie; sessions stored server-side in SQLite with TTL | `auth/sessions.py`, `storage/state.py` | `tests/unit/test_sessions.py`, `tests/integration/test_app.py` |
| 7 | Security headers and `no-store` on API/MCP/health | `api/errors.py`, `auth/middleware.py` | `tests/integration/test_app.py` |
| 8 | Secret redaction in logs, descriptions, errors and OAuth URLs across **all accounts** | `plugins/logs.py`, `plugins/manager.py`, `mcp/adapter.py`, `storage/state.py` | `tests/unit/test_plugin_logs.py`, containment suites, `tests/integration/test_multi_account.py` |
| 9 | ZIP validation before writing; traversal/symlink/zip-bomb rejection | `plugins/packaging.py` | `tests/unit/test_packaging*.py`, `tests/security_cases` |
| 10 | Scoped storage per plugin and active account; reserved `core.*` write guard; 1 MiB JSON limit | `storage/manager.py`, `storage/state.py`, `accounts.py` | `tests/unit/test_storage.py`, `tests/integration/test_multi_account.py` |
| 11 | Sealed retired generations contain leaked worker writes/logs | `plugins/seal.py`, `storage/manager.py`, `plugins/manager.py` | `tests/integration/test_phase4_containment*.py` |
| 12 | Single-use, slug/account-bound OAuth state (`getdel`, 600 s TTL); PKCE verifier redacted | `plugins/manager.py`, `storage/state.py`, `api/oauth.py` | `tests/unit/test_oauth_backend.py`, `tests/integration/test_oauth.py`, `tests/integration/test_multi_account.py` |
| 13 | AES-GCM encryption at rest with fresh nonce and slug/account/key AAD; master key from `CREDENTIALS_MASTER_KEY`, deleted from environment at startup | `crypto.py`, `storage/state.py`, `main.py`, `config.py` | `tests/unit/test_state_store.py`, `tests/unit/test_config.py` |
| 14 | Wrong/missing master key fails startup before serving; undecryptable rows fail startup | `config.py`, `crypto.py`, `storage/state.py`, `main.py` | `tests/unit/test_state_store.py`, `tests/unit/test_config.py` |
| 15 | Per-call account context via `contextvars`, copied into plugin workers; never on plugin/global | `accounts.py`, `plugins/host.py`, `storage/manager.py` | `tests/integration/test_multi_account.py` |
| 16 | New backup secrets stay encrypted with encrypted check value; wrong key fails before changes; legacy v1 accepted into default | `backup.py`, `storage/state.py` | `tests/integration/test_multi_account.py`, `tests/unit/test_backup.py`, `tests/integration/test_backup_restore.py` |
| 17 | Single instance/one worker/data-directory writability enforced at startup | `main.py`, `storage/state.py` | `tests/unit/test_state_store.py`, `tests/deployment/test_artifacts.py` |
| 18 | Resource degradation (tool queue busy, script limits, idle unload, memory soft guard) | `plugins/host.py`, `mcp/scripting.py`, `plugins/manager.py`, `resources.py` | `tests/integration/test_resource_limits.py`, `tests/unit/test_host.py`, `tests/mcp/test_scripting.py` |
| 19 | Plugin trust boundary (trusted code can read environment/process) | Architectural: `ARCHITECTURE.md`, `SDK_CONTRACT.md` | **Not testable** — documented limitation |

## Key details

- **Credential encryption.** Every secret in `ctx.secrets`/`core.*` is stored
  only as AES-256-GCM ciphertext (`crypto.py`) with a fresh 96-bit nonce per
  write; associated data binds plugin slug, account id and key name. The key is
  a 32-byte key from `CREDENTIALS_MASTER_KEY`; no default/development key exists
  in code, nothing is auto-generated and the key is never stored under
  `DATA_DIR`. `create_app` reads it and pops it from `os.environ` before plugins
  load. Startup verifies every stored credential decrypts; missing key or any
  decryption failure aborts startup. Decrypted values are cached in memory for at
  most 30 seconds and invalidated on writes/deletes/account changes.
- **No plaintext credentials in files/APIs/logs.** State is encrypted at rest;
  new backups carry ciphertext plus encrypted check value; API responses expose
  key names only; plugin logs/descriptions/errors redact secrets from all
  accounts; OAuth redirect URLs are checked against all secret encodings.
- **Accounts and context.** Account ids match `^[a-z0-9][a-z0-9-]{0,39}$` and
  are unique per plugin; existing credentials belong to `default`. The active
  account is a `contextvars.ContextVar` set per call and copied into worker
  threads; storage/secrets resolve to it. `ctx.account_id` exposes the id; SDK
  contract forbids caching account-specific tokens/clients/results on `self` or
  globals. Lifecycle/OAuth hooks run inside one account context. Deleting an
  account removes its secrets, data, status and pending OAuth state.
- **OAuth per account.** Redirect URI stays `/mcp/{slug}/oauth/callback`. The
  server-side state row stores `{slug, account_id, created_at}` with EX600 and
  is consumed atomically (`getdel`), single-use. Mismatched slug/account fails
  without mutation. Refresh rotation writes the new refresh token before the new
  access token.
- **SQLite storage.** One `DATA_DIR/state.db` WAL database with
  `synchronous=FULL`, serialized through one writer connection; database work is
  off the event loop. TTL rows expire on read and via periodic cleanup. Logs cap
  200 rows/plugin; saved results cap per value and total `RESULT_TOTAL_MAX_MB`
  (default 500 MB).
- **Single instance.** Startup fails if >1 uvicorn worker is configured
  (`--workers`, `--workers=N`, `WEB_CONCURRENCY`, `UVICORN_WORKERS`) or another
  process holds `DATA_DIR/instance.lock`; startup also fails if `DATA_DIR` is not
  writable. `docker-compose.yml` defines only the app service with 512 MB/0.2
  CPU limits and no Redis.
- **Resource degradation.** Defaults: `PLUGIN_IDLE_SECONDS=300`,
  `MAX_TOOL_CALLS=2`, `TOOL_QUEUE_MAX=8`, `TOOL_QUEUE_WAIT_SECONDS=10`,
  `SCRIPT_MAX_CONCURRENT=1`, `SCRIPT_MEMORY_MB=32`, `MEMORY_SOFT_LIMIT_MB` 80%
  of cgroup limit or 400. Listing/search use cached schemas; plugins load on
  first use; idle unload never touches in-flight calls and logs memory before/
  after. Above the memory limit the app unloads idle plugins, refuses new
  scripts, then returns retryable busy errors for new calls. Script calls belong
  to the script slot, bypass the global tool queue, and run at most 2 in
  parallel.
- **Backups and upgrade.** New backups are v2 with accounts and encrypted
  secrets/check value; restore decrypts check and secrets in validation before
  writing anything. Legacy v1 plaintext backups remain importable into
  `default`. There is no Redis migration tool: download a backup on the old
  version, upgrade, restore. Losing the master key loses every credential.

## Accepted limitations

- **Plugins are trusted in-process code.** No sandbox, filesystem jail or
  per-plugin OS isolation. A plugin can read most of `os.environ` (the master
  key was removed), import modules, use network/filesystem as the runtime user,
  and inspect in-process memory. There is no multi-tenancy.
- **Single instance only.** Multiple replicas/workers are rejected. The login
  rate limiter and plugin runtime registry are process-local.
- **The application does not terminate TLS.** HTTPS is required outside local
  use; set `BASE_URL` to the HTTPS origin.
- **Plugins cannot be killed.** The host bounds calls with timeouts/semaphores
  and tracks leaked workers; a hung thread keeps running. Plugin authors must
  set HTTP client timeouts.
- **Backup sensitivity.** New backups encrypt secret values, but account labels/
  notes and plugin data are plaintext JSON; legacy backups are fully plaintext.
  Store backups encrypted.
