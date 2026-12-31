# PagerDuty plugin

Custom MCP plugin for **PagerDuty** using a PagerDuty **REST API key** (auth mode
`api_key`). It sends `Authorization: Token token=<api_key>` to the PagerDuty
REST API v2 and exposes 16 tools.

Create a REST API key in PagerDuty: *Integrations* -> *API Access Keys* ->
*Create New API Key* (select the required read/write permissions). Connect with
`{"mode":"api_key","credentials":{"api_key":"<key>"}}`.

The base URL defaults to `https://api.pagerduty.com`; set
`CUSTOM_MCP_PAGERDUTY_BASE_URL` to target a proxy or test endpoint. The value is
read on every call.

## Tools

| Area | Tools |
| --- | --- |
| Account | `whoami` |
| Incidents | `list_incidents`, `get_incident`, `create_incident`, `update_incident`, `acknowledge_incident`, `resolve_incident` |
| Services | `list_services`, `get_service` |
| Users | `list_users`, `get_user` |
| Schedules | `list_schedules`, `get_schedule` |
| On-calls | `list_oncalls` |
| Escalation policies | `list_escalation_policies` |
| Teams | `list_teams` |

`create_incident`, `update_incident`, `acknowledge_incident` and
`resolve_incident` are **side-effecting**: they create or change real incidents
and can page on-call responders. There are no delete tools because the PagerDuty
REST API does not expose incident deletion.

Incident status changes (`acknowledge_incident`, `resolve_incident`, and the
`status` field of `update_incident`) use the standard REST API v2 endpoint
`PUT /incidents/{id}` with a body such as
`{"incident":{"type":"incident_reference","status":"acknowledged"}}`.

### From header on write tools

PagerDuty requires a `From` header containing a valid PagerDuty user email on
write requests. All four write tools accept an optional `from_email` argument
(validated as a basic email address). When `from_email` is omitted, the plugin
calls `GET /users/me` at call time, takes the current user's `email` and uses it
for the `From` header; the value is never cached on the instance. If that lookup
is denied or returns no valid email, the tool fails with a clear error and tells
the caller to supply `from_email` explicitly. Explicitly provided `from_email`
values skip the lookup.

### Pagination and filters

List tools accept `limit` (1-100, default 25) and `offset` (default 0) and return
the collection plus `count`, `more` and `offset`. `list_incidents` accepts
`statuses`, `urgencies`, `service_ids`, `team_ids`, `since` and `until`;
`list_oncalls` accepts `schedule_ids`, `escalation_policy_ids`, `since`, `until`
and `earliest`.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the PagerDuty REST API key (written by the core, never returned) |

No other storage or secret keys are used. The plugin does not cache account
state on the instance.

## Environment overrides

`CUSTOM_MCP_PAGERDUTY_BASE_URL` - API base URL, read at call time (default
`https://api.pagerduty.com`).

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s; the connection probe uses 5 s).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 409 ->
  `conflict`, 429 -> `rate_limited` (retryable), timeouts/connection errors/5xx ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`, malformed
  JSON -> `upstream_unavailable`.
- Resource ids are validated and percent-encoded; `limit` is clamped to 100;
  results are bounded (~150k chars).
- The API key never appears in results, descriptions, schemas, storage data or
  logs. `whoami` returns the current user's own id, name and email only.

## Build

```bash
cd plugin_examples/pagerduty
python - <<'PY'
import zipfile
with zipfile.ZipFile("/tmp/opencode/pagerduty.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
