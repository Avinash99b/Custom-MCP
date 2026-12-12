# Render plugin

Custom MCP plugin for [Render](https://render.com) using one **Render API key**
(auth mode `api_key`). It talks to the Render REST API v1 and exposes 24 tools
for services, deploys, environment variables, logs, Postgres, custom domains,
disks, events, owners and projects.

Create a key in Render: *Account Settings* -> *API Keys* -> *Create API Key*.
Connect with `{"mode":"api_key","credentials":{"api_key":"rnd_..."}}`. The core
stores the key at `core.api_key` and the plugin sends it as
`Authorization: Bearer <token>`.

## Tools

| Area | Tools |
| --- | --- |
| Connection | `whoami` |
| Owners | `list_owners` |
| Services | `list_services`, `get_service`, `update_service`, `delete_service` (DESTRUCTIVE) |
| Deploys | `deploy_service`, `list_deploys`, `get_deploy`, `rollback_deploy` (DESTRUCTIVE), `cancel_deploy` (DESTRUCTIVE) |
| Env vars | `list_env_vars`, `update_env_vars`, `delete_env_var` (DESTRUCTIVE) |
| Logs | `list_logs` |
| Postgres | `list_postgres_instances`, `get_postgres` |
| Domains | `list_custom_domains`, `add_custom_domain`, `delete_custom_domain` (DESTRUCTIVE) |
| Disks | `list_disks` |
| Events | `list_events` |
| Projects | `list_projects`, `get_project` |

Tools that change or delete data say `DESTRUCTIVE` in their description. List
endpoints use Render's `limit` + `cursor` pagination: pass `cursor` from a
previous response's `next_cursor`; `limit` is clamped to 1-100 (default 20).

`list_env_vars` hides values by default and returns a `has_value` flag instead;
pass `include_values=true` to return literal values (may expose secrets).
`update_env_vars` replaces the **entire** env var set (Render `PUT` semantics).

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Render API key (written by the core, never returned) |

The plugin stores nothing else.

## Environment overrides

`CUSTOM_MCP_RENDER_BASE_URL` overrides the API base URL (default
`https://api.render.com/v1`). It is read at call time and is used by tests/proxies.

## Behaviour notes

- Every HTTP call has a finite timeout (20 s for tools, 5 s for the probe).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`,
  429 -> `rate_limited` (retryable), 5xx/timeouts/network ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`.
- IDs used in URL paths are validated and quoted; results are size-bounded.
- The API key is never returned in a result, description, schema, storage value
  or log line.

## Build

```bash
cd plugin_examples/render
python - <<'PY'
import zipfile

with zipfile.ZipFile("render.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```