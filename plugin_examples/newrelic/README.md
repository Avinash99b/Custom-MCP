# New Relic plugin

Custom MCP plugin for New Relic using one **User API key** (`NRAK-...`, auth mode
`api_key`). It talks to NerdGraph (GraphQL) and the REST API v2 and exposes ~90 tools.

Create the key in New Relic: *API keys* -> *Create a key* -> type **User**. Connect with
`{"mode":"api_key","credentials":{"api_key":"NRAK-..."}}`. Connecting auto-detects the
US/EU data center (stored as `newrelic_region` in plugin data); override with `set_region`.

## Tools

| Area | Tools |
| --- | --- |
| Setup | `whoami`, `set_region`, `set_default_account`, `get_current_user`, `list_accounts` |
| Raw access | `nerdgraph_query` (read-only), `nerdgraph_mutation` (DESTRUCTIVE), `nerdgraph_introspect_type` |
| NRQL | `run_nrql`, `run_nrql_batch`, `list_event_types`, `list_event_attributes`, `list_metric_names`, `query_logs`, `get_data_ingest` |
| Entities | `search_entities`, `get_entity`, `get_entity_golden_metrics`, `get_related_entities`, `add_entity_tags`, `replace_entity_tags`, `delete_entity_tag_keys`, `delete_entity_tag_values`, `delete_entities`, `delete_agent_application` |
| APM (NRQL) | `apm_app_summary`, `apm_timeseries`, `apm_top_transactions`, `apm_recent_errors`, `apm_error_summary`, `get_trace_spans` |
| APM (REST v2) | `list_apm_applications`, `get_apm_application`, `update_apm_application`, `list_apm_application_hosts`, `get_apm_application_host`, `list_apm_application_instances`, `list_apm_metric_names`, `get_apm_metric_data`, `list_apm_deployments`, `create_apm_deployment`, `delete_apm_deployment`, `create_change_tracking_deployment` |
| Browser / mobile / key txns | `browser_summary`, `list_browser_applications`, `get_browser_application`, `list_mobile_applications`, `get_mobile_application`, `list_key_transactions`, `get_key_transaction` |
| Infra / K8s | `infra_host_summary`, `k8s_pod_status` |
| Synthetics | `list_synthetic_monitors`, `synthetics_results`, `create_synthetic_ping_monitor`, `update_synthetic_ping_monitor`, `delete_synthetic_monitor` |
| Alert policies | `list_alert_policies`, `get_alert_policy`, `create_alert_policy`, `update_alert_policy`, `delete_alert_policy` |
| Alert conditions | `list_nrql_conditions`, `get_nrql_condition`, `create_nrql_condition`, `update_nrql_condition`, `delete_alert_condition` |
| Muting rules | `list_muting_rules`, `get_muting_rule`, `create_muting_rule`, `update_muting_rule`, `delete_muting_rule` |
| Issues / notifications | `list_alert_issues`, `list_alert_incidents`, `list_alert_violations`, `list_alert_events`, `list_notification_destinations`, `list_notification_channels`, `list_workflows` |
| Dashboards | `list_dashboards`, `get_dashboard`, `create_dashboard`, `create_dashboard_from_nrql`, `update_dashboard`, `add_dashboard_widgets`, `delete_dashboard`, `create_dashboard_snapshot_url` |
| Workloads | `list_workloads` |

Tools that change or delete data say `DESTRUCTIVE` in their description. Most tools take an
optional `account_id`; if omitted the default account (or the only visible account) is used.
Anything not covered can be done with `nerdgraph_query` / `nerdgraph_mutation` after
`nerdgraph_introspect_type`.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the API key (written by the core, never returned) |
| data | `newrelic_region` | `US` or `EU` |
| data | `newrelic_default_account_id` | default account id |
| data | `newrelic_default_account_auto` | marks an auto-picked default |

## Environment overrides

`CUSTOM_MCP_NEWRELIC_REGION` (US/EU), `CUSTOM_MCP_NEWRELIC_GRAPHQL_URL`,
`CUSTOM_MCP_NEWRELIC_REST_URL` (read at call time; used by tests/proxies).

## Behaviour notes

- Results are capped (200 NRQL rows by default, ~150k characters per result).
- NRQL runs with a 15 s server timeout; every HTTP call has a finite timeout.
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 429 -> `rate_limited`,
  5xx/timeouts -> `upstream_unavailable` (retryable), NerdGraph `ACCESS_DENIED` -> `forbidden`.
- `update_dashboard` replaces the whole dashboard; prefer `add_dashboard_widgets`.

## Build

```bash
cd plugin_examples/newrelic
python - <<'PY'
import zipfile
with zipfile.ZipFile("newrelic.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
