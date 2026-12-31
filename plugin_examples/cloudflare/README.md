# Cloudflare plugin

Custom MCP plugin for **Cloudflare** using a Cloudflare **API token** (auth
mode `api_key`). It sends `Authorization: Bearer <token>` to the Cloudflare API
v4 and exposes 13 tools.

Create a scoped API token in the Cloudflare dashboard (*My Profile* -> *API
Tokens* -> *Create Token*) with the permissions your tools need (for example
Zone read, DNS edit, Cache purge, Account Workers read) and connect with
`{"mode":"api_key","credentials":{"api_key":"<token>"}}`.

The base URL defaults to `https://api.cloudflare.com/client/v4`; set
`CUSTOM_MCP_CLOUDFLARE_BASE_URL` to override it. The value is read on every
call.

## Tools

| Area | Tools |
| --- | --- |
| Token | `whoami` |
| Accounts | `list_accounts`, `list_workers` |
| Zones | `list_zones`, `get_zone` |
| DNS | `list_dns_records`, `get_dns_record`, `create_dns_record`, `update_dns_record`, `delete_dns_record` |
| Cache | `purge_cache` |
| Zone settings | `list_zone_settings`, `get_zone_setting` |

`whoami` verifies the stored token with `GET /user/tokens/verify` and reports
only whether a token is stored, whether verification succeeded, the token
status (for example `active`) and the API base URL. It never returns any part
of the token.

`list_accounts`, `list_zones`, `list_dns_records` and `list_workers` accept
`page` (default 1) and `per_page` (1-50, default 25, clamped defensively) and
return `pagination` plus `next_page` derived from Cloudflare's `result_info`.
Raw response headers and raw upstream error text are never returned.

`list_zones` accepts optional `name` and `account_id` filters. `list_dns_records`
accepts optional `type` and `name` filters.

`create_dns_record` requires `zone_id`, `type`, `name` and `content`; optional
fields are `ttl` (1 for automatic or 60-86400 seconds), `proxied` and `priority`
(0-65535). `update_dns_record` sends a `PATCH` with any provided subset of
`type`, `name`, `content`, `ttl`, `proxied` and `priority`; at least one field
is required.

`delete_dns_record` and `purge_cache` are **DESTRUCTIVE** (irreversible).
`purge_cache` requires `zone_id` and exactly one selector: `purge_everything:
true`, `files` (1-500 URLs, max 4096 characters each), or `tags` (1-500 tags,
max 1024 characters each). Combining selectors is rejected before any network
request.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Cloudflare API token (written by the core, never returned) |

## Environment overrides

`CUSTOM_MCP_CLOUDFLARE_BASE_URL` - API base URL, read at call time (default
`https://api.cloudflare.com/client/v4`).

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s; the connection probe uses 5 s).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 429 ->
  `rate_limited` (retryable), timeouts/connection errors/5xx -> 
  `upstream_unavailable` (retryable), malformed JSON or malformed envelope ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`.
  Cloudflare `success: false` on a 2xx response maps to `upstream_error`; only
  numeric error codes are included, never raw upstream error messages.
- Zone, account, DNS record and setting identifiers are validated and
  percent-encoded with `quote(value, safe="")`; `per_page` is clamped to 50;
  results are bounded (~150k chars).
- The API token never appears in results, descriptions, schemas, storage or logs.

## Build

```bash
cd plugin_examples/cloudflare
python - <<'PY'
import zipfile
with zipfile.ZipFile("/tmp/opencode/cloudflare.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
