# Jira plugin

Custom MCP plugin for **Jira Cloud** using an API token (auth mode `api_key`).
It talks to the Jira Cloud REST API v3 (`/rest/api/3/...`) and the Jira Software
Agile API (`/rest/agile/1.0/...`) and exposes 14 tools.

## Credential setup

Jira Cloud needs three pieces of information: your site URL, the Atlassian
account email, and an API token. The plugin accepts them as one combined
`core.api_key` value:

```text
https://your-site.atlassian.net|email@example.com|api_token
```

1. Create an API token in your Atlassian account:
   <https://id.atlassian.com/manage-profile/security/api-tokens>.
2. Connect with:

   ```bash
   curl -sS -X POST -H "Authorization: Bearer $MCP_SECRET" \
     -H "Content-Type: application/json" \
     -d '{"mode":"api_key","credentials":{"api_key":"https://your-site.atlassian.net|email@example.com|api_token"}}' \
     "$BASE_URL/api/plugins/jira/connect"
   ```

The credential is split on `|` into exactly three non-empty parts; surrounding
whitespace is stripped. The site URL must be an absolute `http(s)` URL without
query/fragment/userinfo (a trailing slash is stripped), the email must look
like an email address, and the token must be non-empty. No default site URL is
assumed: the site URL is always taken from the stored credential.

Every request sends:

```text
Authorization: Basic base64(email:api_token)
Accept: application/json
```

Required Jira permissions depend on the tools you call: browse projects and
issues, create/edit/delete issues and comments, transition issues, and browse
boards/sprints for the Agile tools.

## Tools

| Tool | Arguments | Result |
| --- | --- | --- |
| `whoami` | none | `{"accountId", "displayName", "emailAddress", "active", "timeZone"}` |
| `search_issues` | `jql` (optional, 1-2000), `startAt` (>=0), `maxResults` (1-100, default 50), `fields` (optional comma list) | `{"issues": [...], "count", "startAt", "maxResults", "total"}` |
| `get_issue` | `issue_key` (key like `PROJ-123` or numeric id), `fields` (optional) | `{"issue": {key, id, summary, description, status, priority, assignee, issueType, created, updated}}` |
| `create_issue` | `project_key`, `issue_type`, `summary` (required); `description`, `priority`, `labels`, `assignee_account_id` (optional) | `{"id", "key", "self"}` |
| `update_issue` | `issue_key` + at least one of `summary`, `description`, `priority`, `labels`, `assignee_account_id` | `{"key", "updated", "updated_fields"}` |
| `delete_issue` | `issue_key`, optional `deleteSubtasks` | `{"deleted": true, "key", "deleteSubtasks"}` |
| `add_comment` | `issue_key`, `body` (1-10000) | `{"id", "created", "author"}` |
| `list_comments` | `issue_key`, `startAt`, `maxResults` | `{"comments": [...], "count", "startAt", "maxResults", "total"}` |
| `list_projects` | `query` (optional, 1-200), `startAt`, `maxResults` | `{"projects": [...], "count", "startAt", "maxResults", "total", "isLast"?}` |
| `get_project` | `project_key` (key or numeric id) | `{"project": {id, key, name, description, projectTypeKey, simplified, archived, lead}}` |
| `list_transitions` | `issue_key` | `{"transitions": [{id, name, to, hasScreen}], "count"}` |
| `transition_issue` | `issue_key`, `transition_id`, optional `comment` | `{"transitioned": true, "issue_key", "transition_id"}` |
| `list_boards` | `startAt`, `maxResults`, optional `project_key`, `name` | `{"boards": [{id, name, type}], "count", "startAt", "maxResults", "total", "isLast"?}` |
| `list_sprints` | `board_id`, `startAt`, `maxResults`, optional `state` (`active`/`future`/`closed`) | `{"sprints": [{id, name, state, startDate, endDate, completeDate}], "count", "startAt", "maxResults", "total", "isLast"?}` |

`delete_issue` is **DESTRUCTIVE** and cannot be undone. `create_issue`,
`update_issue`, `add_comment` and `transition_issue` are side-effecting writes.
`whoami`, searches, reads, listings and transition discovery are read-only.

Jira Cloud API v3 stores rich text as Atlassian Document Format (ADF). The
plugin converts plain-text `description`, comment `body` and transition
`comment` inputs to a minimal valid ADF document, and flattens ADF comment and
description bodies back to plain text in results.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | combined `site_url\|email\|api_token` credential (written by the core, never returned) |

The plugin stores no data keys and keeps no in-memory credential state.

## Environment overrides

None. The Jira site base URL is part of the combined credential and is derived
from it on every call.

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s; the connection probe
  `GET /rest/api/3/myself` uses 5 s).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 409 ->
  `conflict`, 429 -> `rate_limited` (retryable), timeouts/connection errors/5xx
  -> `upstream_unavailable` (retryable), other 4xx -> `upstream_error`,
  malformed JSON -> `upstream_unavailable` (retryable). Raw upstream error
  bodies are never echoed.
- Issue keys, project keys/ids, board ids and transition ids are validated and
  percent-encoded; `maxResults` is clamped to 100; results are bounded
  (~150k chars).
- The credential, email, token and Authorization header never appear in
  results, descriptions, schemas, storage data or logs.

## Build

```bash
cd plugin_examples/jira
python - <<'PY'
import zipfile
with zipfile.ZipFile("/tmp/opencode/jira.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
