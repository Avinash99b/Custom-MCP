# GitLab plugin

Custom MCP plugin for GitLab using one **personal, project or group access
token** (auth mode `api_key`). It talks to the GitLab REST API (`/api/v4`) and
exposes 24 tools covering projects, issues, merge requests, branches, pipelines,
repository files and search.

Create a token in GitLab: *Preferences* -> *Access Tokens* (or a project/group
*Settings* -> *Access Tokens*). Grant at least `read_api`; add `api` for the
write tools. Connect with
`{"mode":"api_key","credentials":{"api_key":"glpat-..."}}`.

The token is sent only as the `PRIVATE-TOKEN` header and is never returned.
Connecting and pinging call `GET /user`.

## Tools

| Area | Tools |
| --- | --- |
| User / projects | `whoami`, `list_projects`, `get_project`, `list_project_members` |
| Issues | `list_issues`, `get_issue`, `create_issue`, `update_issue`, `close_issue` |
| Merge requests | `list_merge_requests`, `get_merge_request`, `create_merge_request`, `update_merge_request`, `merge_merge_request` (DESTRUCTIVE) |
| Branches | `list_branches`, `create_branch` |
| Pipelines | `list_pipelines`, `get_pipeline`, `list_pipeline_jobs`, `retry_pipeline_job` |
| Repository files | `get_file`, `create_or_update_file`, `delete_file` (DESTRUCTIVE) |
| Search | `search` (scopes `projects`, `issues`, `merge_requests`, `blobs`) |

Tools that change or delete data say `DESTRUCTIVE` in their description.
`close_issue` and `retry_pipeline_job` are side effects but not destructive.

## Project identifiers

Every tool that operates on a project takes a `project` argument. It may be a
numeric id (`123`) or a namespaced path (`group/project`). The whole value is
URL-encoded (so `/` becomes `%2F`) and validated, so it cannot reshape the
request. The same is done for git branches and file paths.

## Arguments and pagination

List tools accept `page` (1-based) and `per_page` (1-100, default 20; clamped to
100). List filters mirror the GitLab API (`state`, `labels`, `search`, `ref`,
`status`, `order_by`, `sort`, ...). Every tool's schema is a strict object with
`additionalProperties: false`.

## Status mapping

| Upstream | Result |
| --- | --- |
| `2xx` | success |
| `401` / `403` | `auth_expired` (non-retryable) |
| `404` | `not_found` |
| `409` | `conflict` |
| `429` | `rate_limited` (retryable) |
| timeout / connection error / `5xx` | `upstream_unavailable` (retryable) |
| other `4xx` | `upstream_error` |

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the access token (written by the core, never returned) |

This plugin stores no other data.

## Environment overrides

`CUSTOM_MCP_GITLAB_BASE_URL` — override the API root (read at call time). The
default is `https://gitlab.com/api/v4`; set it for a self-hosted GitLab, e.g.
`https://gitlab.example.com/api/v4`.

## Behaviour notes

- Every HTTP call has a finite timeout (20 s for tool calls, 5 s for the probe).
- Results are capped at ~150k characters and file contents at 200k characters
  (flagged with `truncated`).
- `create_or_update_file` uses `POST` to create and `PUT` to update; set
  `update=true` when modifying an existing file.

## Build

```bash
cd plugin_examples/gitlab
python - <<'PY'
import zipfile
with zipfile.ZipFile("gitlab.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```