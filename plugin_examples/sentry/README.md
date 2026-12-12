# Sentry plugin

Custom MCP plugin for **Sentry** using a Sentry **auth token** (auth mode
`api_key`). It sends `Authorization: Bearer <token>` to the Sentry API v0 and
exposes 22 tools.

Create a token in Sentry: *Settings* -> *Auth Tokens* -> *Create New Token*
(user token), or use an **organization auth token**. Connect with
`{"mode":"api_key","credentials":{"api_key":"<token>"}}`.

The base URL defaults to `https://sentry.io/api/0`; set
`CUSTOM_MCP_SENTRY_BASE_URL` to target a self-hosted Sentry instance. The value
is read on every call.

## Tools

| Area | Tools |
| --- | --- |
| Account | `whoami`, `list_organizations` |
| Projects | `list_projects`, `get_project` |
| Teams | `list_teams`, `get_team` |
| Members | `list_organization_members` |
| Issues | `list_issues`, `get_issue`, `update_issue`, `list_issue_events`, `get_issue_event` |
| Releases | `list_releases`, `get_release`, `create_release`, `delete_release` |
| Keys / DSNs | `list_project_keys`, `list_dsns` |
| Alerting | `list_alert_rules` |
| Cron monitors | `list_monitors`, `get_monitor` |
| Repositories | `list_organization_repos` |

`delete_release` is **DESTRUCTIVE** (irreversible). `update_issue` and
`create_release` are side-effecting but reversible: status changes can be undone
and a release is upserted by version.

`list_issues` accepts an optional `project_slug`, a Sentry `query` (defaults to
Sentry's `is:unresolved`), a `statsPeriod` window (`24h`, `14d`, ...), a `limit`
(1-100, default 25) and a `cursor`. Paginated tools return a `next_cursor` field
parsed from the `Link` response header; pass it back as `cursor` for the next
page. The raw `Link` header is never returned.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Sentry auth token (written by the core, never returned) |

## Environment overrides

`CUSTOM_MCP_SENTRY_BASE_URL` - API base URL, read at call time (default
`https://sentry.io/api/0`); also useful for self-hosted Sentry.

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s; the connection probe uses 5 s).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 409 ->
  `conflict`, 429 -> `rate_limited` (retryable), timeouts/connection errors/5xx ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`, malformed
  JSON -> `upstream_unavailable`.
- Organization/project/team/issue/version path segments are validated and
  percent-encoded; `limit` is clamped to 100; results are bounded (~150k chars).
- The auth token never appears in results, descriptions, schemas, storage or logs.

## Build

```bash
cd plugin_examples/sentry
python - <<'PY'
import zipfile
with zipfile.ZipFile("sentry.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
