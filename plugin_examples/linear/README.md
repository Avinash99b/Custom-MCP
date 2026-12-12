# Linear plugin

Custom MCP plugin for Linear using one **personal API key** (auth mode `api_key`).
It talks to the Linear GraphQL API (`https://api.linear.app/graphql`) and exposes
22 tools covering teams, users, issues, comments, projects, cycles, workflow
states, labels, relations and issue search.

Create the key in Linear: *Settings* -> *API* -> *Personal API keys* -> *Create
key*. Connect with
`{"mode":"api_key","credentials":{"api_key":"lin_api_..."}}`.

## Authentication

Linear personal API keys are sent **verbatim** as the `Authorization` header
(`Authorization: <key>`, no `Bearer` prefix), which is the documented scheme for
personal keys. Linear also accepts `Authorization: Bearer <token>` for OAuth
access tokens, but this plugin only handles personal keys and sends the stored
value unchanged. The key is read from `ctx.secrets["core.api_key"]` and is never
returned in a result, description, schema, storage value or log line.

## Tools

| Area | Tools |
| --- | --- |
| Connection | `whoami` |
| Teams | `list_teams`, `get_team` |
| Users | `list_users`, `get_user` |
| Issues | `list_issues`, `get_issue`, `create_issue`, `update_issue`, `archive_issue` |
| Comments | `create_comment`, `list_comments` |
| Projects | `list_projects`, `get_project`, `create_project` |
| Cycles / states / labels | `list_cycles`, `list_workflow_states`, `list_labels`, `create_label`, `add_issue_label` |
| Relations / search | `list_issue_relations`, `search_issues` |

`archive_issue` is marked **DESTRUCTIVE** (it hides the issue from normal views);
`create_issue`, `update_issue`, `create_comment`, `create_project`, `create_label`
and `add_issue_label` all write to Linear.

List tools take `first` (page size, 1-100, default 50) and `after`
(`page_info.end_cursor` from the previous page); results are shaped as
`{"items": [...], "page_info": {"has_next_page": ..., "end_cursor": ...}}`.
`list_issues` accepts a raw Linear `IssueFilter` object through `filter`
(e.g. `{"team":{"id":{"eq":"<team id>"}}}`).

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the personal API key (written by the core, never returned) |

This plugin stores no data keys of its own.

## Environment overrides

`CUSTOM_MCP_LINEAR_GRAPHQL_URL` overrides the GraphQL endpoint (read at call
time; used by tests and proxies).

## Behaviour notes

- Every HTTP call has a finite timeout (20 s tools, 5 s connect/ping probe).
- Linear reports most errors as HTTP 200 with a top-level `errors` array; that is
  detected and mapped. `not_found` is returned for entity-not-found patterns,
  otherwise `upstream_error` (non-retryable).
- Status mapping: `401`/`403` -> `auth_expired`, `404` -> `not_found`, `429` ->
  `rate_limited` (retryable), `5xx`/timeouts -> `upstream_unavailable`
  (retryable), other `4xx` -> `upstream_error`.
- Page sizes are bounded to 100; ids are validated (`^[A-Za-z0-9_-]{1,64}$`)
  before use and every value is sent as a GraphQL variable.

## Build

```bash
cd plugin_examples/linear
python - <<'PY'
import zipfile
with zipfile.ZipFile("linear.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
