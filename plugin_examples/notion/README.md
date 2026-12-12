# Notion plugin

Custom MCP plugin for Notion using a **Notion internal integration token**
(`ntn_...` or `secret_...`, auth mode `api_key`). It exposes ~21 tools for
searching, reading and writing pages, blocks, databases, comments and users.

Create an internal integration at <https://www.notion.so/my-integrations>,
copy its token, and **share** the target pages/databases with the integration
(Notion only returns objects that have been shared with it). Connect with:

```json
{"mode":"api_key","credentials":{"api_key":"ntn_..."}}
```

Connecting probes `GET /users/me`; a 401/403 marks the token as expired and a
5xx/network failure is reported as a transient error.

## Tools

| Area | Tools |
| --- | --- |
| Account | `whoami` |
| Search | `search` |
| Pages | `get_page`, `create_page`, `update_page` |
| Blocks | `get_block`, `get_block_children`, `append_block_children`, `update_block`, `delete_block` (DESTRUCTIVE) |
| Databases | `get_database`, `query_database`, `create_database`, `update_database` |
| Database entries | `create_database_entry`, `update_database_entry` |
| Properties | `retrieve_page_property` |
| Users | `list_users`, `get_user` |
| Comments | `create_comment`, `get_comments` |

Common arguments:

- `page_id`, `database_id`, `block_id`, `user_id`, `property_id` are strings.
  Object ids are validated and URL-quoted before entering an API path.
- `page_size` is an integer; values are clamped to `1..100` (default `100`).
- `start_cursor` is the `next_cursor` from a previous response.
- `properties` is a Notion property-values object keyed by property name or id.
- `children` is an array of Notion block objects (max 100 per append/create).
- `filter` / `sorts` are raw Notion filter and sort objects.

`search` accepts an optional `object_type` of `page` or `database` (the
`data_source` object type only exists in later Notion API versions).

`delete_block` is the only irreversible tool and its description is marked
`DESTRUCTIVE`. `update_page` / `update_database` / `update_database_entry` can
archive an object (`archived=true`) or move a page to the trash
(`in_trash=true`); archiving is reversible.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the internal integration token (written by the core, never returned) |

The plugin stores no data of its own; nothing sensitive is written to
`ctx.storage`.

## Environment overrides

`CUSTOM_MCP_NOTION_BASE_URL` overrides the API base URL (default
`https://api.notion.com/v1`). It is read at call time and used by tests/proxies.

## Behaviour notes

- Every request sends `Authorization: Bearer <token>`,
  `Notion-Version: 2022-06-28`, `Content-Type: application/json` and
  `Accept: application/json`.
- Every HTTP call has a finite timeout (20 s for tools, 5 s for the probe).
- List results are returned as `{results, has_more, next_cursor}` and bounded by
  `page_size`.
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 429 ->
  `rate_limited` (retryable), 5xx/timeouts/connection errors ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`.

## Build

```bash
cd plugin_examples/notion
python - <<'PY'
import zipfile
with zipfile.ZipFile("notion.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```