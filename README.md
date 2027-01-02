# Custom MCP

Custom MCP gateway.

The project foundation (configuration, authentication, SQLite state storage and
tests), the plugin SDK/packaging/registry, the off-event-loop lifecycle host,
the streamable-HTTP MCP adapter and dynamic router, API-key/OAuth connect,
multi-account support, the static dashboard, portable backup/restore, resource
limits and lazy plugin loading are complete:

- `POST /api/plugins/import` (multipart, `mode=reject|replace`) validates,
  stores and loads the package. A valid but unrunnable package is still
  accepted (201) and surfaced as `load_failed`.
- `GET /api/plugins` and `GET /api/plugins/{slug}` expose `load_state`
  (`unloaded`/`loading`/`loaded`/`load_failed`/`unloading`), redacted errors,
  cached tool schemas, accounts with label/note/status and credential key names
  only.
- `GET /api/plugins/{slug}/logs?limit=N` returns the newest redacted log entries
  (default 50, clamped to 200).
- `POST /api/plugins/{slug}/connect` and `/disconnect` act on the `default`
  account. Account endpoints under `/api/plugins/{slug}/accounts` create, list,
  update, delete, connect, disconnect and ping accounts (`id`, `label`, `note`).
- `POST /api/plugins/{slug}/reload` re-extracts the stored package, unloads the
  old runtime and loads a fresh generation.
- `DELETE /api/plugins/{slug}` shuts the plugin down (never `on_disconnect`) and
  removes only that plugin's code/state/logs.
- Each loaded plugin is exposed as a stateless streamable-HTTP MCP server at
  `/mcp/{slug}/` (both trailing-slash forms) using the owner bearer token.
- A root **multiplexer** MCP server at `/mcp` (and `/mcp/`) exposes three
  meta-tools: `search_tool` (loose, paginated discovery across every plugin's
  tools), `call_tool` (dispatch by qualified `<slug>.<tool>` name, with optional
  `save: true` result handles and `$ref` argument expansion), and `run_script`
  (JavaScript/QuickJS tool chaining with loops, conditions and `Promise.all`).
  Each plugin can be opted out of the multiplexed channel without affecting its
  own endpoint; see [MCP multiplexer](ARCHITECTURE.md#mcp-multiplexer).

## JavaScript tool chaining (`run_script`)

`run_script({script, save=false})` executes the script body inside an async
function with top-level `await` and `return`:

```js
const found = await callTool("github.search_issues", {query: "bug"});
const ids = found.items.map(item => item.id);
const details = await Promise.all(
  ids.slice(0, 3).map(id => callTool("github.get_issue", {id}))
);
console.log("checked", details.length);
return details.map(d => ({id: d.id, title: d.title}));
```

- `await callTool("slug.tool", args)` returns the result object; a failed call
  throws an `Error` with `code`, `message` and `retryable`.
- `await saveResult(value)` stores any JSON value and returns a `res_...` id;
  `await getResult(id)` returns it (throws `not_found` if missing or expired).
- `console.log(...)` output is returned in `logs` (capped).
- Success returns `{value, logs, calls}`; `save: true` replaces `value` with
  `result_id` and a truncated `preview`.
- Failures return an MCP tool error with the message, script line if available,
  logs and the list of calls already completed (`{name, ok}`). They are never
  retried automatically.

Saved results live in SQLite (`core:result:{id}`) with a TTL and a global size
cap (`RESULT_TOTAL_MAX_MB=500`). `call_tool` accepts `save: true` and expands
`{"$ref": "res_x.items.0.id"}` values before schema validation. Limits
(environment variables, defaults): `SCRIPT_TIMEOUT_SECONDS=60` (whole run),
`SCRIPT_CPU_SECONDS=5`, `SCRIPT_MEMORY_MB=32`, `SCRIPT_MAX_CALLS=100`,
`SCRIPT_MAX_CONCURRENT=1`, `RESULT_TTL_SECONDS=3600`, `RESULT_MAX_KB=1024`.
- `GET /api/backup` streams a portable backup ZIP (optionally filtered with
  `?plugins=a,b`) and `POST /api/restore` imports one (multipart `file`,
  `mode=skip|replace`, optional `slugs=a,b`); see
  [Backup and restore](#backup-and-restore).

Auto-connect policy: `none`-auth plugins connect on install and startup, and a
previously selected stored auth mode reconnects on startup using already-stored
credentials. Connect failures keep the plugin `loaded` with a connection
`status` of `error`; they never mark it `load_failed`. An `oauth` plugin reports
`oauth_required` until its single-use callback completes the sign-in (see
[OAuth](#oauth)).

## Health checks and connection state

Status, failure counters and last-ping time are **per account**. A slow jittered
background timer (default `PING_INTERVAL_SECONDS=900`) checks one account at a
time with a timeout; on-demand checks are also exposed
(`POST /api/plugins/{slug}/accounts/{account}/ping`). A failure on one account
never changes another. Each ping (and each `auth_expired` refresh) is bounded by
`PING_TIMEOUT_SECONDS` (default 10)
including any time spent waiting for a free per-plugin capacity slot, so a
plugin saturated by in-flight tool calls fails into a health observation at the
deadline instead of stalling the rest of the cycle.

- `connected` resets `fail_count` and `transient_error_count` and clears
  `last_error`.
- `error`, a timeout, a plugin exception or an overloaded host is **transient**:
  the status stays as it was and only `transient_error_count` increases. A
  transient failure never disconnects the plugin.
- `not_connected` is a **hard** failure: `fail_count` increases. An
  `auth_expired` result refreshes the plugin under its lifecycle lock; a
  `connected` refresh counts as success, anything else is a hard failure that
  eventually resolves to `auth_expired`.
- At `PING_FAIL_THRESHOLD` (default 3) hard failures set the status to
  `not_connected` (or `auth_expired` when the cause is a failed refresh).

Every attempt persists per-account `last_ping_at` and health metadata (the
default account also mirrors legacy `core:plugin:{slug}:meta`), and status
transitions and hard failures are logged.
A result is discarded if its runtime was replaced or the plugin was disconnected
while the ping was in flight, so health checks cannot undo a lifecycle action.

The dashboard is served at `/` to an authenticated browser session (see
[Dashboard](#dashboard)); an unauthenticated browser request is redirected to
`/login`.

## OAuth

Plugins declare `oauth` in `manifest.json` and expose the optional hooks
`get_oauth_sign_in_url`/`on_oauth_result`/`refresh`. The core owns the browser
redirect, the per-plugin state and PKCE; the plugin only builds the provider URL
and exchanges the code.

- **Connect.** `POST /api/plugins/{slug}/connect` with
  `{"mode":"oauth","credentials":{"client_id":"...","client_secret":"..."}}`.
  Both credentials are optional: an omitted/empty `client_id` reuses the stored
  `core.oauth_client_id`, and when none is stored the request is rejected with
  `422 invalid_request`. The client id/secret are stored as reserved `core.*`
  secrets before the `on_oauth_credentials_set` hook runs. The 200 detail is
  `oauth_required` and adds `redirect_url`: the absolute provider sign-in URL
  with the freshly created `state` inserted.
- **Sign-in.** The dashboard follows `redirect_url` to the provider. The plugin
  generated an RFC 7636 PKCE `code_verifier`, stored it in scoped **data** under
  `pkce:{state}` with a 600 second TTL, and sent the S256 `code_challenge`,
  `client_id`, `state` and `redirect_uri = {BASE_URL}/mcp/{slug}/oauth/callback`
  on the authorize request.
- **Callback.** The public, slug-bound route
  `GET /mcp/{slug}/oauth/callback?code=...&state=...` (also `error=...`) is
  registered before the `/mcp` catchall, so a provider redirect never needs the
  owner bearer. It validates and **consumes** `state` exactly once via an atomic
  `getdel` (`core:oauth_state:{state}` = `{slug, account_id, created_at}`,
  `EX 600`), calls `on_oauth_result(code, state)` in that account's context under
  the lifecycle lock, persists the per-account status and re-lists tools. The
  redirect URI is unchanged for all accounts. It then `303`-redirects **only** to the fixed relative
  `/#/plugins/{slug}?oauth=success|failed`; an unknown slug is `404`.
- **State safety.** The state is single-use and bound to its path slug: a
  missing, forged, replayed, expired or slug-mismatched state — and a
  provider-declared `error` — all end in `?oauth=failed` and can never change a
  plugin's status. The token exchange sends the same `redirect_uri` and the PKCE
  verifier; derived access/refresh tokens and their expiry are stored in scoped
  **secrets**.
- **Refresh.** The health scheduler treats `auth_expired` as a refresh
  opportunity: it calls `refresh()` under the plugin's lifecycle lock, which
  rotates the refresh token (the new refresh token is written before the new
  access token). A successful rotation returns the plugin to `connected`.
- **No secrets in JSON.** Credential values, the PKCE verifier, the authorization
  code and every access/refresh token are never returned by any API endpoint,
  placed in a redirect URL, or written to persisted logs; the dashboard shows
  credential **key names only**.

### Local mock provider

`tests/oauth_provider.py` is a real loopback OAuth 2.0 + PKCE server (authorize,
token exchange and refresh rotation). The `oauth_demo` example reads its provider
base URL from `CUSTOM_MCP_OAUTH_DEMO_PROVIDER_URL` at call time (default
`https://oauth.example.invalid`), so point that variable at the mock provider
before connecting to exercise the full flow locally:

```bash
# in tests: tests/integration/test_oauth.py drives the real app + callback route
uv run pytest -q tests/integration/test_oauth.py
```

## Development

```bash
uv sync
uv run pytest
uv run ruff check .
uv run mypy
```

## Multi-account plugins and accounts

Each plugin has one instance and one or more accounts (`id` matching
`^[a-z0-9][a-z0-9-]{0,39}$`, unique per plugin) with a label, note and auth mode.
Credentials that existed before multi-account support belong to the `default`
account. The agent selects an account at call time: the core injects an
`account` argument into every exposed tool schema (or `mcp_account` if the tool
already declares `account`, never overwriting plugin arguments). With one
account the argument is optional; with several it is required and tool
descriptions list each id, label and note. Missing/unknown values return a
structured error listing valid ids. The argument is removed before validating
against the plugin's original schema and invoking it. This applies to
`/mcp/{slug}/`, `call_tool`, `search_tool` and `callTool` inside `run_script`.

Account endpoints: `GET/POST /api/plugins/{slug}/accounts`,
`PATCH/PUT/DELETE /api/plugins/{slug}/accounts/{account}`, and
`POST /api/plugins/{slug}/accounts/{account}/connect|disconnect|ping`. Existing
`/connect` and `/disconnect` act on `default`. Credentials are encrypted with
AES-256-GCM at rest; API responses show key names only. Active account is a
per-call `contextvars` value (never stored on the plugin object); lifecycle
hooks run in an account context. Example plugins key any per-account state by
`ctx.account_id` (see [SDK_CONTRACT.md](SDK_CONTRACT.md)).

## Resource limits and lazy loading

Plugins load on first use; startup extracts packages and mounts cached tool
schemas without importing plugin code, so listing and `search_tool` do not load
plugins. Idle plugins unload after `PLUGIN_IDLE_SECONDS=300` (never while a call
is in flight), with memory delta logged. Tool admission allows
`MAX_TOOL_CALLS=2` running plus `TOOL_QUEUE_MAX=8` waiting for
`TOOL_QUEUE_WAIT_SECONDS=10`, then returns a retryable `[busy]` error. Calls
inside a running script belong to the script slot, bypass the global queue and
run at most two in parallel. `MEMORY_SOFT_LIMIT_MB` defaults to 80% of the
container cgroup limit or 400; above it the app unloads idle plugins, then
refuses new scripts, then returns busy for new calls.

## Running

```bash
export MCP_SECRET="a-strong-secret-value"
export DASHBOARD_PASS="a-dashboard-password"
export CREDENTIALS_MASTER_KEY="$(python -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
export BASE_URL="https://mcp.example.com"
export DATA_DIR="./data"
uv run custom-mcp
```

`CREDENTIALS_MASTER_KEY` is required and has no default; keep an offline copy
outside `DATA_DIR`. Losing it loses every credential. The app removes it from the
environment after startup, but plugins remain trusted in-process code and can
read other environment variables (there is no sandbox). Single instance/one
uvicorn worker only; startup fails if another process holds
`DATA_DIR/instance.lock` or `DATA_DIR` is not writable.

## Writing a plugin

A plugin is a ZIP whose root contains `manifest.json` and the entry module. It
uses the dependency-free SDK (`mcp_plugin_sdk`) and is loaded in-process, on
worker threads, as trusted code (see the trust-boundary warning below).

`manifest.json` fields:

| Field | Required | Rules |
| --- | --- | --- |
| `name` | yes | the slug: `^[a-z0-9][a-z0-9-]{0,39}$` (lowercase, hyphens, no underscores) |
| `version` | yes | `MAJOR.MINOR.PATCH`, ASCII digits, no leading zeros |
| `entry` | yes | `module:ClassName` (dotted module allowed; no Python keywords) |
| `auth_modes` | yes | non-empty subset of `none`, `api_key`, `oauth`; `none` cannot be combined |
| `display_name` | no | defaults to `name` |
| `description` | no | defaults to empty |
| `min_core_version` | no | `MAJOR.MINOR.PATCH`; must not exceed the core's version |
| `author`, `homepage` | no | free-form metadata |

The entry class subclasses `mcp_plugin_sdk.MCPPlugin` and implements the five
required methods — `auth_methods()`, `list_tools()`, `connect()`, `ping()` and
`invoke_tool(name, args)` — plus optional hooks such as `on_api_key_set`,
`on_oauth_result`, `refresh`, `on_restore`, `on_disconnect` and `shutdown`:

```python
from typing import Any

from mcp_plugin_sdk import AuthMode, ConnectResult, MCPPlugin, PluginContext, Status, Tool, ToolResult


class ExamplePlugin(MCPPlugin):
    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.NONE]

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name="echo",
                description="Echo the input text.",
                input_schema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                    "additionalProperties": False,
                },
            )
        ]

    def connect(self) -> ConnectResult:
        return ConnectResult(status=Status.CONNECTED)

    def ping(self) -> Status:
        return Status.CONNECTED

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if name != "echo":
            return ToolResult.failure("not_found", f"Unknown tool {name!r}.")
        return ToolResult.success({"text": args["text"]})
```

Authoring rules enforced by the host:

- `input_schema` must be a JSON Schema object that explicitly declares
  `type: object`; it is validated exactly as supplied (no rewriting), and
  arguments are checked against it before `invoke_tool` runs.
- Each tool schema must be a **fresh** object — do not share mutable nested
  defaults between `Tool` instances.
- `ctx.storage` / `ctx.secrets` are scoped to the slug and hold JSON values;
  keys beginning `core.` are readable but not writable by plugin code. `ttl`
  marks a value transient (excluded from backups).
- Return structured failures with `ToolResult.failure(code, message,
  retryable=False)`; the code and message are redacted against the plugin's
  stored secrets before they reach a client.
- Set your own HTTP client timeouts. The host bounds each call
  (`TOOL_TIMEOUT_SECONDS`, `PLUGIN_CALL_TIMEOUT_SECONDS`) and enforces
  `PER_PLUGIN_CONCURRENCY`, but it cannot kill a hung worker thread.

Build and install the ZIP (standard library only):

```bash
cd plugin_examples/hello
python - <<'PY'
import zipfile
from pathlib import Path

with zipfile.ZipFile("hello.zip", "w", zipfile.ZIP_DEFLATED) as archive:
    for name in ("manifest.json", "plugin.py"):
        archive.write(name, Path(name))
PY
```

Then import it through the dashboard or `POST /api/plugins/import`, and call it
at `{BASE_URL}/mcp/{slug}/` with the owner bearer token. Complete, tested
examples live in `plugin_examples/`:

- [`hello`](plugin_examples/hello/README.md) — auth mode `none`, `echo`/`add`
  plus a persisted counter;
- [`apikey_demo`](plugin_examples/apikey_demo/README.md) — auth mode `api_key`,
  `whoami` and a key-gated `fetch_item` mapping `401` to `auth_expired`;
- [`oauth_demo`](plugin_examples/oauth_demo/README.md) — auth mode `oauth`,
  PKCE sign-in, token exchange and refresh rotation;
- [`gmail`](plugin_examples/gmail/README.md) — auth mode `oauth`, a real Google
  Gmail connector: `list_labels`/`list_messages`/`get_message` plus
  `create_draft` and a **DESTRUCTIVE** `send_message` (scopes `gmail.readonly` +
  `gmail.compose`);
- [`google-docs`](plugin_examples/google-docs/README.md) — auth mode `oauth`, a
  Google Docs API v1 connector: `list_documents`, `get_document` (with extracted
  text), `create_document`, `append_text`, `insert_text`, `replace_text`, plus
  **DESTRUCTIVE** `delete_range` and `batch_update` (scopes `documents` +
  `drive.readonly`);
- [`newrelic`](plugin_examples/newrelic/README.md) — `api_key`, NRQL/NerdGraph
  plus REST v2 across alerts, APM, dashboards, synthetics and more;
- `api_key` connectors (one token each): [`github`](plugin_examples/github/README.md)
  (repos, issues, PRs, Actions), [`render`](plugin_examples/render/README.md)
  (services, deploys, env, logs), [`notion`](plugin_examples/notion/README.md)
  (pages, databases, blocks, comments),
  [`slack`](plugin_examples/slack/README.md) (messages, channels, users, files),
  [`linear`](plugin_examples/linear/README.md) (issues, projects, teams, labels),
  [`stripe`](plugin_examples/stripe/README.md) (customers, payments, invoices,
  subscriptions, refunds), [`supabase`](plugin_examples/supabase/README.md)
  (projects, API keys, secrets, functions, backups),
  [`vercel`](plugin_examples/vercel/README.md) (projects, deployments, env,
  domains), [`sentry`](plugin_examples/sentry/README.md) (orgs, projects, issues,
  releases, alerts), [`gitlab`](plugin_examples/gitlab/README.md) (projects,
  issues, MRs, pipelines, files), [`pagerduty`](plugin_examples/pagerduty/README.md)
  (incidents, services, schedules, on-calls), [`asana`](plugin_examples/asana/README.md)
  (workspaces, projects, tasks, stories), [`airtable`](plugin_examples/airtable/README.md)
  (bases, schema, records), [`cloudflare`](plugin_examples/cloudflare/README.md)
  (zones, DNS, cache, Workers), [`mnemoverse`](plugin_examples/mnemoverse/README.md)
  (persistent agent memory, graph, rooms, vault),
  [`spotify`](plugin_examples/spotify/README.md) (OAuth PKCE: search, playlists,
  library, playback), [`hubspot`](plugin_examples/hubspot/README.md) (contacts,
  companies, deals, pipelines, owners), [`clickup`](plugin_examples/clickup/README.md)
  (spaces, folders, lists, tasks, comments),
  [`discord`](plugin_examples/discord/README.md) (guilds, channels, members,
  messages, reactions), [`curl`](plugin_examples/curl/README.md) (simple
  bounded HTTP requests), [`jira`](plugin_examples/jira/README.md) (issues,
  projects, transitions, boards, sprints) and
  [`northflank`](plugin_examples/northflank/README.md) (projects, services,
  deployments, builds, jobs, secrets).

The exact SDK signatures are in [SDK_CONTRACT.md](SDK_CONTRACT.md).

## Deployment

The repository ships a non-root `Dockerfile` and a single-service
`docker-compose.yml` with no Redis: persistent SQLite state, plugin packages
and extracted code live on the `/data` block volume, with 512 MB/0.2 CPU limits
and one uvicorn worker. The full operator walkthrough — build, Compose, an HTTPS
nginx reverse proxy with MCP streaming buffering disabled, volumes, backup,
upgrade from Redis, master-key handling and logs — is in
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

```bash
docker build -t custom-mcp .
cp .env.example .env          # set MCP_SECRET, DASHBOARD_PASS, BASE_URL and CREDENTIALS_MASTER_KEY
docker compose up -d --build
curl -fsS http://127.0.0.1:8000/healthz   # {"status":"ok"}
```

`MCP_SECRET` (MCP/API bearer auth), `DASHBOARD_PASS` (dashboard login),
`CREDENTIALS_MASTER_KEY` (32-byte key as base64/64-hex) and `BASE_URL` (a bare
`http(s)` origin) are required. The password variables have no length or
complexity restrictions, but strong values are recommended; the service fails
fast at startup without them, if existing credentials cannot be
decrypted, if `DATA_DIR` is not writable, if more than one worker is configured,
or if another process holds the instance lock. The health endpoint is
`GET /healthz`.

**Before going to production, note these explicitly:**

- **Losing `CREDENTIALS_MASTER_KEY` loses every credential.** Store it in the
  platform secret settings and an offline copy outside `/data`. Never commit it;
  no default key exists.
- Plugins are **trusted in-process code** and can read the remaining environment
  (`MCP_SECRET`, `DASHBOARD_PASS`, `DATA_DIR`, ...). The master key is removed from `os.environ` at
  startup, but there is no sandbox. Only install plugins you trust.
- New backups keep secrets encrypted but contain account metadata/plaintext
  plugin data; legacy v1 backups are plaintext. Treat every backup as sensitive.
- **Single instance only.** Do not run multiple replicas or uvicorn workers; one
  process/one worker is enforced at startup and `docker-compose.yml` has no
  Redis service.
- **HTTPS is required outside local use**; a reverse proxy must terminate TLS and
  disable buffering for MCP streams.

The security checklist mapping each control to its implementation and tests is in
[docs/SECURITY.md](docs/SECURITY.md).

## Dashboard

Open the dashboard in a browser at `/`. An unauthenticated browser request to
`/` is answered by the server with a redirect to `/login`, where you sign in with
the dashboard password (the `DASHBOARD_PASS` value). `MCP_SECRET` is only for
MCP/API bearer authentication and is not accepted by dashboard login. After
signing in you land on the
dashboard at the `#/` route. The page is plain HTML/CSS/vanilla JavaScript
served from `/static` with no build step, and every view is rendered from
same-origin JSON endpoints using DOM APIs only.

### Plugin grid

The dashboard has a side navigation bar with **Plugins**, **Plugin Examples**
and **Settings** views (a collapsible drawer on narrow screens), plus a gear
button in the top-right header for repository settings. The Plugins view lists
every installed plugin (sorted by slug) from `GET /api/plugins`
and shows the display name, version, load state, connection status and the
current tool count per row (the tool names and schemas are shown in the detail
dialog). A summary strip counts the plugins and flags the
ones that need **attention** (a failed load, or an unhealthy connection status
such as `error` or `auth_expired`). With no plugins installed the grid shows an
empty state; a failed request keeps the previous view and shows an error banner.

Use the import control to upload a plugin ZIP: the browser POSTs the file to
`POST /api/plugins/import`. If the package's slug is already installed the
import is rejected with `plugin_exists`, and the dashboard prompts you to
confirm a replacement before retrying with `mode=replace`.

### Plugin Examples

The **Plugin Examples** view scans the `plugin_examples/` folder of a configured
public GitHub repository (no token; the repository's default branch is used).
Open the top-right gear button, enter a repository URL such as
`https://github.com/owner/repo`, and save it; settings are persisted server-side
under `core:examples:repo_url`. The scanner reads each example's
`manifest.json` and lists valid and invalid examples with display name, version,
auth modes, file list and installed status. Select examples (tick **Replace
installed examples** to allow replacing an already-installed slug) and click
**Add selected** to download the example files, package them as a plugin ZIP and
install them through the normal plugin manager. Backend endpoints:

- `GET /api/examples/settings` / `PUT /api/examples/settings`
- `GET /api/examples`
- `POST /api/examples/install`

### Plugin detail

Selecting a row opens the detail dialog (also addressable directly as
`#/plugins/{slug}`), which renders `GET /api/plugins/{slug}`:

- the manifest (slug, display name, version, description, entry, declared auth
  modes) plus load, status and auth information;
- the MCP **endpoint URL** (`{BASE_URL}/mcp/{slug}/`) and the OAuth **callback
  URL**, each with a copy button;
- every tool with its pretty-printed JSON `input_schema`;
- accounts with label, note, status and credential **key names only** (add,
  edit, connect, disconnect, delete in the dialog; values are never shown);
- packaging/lint warnings; and
- the newest 50 redacted log entries, with a refresh button.

### Connect and lifecycle actions

- **Connect** is mode-aware. `none` needs no credentials and connects
  immediately; `api_key` asks for the key in a field and submits
  `{"mode":"api_key","credentials":{"api_key":"..."}}`; `oauth` asks for an
  optional client id and client secret and then redirects the browser to the
  provider to sign in (see [OAuth](#oauth)). An **oauth** plugin also gets a
  one-click **Sign In** button that reuses stored client credentials and opens
  the provider sign-in page directly.
- **Disconnect** runs the plugin's disconnect hook, wipes its session secrets
  (derived tokens and any `core.api_key`) and resets its connection status. The
  OAuth app credentials (`core.oauth_client_id` / `core.oauth_client_secret`)
  are preserved so the next **Sign In** does not require re-entering them; only
  **Remove** deletes them.
- **Reload** re-extracts the stored package, unloads the old runtime and loads a
  fresh generation.
- **Remove** deletes the plugin after a destructive confirmation.

### Security

The browser never stores credentials: the only state it persists is the
server-issued `HttpOnly` session cookie. Secret values are never sent to or
rendered by the dashboard — the detail view lists credential **key names only**,
and plugin logs and diagnostics are redacted server-side.

### Backup and restore

The **Settings** view in the sidebar backs up and restores the whole install.

> **The backup ZIP is sensitive.** New format v2 backups keep credential values
> encrypted (needing the same `CREDENTIALS_MASTER_KEY` to restore) and include
> an encrypted check value, accounts, labels/notes and plugin data. Legacy v1
> backups are plaintext. Treat every backup like a password: store it encrypted
> and never commit or share it.

**Download.** Tick the plugins to include (with none ticked, everything is
exported) and click **Download backup**. The browser navigates to `/api/backup`
(adding `?plugins=a,b` when a subset is ticked), which answers with an
attachment ZIP named `custom-mcp-backup-<utc>.zip`. Each ZIP contains:

```text
backup.json                               # format_version 2, encrypted: true, encrypted check_value, plugins/accounts
plugins/{slug}/plugin.zip                 # byte-identical to the installed package
plugins/{slug}/meta.json                  # {"auth_mode": ..., "version": ...}
plugins/{slug}/accounts/{account}/data.json     # account data values
plugins/{slug}/accounts/{account}/secrets.json  # encrypted credential ciphertexts (base64)
```

Keys with a TTL (transient values) are **excluded**, so a backup never
resurrects expired state. Restore accepts both v2 archives (validating the
encrypted check value and every secret with the same master key **before**
writing anything) and legacy v1 plaintext archives (credentials restored into
`default`).

**Restore.** Choose the backup `.zip`, pick a mode, optionally type a
comma-separated slug filter, and click **Restore**. The browser POSTs multipart
`file` to `/api/restore?mode=...&slugs=...`:

- **skip** (the default) leaves an already-installed plugin untouched;
- **replace** replaces an existing plugin with a clean, exact restore of the
  backup's code, accounts, data and secrets, then reconnects each account
  according to its stored auth mode.

The results area lists every plugin's outcome (**restored** / **skipped** /
**failed**), its resulting connection status and any detail, plus a
restored/skipped/failed count. Invalid or encrypted archives are rejected with
`422` and nothing on disk is changed; after a successful restore the plugin grid
refreshes.
