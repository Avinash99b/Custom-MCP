# Vercel plugin

Custom MCP plugin for Vercel using one **personal access token** (auth mode
`api_key`). It talks to the Vercel REST API (`https://api.vercel.com`) and
exposes 23 tools for projects, deployments, environment variables, domains and
aliases.

Create a token in Vercel: *Account Settings* -> *Tokens* -> *Create*. Connect
with
`{"mode":"api_key","credentials":{"api_key":"<token>"}}`. The token is stored at
`core.api_key` (secrets) and is sent as `Authorization: Bearer <token>`. It is
never returned, logged, or placed in a query string.

Many endpoints are team-scoped. Tools that accept an optional `team_id`
(id or slug) append it as the `teamId` query parameter.

## Tools

| Area | Tools |
| --- | --- |
| Identity | `whoami` |
| Teams | `list_teams`, `get_team` |
| Projects | `list_projects`, `get_project`, `create_project`, `update_project`, `delete_project` (DESTRUCTIVE) |
| Deployments | `list_deployments`, `get_deployment`, `create_deployment` (DESTRUCTIVE), `cancel_deployment`, `delete_deployment` (DESTRUCTIVE), `get_deployment_events` |
| Environment variables | `list_env_vars`, `create_env_var`, `update_env_var`, `delete_env_var` (DESTRUCTIVE) |
| Domains | `list_domains`, `get_domain`, `list_project_domains`, `add_project_domain` |
| Aliases | `list_aliases` |

Tools that change or delete data say `DESTRUCTIVE` in their description;
`create_deployment` is side-effecting (it starts a real build and consumes build
minutes).

### Arguments (highlights)

| Tool | Arguments |
| --- | --- |
| `list_projects` | `limit` (1-100, default 20), `from`, `until`, `search`, `team_id` |
| `list_deployments` | `project_id`, `state`, `target`, `limit`, `until`, `since`, `team_id` |
| `create_deployment` | `project` (required), `name`, `target`, `git_source`, `files`, `env`, `meta`, build/install/output/root overrides, `team_id` |
| `create_env_var` | `project_id`, `key`, `value` (required), `type`, `target`, `git_branch`, `comment`, `team_id` |
| `update_env_var` | `project_id`, `env_id` (required) plus at least one of `key`, `value`, `target`, `git_branch`, `comment` |

Every tool takes an optional `team_id` (id or slug) where Vercel supports team
scoping.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Vercel access token (written by the core, never returned) |

The plugin stores no other data.

## Environment overrides

`CUSTOM_MCP_VERCEL_BASE_URL` overrides the API base URL (read at call time; used
by tests and proxies). Default: `https://api.vercel.com`.

## Behaviour notes

- List endpoints accept `limit` (clamped to 1-100, default 20) plus the Vercel
  `from`/`until`/`since` cursors.
- Path values are validated against a strict pattern and quoted with
  `urllib.parse.quote(value, safe="")`; header-bound values reject newlines.
- Every HTTP call has a finite timeout (20 s, 30 s for deployment creation).
- Status mapping: `401`/`403` -> `auth_expired`, `404` -> `not_found`, `409` ->
  `conflict`, `429` -> `rate_limited` (retryable), timeout/connection/`5xx` ->
  `upstream_unavailable` (retryable), other `4xx` -> `upstream_error`.
- Results are capped at ~150k characters per call.
- `/v2/user` is used to report connection health; `whoami` never returns the
  token.

## Build

```bash
cd plugin_examples/vercel
python - <<'PY'
import zipfile
with zipfile.ZipFile("vercel.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
