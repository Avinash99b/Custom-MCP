# Northflank plugin

Custom MCP plugin for [Northflank](https://northflank.com) using one **API token**
(auth mode `api_key`). It talks to the Northflank REST API v1
(`https://api.northflank.com/v1`) and exposes 32 tools covering projects,
services, deployments, builds, jobs, secret groups, registries, plans, regions,
BYOC nodes and domains.

Create the token under *Team settings -> API -> Tokens* (an API role with the
needed permissions must exist first). Connect with
`{"mode":"api_key","credentials":{"api_key":"<token>"}}`. The plugin sends
`Authorization: Bearer <token>` and `Content-Type: application/json`.

## Tools

| Area | Tools |
| --- | --- |
| Meta | `whoami` |
| Projects | `list_projects`, `get_project`, `create_project`, `delete_project` (DESTRUCTIVE) |
| Services | `list_services`, `get_service`, `update_service`, `delete_service` (DESTRUCTIVE), `scale_service`, `pause_service`, `resume_service`, `restart_service` |
| Deployments | `list_deployments`, `get_deployment`, `deploy_service` |
| Builds | `list_builds`, `get_build`, `trigger_build`, `cancel_build` (DESTRUCTIVE) |
| Jobs | `list_jobs`, `get_job`, `run_job`, `list_job_runs` |
| Secrets | `list_secrets`, `create_secret`, `delete_secret` (DESTRUCTIVE) |
| Integrations | `list_registries` |
| Reference | `list_plans`, `list_regions` |
| BYOC / domains | `list_nodes`, `list_domains` |

Path ids (`project_id`, `service_id`, `job_id`, `secret_id`, `build_id`,
`cluster_id`) must match `^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$` and are quoted with
`urllib.parse.quote(value, safe="")` before being placed in the URL.

List tools accept `per_page` (default 50, max 100), `page` and `cursor`; the
upstream `pagination` block (`hasNextPage`, `cursor`, `count`) is passed through.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Northflank API token (written by the core, never returned) |

## Environment overrides

`CUSTOM_MCP_NORTHFLANK_BASE_URL` overrides the API base URL (read at call time;
used by tests and proxies). The default is `https://api.northflank.com/v1`.

## Behaviour notes

- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 409 ->
  `conflict`, 429 -> `rate_limited` (retryable), timeout/connection/5xx ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`.
- `connect()`/`ping()` issue a cheap `GET /projects?per_page=1`; 2xx is
  `connected`, 401/403 is `auth_expired`, 5xx/network is `error`.
- Every HTTP call goes through one helper (`_request`) with a finite timeout
  (20 s for tools, 5 s for the health probe).
- Results are capped at ~150k characters; list results are truncated to the
  requested page size.
- **Secret hygiene:** `list_secrets` and `create_secret` return group metadata
  only. The plaintext `secrets` payload (and any `variables`/`files`/`data`
  siblings) is stripped from every result. Never pass secret values anywhere
  except to Northflank.
- `update_service` sends a raw PATCH body via its `patch` argument because the
  body is large and type-specific (`service_type` selects the route:
  `deployment`, `build` or `combined`). Maps/arrays that you send replace the
  whole value server-side.

## Caveat: "stop deployment"

Northflank has no standalone "stop deployment" endpoint. A deployment service is
the deployable unit, so stopping a running deployment is done by pausing the
service. This plugin therefore exposes `pause_service` (Northflank's stop
action), `resume_service` and `restart_service` instead of a `stop_deployment`
tool. To scale a service to zero instead, call `scale_service` with
`instances: 0`.

## Verified API paths

All paths below were confirmed against `https://api.northflank.com/v1/swagger-json`:

- `GET/POST /projects`, `GET/DELETE /projects/{projectId}`
- `GET /projects/{projectId}/services`, `GET/DELETE /projects/{projectId}/services/{serviceId}`
- `PATCH /projects/{projectId}/services/{serviceType}/{serviceId}` for `serviceType` in
  `deployment|build|combined`
- `POST /projects/{projectId}/services/{serviceId}/{build|deployment|scale|pause|resume|restart}`
- `GET /projects/{projectId}/services/{serviceId}/deployments`
- `GET/POST /projects/{projectId}/services/{serviceId}/deployment`
- `GET/POST /projects/{projectId}/services/{serviceId}/build`, `GET/DELETE .../build/{buildId}`
- `GET/POST /projects/{projectId}/jobs`, `GET /projects/{projectId}/jobs/{jobId}`
- `GET/POST /projects/{projectId}/jobs/{jobId}/runs`
- `GET/POST /projects/{projectId}/secrets`, `DELETE /projects/{projectId}/secrets/{secretId}`
- `GET /integrations/registries`, `GET /plans`, `GET /regions`
- `GET /cloud-providers/clusters/{clusterId}/nodes`, `GET /domains`

## Build

```bash
cd plugin_examples/northflank
python - <<'PY'
import zipfile
with zipfile.ZipFile("northflank.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```