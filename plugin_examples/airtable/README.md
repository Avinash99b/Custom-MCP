# Airtable plugin

Custom MCP plugin for **Airtable** using an Airtable **Personal Access Token**
(auth mode `api_key`). It sends `Authorization: Bearer <token>` to the Airtable
Web API v0 and exposes 11 tools.

Create a token in Airtable, scoped to the bases/tables you need (*Developer
hub* -> *Personal access tokens*), then connect with
`{"mode":"api_key","credentials":{"api_key":"<token>"}}`.

The base URL defaults to `https://api.airtable.com/v0`; set
`CUSTOM_MCP_AIRTABLE_BASE_URL` to override it. The value is read on every call.

## Tools

| Area | Tools |
| --- | --- |
| Account / metadata | `whoami`, `list_bases`, `get_base_schema` |
| Records (read) | `list_records`, `get_record` |
| Records (write) | `create_record`, `create_records`, `update_record`, `update_records` |
| Records (delete) | `delete_record`, `delete_records` |

- `whoami` reports `credential_present`, `connected` (live probe of list
  bases), `status`, and `base_url`; it never returns any part of the token.
- `list_bases` lists accessible bases and returns a pagination `offset` when
  Airtable provides one. `get_base_schema` lists tables, fields and views for
  one base (`base_id`, e.g. `appXXXXXXXXXXXXXX`).
- `list_records` takes `base_id`, `table` (table name or id), and optional
  `view`, `filterByFormula`, `maxRecords` (1-100), `pageSize` (1-100, default
  100), `offset`, `sort_field` and `sort_direction` (`asc`/`desc`). Returned
  records are sanitized to `id`, `createdTime`, `fields`; pass a returned
  `offset` back for the next page.
- `get_record` takes `base_id`, `table`, `record_id` (`rec...`).
- `create_record` takes `base_id`, `table`, `fields` (JSON object mapping field
  names to values) and optional `typecast` boolean.
- `create_records` takes 1-10 record objects each with a `fields` JSON object,
  plus optional `typecast`.
- `update_record` takes `base_id`, `table`, `record_id`, a non-empty `fields`
  JSON object and optional `typecast`. `update_records` takes 1-10 objects each
  with `id` and a non-empty `fields` object, plus optional `typecast`.
- `delete_record` takes `base_id`, `table`, `record_id`.
- `delete_records` takes `base_id`, `table` and `record_ids` (1-10 `rec...`
  ids).

`delete_record` and `delete_records` are **DESTRUCTIVE** (irreversible).
`create_record`, `create_records`, `update_record` and `update_records` are
side-effecting.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Airtable Personal Access Token (written by the core, never returned) |

## Environment overrides

`CUSTOM_MCP_AIRTABLE_BASE_URL` - API base URL, read at call time (default
`https://api.airtable.com/v0`).

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s; the connection probe uses 5 s).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 429 ->
  `rate_limited` (retryable), 5xx/timeouts/connection errors/malformed JSON ->
  `upstream_unavailable` (retryable), 422 -> `upstream_error` with only the
  validated Airtable error type code, other 4xx -> `upstream_error`.
- Base ids (`^app[A-Za-z0-9]{10,32}$`) and record ids
  (`^rec[A-Za-z0-9]{10,32}$`) are validated; table names reject control
  characters and are percent-encoded. All path segments use `quote(value,
  safe="")`; query parameters are passed through `requests` params.
- `pageSize` and `maxRecords` are clamped to 1-100; results are bounded
  (~150k chars).
- The token never appears in results, descriptions, schemas, storage data or
  logs, and no account-specific state is cached on the plugin instance.

## Build

```bash
cd plugin_examples/airtable
python - <<'PY'
import zipfile
with zipfile.ZipFile("airtable.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
