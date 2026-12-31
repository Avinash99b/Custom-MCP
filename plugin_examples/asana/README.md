# Asana plugin

Custom MCP plugin for **Asana** using an Asana **Personal Access Token**
(auth mode `api_key`). It sends `Authorization: Bearer <token>` to the Asana
API v1.0 and exposes 14 tools.

Create a Personal Access Token in Asana: *My Settings* -> *Apps* ->
*Developer apps* -> *Create new token*, or from the Asana developer console.
Connect with
`{"mode":"api_key","credentials":{"api_key":"<token>"}}`.

The base URL defaults to `https://app.asana.com/api/1.0`; set
`CUSTOM_MCP_ASANA_BASE_URL` to target a proxy or test endpoint. The value is
read on every call.

## Tools

| Area | Tools |
| --- | --- |
| Account | `whoami` |
| Workspaces | `list_workspaces` |
| Projects | `list_projects`, `get_project` |
| Tasks | `list_tasks`, `get_task`, `create_task`, `update_task`, `delete_task` |
| Stories / comments | `list_stories`, `add_comment` |
| Workspace directory | `list_users`, `list_teams` |
| Sections | `list_sections` |

`delete_task` is **DESTRUCTIVE** (irreversible). `create_task`, `update_task`
and `add_comment` are side-effecting but reversible.

### Argument notes

- All resource identifiers are numeric Asana **gids** (`^[0-9]{1,32}$`), passed
  as `workspace`, `project_gid`, `task_gid`, or as `project` / `section` /
  `projects` filters.
- `list_tasks` requires either `project`, or `workspace` together with
  `assignee` or `section`. Optional filters: `completed_since` (`now` or
  ISO 8601), `limit` (1-100, default 25) and `offset`.
- `create_task` requires `name` and either `workspace` or `projects` (a list of
  1-100 project gids). Optional: `notes`, `assignee` (gid, email or `me`),
  `due_on` (`YYYY-MM-DD`) and `completed`.
- `update_task` requires `task_gid` and at least one of `name`, `notes`,
  `completed`, `assignee`, `due_on`.
- `add_comment` requires `task_gid` and non-empty `text`.
- `list_projects`, `list_stories`, `list_users`, `list_teams` and
  `list_sections` accept `limit` (1-100, default 25) and `offset`.
  `list_projects` also accepts `archived`.
- Paginated tools return `next_offset` (a bounded string) when Asana reports a
  next page; pass it back as `offset`. The raw `next.uri` is never returned.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Asana Personal Access Token (written by the core, never returned) |

## Environment overrides

`CUSTOM_MCP_ASANA_BASE_URL` - API base URL, read at call time (default
`https://app.asana.com/api/1.0`).

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s; the connection probe uses 5 s)
  and goes through one module-level `_request` helper.
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 409 ->
  `conflict`, 429 -> `rate_limited` (retryable), timeouts/connection errors/5xx ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`, malformed
  JSON or envelope -> `upstream_unavailable` (retryable).
- Upstream error bodies are never echoed; failures use fixed safe summaries.
- GIDs are validated and path segments percent-encoded; due dates are validated
  as real `YYYY-MM-DD` calendar dates; `limit` is clamped to 100; results are
  bounded (~150k chars).
- `connect()`/`ping()` probe `GET /users/me`; a missing token yields
  `not_connected` without any HTTP request.
- The token never appears in results, descriptions, schemas, storage data, logs
  or instance state.

## Build

```bash
cd plugin_examples/asana
python - <<'PY'
import zipfile
with zipfile.ZipFile("/tmp/asana.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
