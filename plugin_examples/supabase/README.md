# Supabase plugin

Custom MCP plugin for [Supabase](https://supabase.com) using one **personal
access token** (auth mode `api_key`). It talks to the Supabase Management API v1
and exposes 24 tools for organizations, projects, API keys, secrets, edge
functions, database backups, auth config, members, branches, health and addons.

Create a token in the Supabase dashboard: *Account* -> *Access Tokens* -> *Generate
new token*. Connect with `{"mode":"api_key","credentials":{"api_key":"sbp_..."}}`.
The core stores the token at `core.api_key` and the plugin sends it as
`Authorization: Bearer <token>` with `Content-Type: application/json`.

## Secret hygiene

The Management API returns credential material in a few places. This plugin
**never** returns those values:

- `list_project_api_keys` drops the `api_key` value and returns only non-sensitive
  metadata (id, name, type, created_at).
- `create_project_api_key` does not echo the generated key value.
- `list_project_secrets` returns secret **names** (and non-sensitive metadata)
  only, never values.
- `create_project_secrets` does not echo the values.
- `get_auth_config` / `update_auth_config` strip provider `*_secret`, password
  and token fields before returning.

## Tools

| Area | Tools |
| --- | --- |
| Connection | `whoami` |
| Organizations | `list_organizations`, `list_organization_members` |
| Projects | `list_projects`, `get_project`, `create_project`, `delete_project` (DESTRUCTIVE) |
| API keys | `list_project_api_keys`, `create_project_api_key`, `delete_project_api_key` (DESTRUCTIVE) |
| Secrets | `list_project_secrets`, `create_project_secrets`, `delete_project_secrets` (DESTRUCTIVE) |
| Edge functions | `list_edge_functions`, `get_edge_function`, `delete_edge_function` (DESTRUCTIVE) |
| Backups | `list_database_backups` |
| Auth config | `get_auth_config`, `update_auth_config` |
| Branches | `list_branches`, `create_branch`, `delete_branch` (DESTRUCTIVE) |
| Health / addons | `get_project_health`, `list_project_addons` |

Tools that change or delete data say `DESTRUCTIVE` in their description. Project
refs are validated as the 20-character Supabase ref (`^[a-z0-9]{20}$`); other ids
and slugs are validated and URL-quoted before use.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the personal access token (written by the core, never returned) |

The plugin stores nothing else.

## Environment overrides

`CUSTOM_MCP_SUPABASE_BASE_URL` overrides the Management API base URL (default
`https://api.supabase.com/v1`). It is read at call time and is used by
tests/proxies.

## Behaviour notes

- Every HTTP call has a finite timeout (20 s for tools, 5 s for the probe).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 409 ->
  `conflict`, 429 -> `rate_limited` (retryable), 5xx/timeouts/network ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`.
- `create_project` and `create_project_secrets` accept write-only values (database
  password, secret values) that are never stored or returned.
- Results are size-bounded.

## Build

```bash
cd plugin_examples/supabase
python - <<'PY'
import zipfile

with zipfile.ZipFile("supabase.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
