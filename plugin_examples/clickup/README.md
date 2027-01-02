# ClickUp plugin

Custom MCP plugin for **ClickUp** using a ClickUp **personal API token** (auth
mode `api_key`). It sends the token directly as `Authorization: <token>` (no
`Bearer` prefix, as required by the ClickUp API v2) and exposes 14 tools.

## Setup

1. In ClickUp, open *Settings* -> *Apps* -> *API Token* and click *Generate*
   (or *Regenerate*) to create a personal API token.
2. Connect the plugin with:

   ```json
   {"mode":"api_key","credentials":{"api_key":"pk_..."}}
   ```

   The core stores the token at `core.api_key` in the plugin's secrets
   namespace and calls the plugin with that stored value.

The base URL defaults to `https://api.clickup.com/api/v2`; set
`CUSTOM_MCP_CLICKUP_BASE_URL` to override it. The value is read on every call.

## Tools

| Area | Tools |
| --- | --- |
| Account | `whoami` |
| Workspaces / spaces | `list_workspaces`, `list_spaces`, `get_space` |
| Folders / lists | `list_folders`, `list_lists`, `get_list` |
| Tasks | `list_tasks`, `get_task`, `create_task`, `update_task`, `delete_task` |
| Comments | `add_comment`, `list_comments` |

- `whoami` calls `GET /user` and returns only safe profile fields (`id`,
  `username`, `email`, `color`, `profilePicture`, `timezone`). It never returns
  the API token.
- `list_workspaces` calls `GET /team` and returns curated workspaces with a
  `member_count` (no member details or secrets).
- `list_spaces` (`team_id`, optional `archived` default `false`) calls
  `GET /team/{team_id}/space`.
- `get_space` (`space_id`) calls `GET /space/{space_id}`.
- `list_folders` (`space_id`, optional `archived` default `false`) calls
  `GET /space/{space_id}/folder`.
- `list_lists` accepts **exactly one** of `folder_id` or `space_id`
  (mutually exclusive) plus optional `archived` default `false`. With
  `folder_id` it calls `GET /folder/{folder_id}/list`; with `space_id` it lists
  folderless lists via `GET /space/{space_id}/list`.
- `get_list` (`list_id`) calls `GET /list/{list_id}`.
- `list_tasks` (`list_id`, optional `page` 0-100 default 0, `archived`,
  `include_closed`, `subtasks`, `statuses` up to 50, `assignees` up to 50 user
  ids, `order_by` in `id`/`created`/`updated`/`due_date`) calls
  `GET /list/{list_id}/task` and returns curated tasks plus `last_page` and
  `next_page`.
- `get_task` (`task_id`) calls `GET /task/{task_id}`.
- `create_task` (**side effect**) (`list_id`, `name` required 1-255 chars,
  optional `description` <=20000 chars, `status`, `priority` 1-4, `assignees`
  up to 50 user ids, `due_date` epoch milliseconds as integer or numeric string,
  `tags` up to 50, `parent` task id) calls `POST /list/{list_id}/task`.
- `update_task` (**side effect**) (`task_id`, at least one of `name`,
  `description`, `status`, `priority`, `assignees`, `due_date`, `archived`)
  calls `PUT /task/{task_id}`.
- `delete_task` (**DESTRUCTIVE**, irreversible) (`task_id`) calls
  `DELETE /task/{task_id}` and handles `204`/empty bodies or JSON success.
- `add_comment` (**side effect**) (`task_id`, `comment_text` required 1-10000
  chars, optional `notify_all` boolean) calls `POST /task/{task_id}/comment`.
- `list_comments` (`task_id`) calls `GET /task/{task_id}/comment` and returns
  curated comments plus `last_page`.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the ClickUp personal API token (written by the core, never returned) |

## Environment overrides

`CUSTOM_MCP_CLICKUP_BASE_URL` - API base URL, read at call time (default
`https://api.clickup.com/api/v2`).

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s for API calls; the connection
  probe `GET /user` uses 5 s).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 409 ->
  `conflict`, 429 -> `rate_limited` (retryable), timeouts/connection errors/5xx
  -> `upstream_unavailable` (retryable), other 4xx -> `upstream_error`,
  malformed JSON -> `upstream_unavailable`.
- ClickUp ids are validated against `^[A-Za-z0-9_-]{1,64}$` and percent-encoded
  before being placed in a URL path. `page` is clamped to 100; list arguments
  are validated as nested lists (1-50 items) before any network call.
- `due_date` accepts epoch milliseconds as an integer or numeric string and is
  sent as an integer.
- Results are bounded to roughly 150k characters.
- The API token never appears in tool results, descriptions, schemas, storage
  data or logs.

## Build

```bash
cd plugin_examples/clickup
python - <<'PY'
import zipfile
with zipfile.ZipFile("/tmp/opencode/clickup.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
