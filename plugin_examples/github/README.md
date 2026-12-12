# GitHub plugin

Custom MCP plugin for GitHub using a **personal access token** (classic or
fine-grained), auth mode `api_key`. It exposes the GitHub REST API v3 across
repositories, issues, pull requests, branches, file contents, commits, search,
Actions, releases and notifications.

Create a token at <https://github.com/settings/tokens>. Grant only the scopes
(or fine-grained permissions) you need, e.g. `repo` for private repositories,
`workflow` to dispatch Actions, `notifications` to read notifications. Connect
with:

```json
{"mode":"api_key","credentials":{"api_key":"ghp_..."}}
```

The token is sent as `Authorization: Bearer <token>` together with
`Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28` and a
`User-Agent`. It is stored by the core at `core.api_key` and never returned.

## Tools (27)

| Area | Tools |
| --- | --- |
| User / repos | `get_authenticated_user`, `list_repositories`, `get_repository` |
| Issues | `list_issues`, `get_issue`, `create_issue`, `update_issue`, `add_issue_comment`, `list_issue_comments` |
| Pull requests | `list_pull_requests`, `get_pull_request`, `create_pull_request`, `merge_pull_request` (DESTRUCTIVE) |
| Branches / files | `list_branches`, `get_file_contents`, `create_or_update_file`, `delete_file` (DESTRUCTIVE) |
| Commits | `list_commits`, `get_commit` |
| Search | `search_repositories`, `search_code`, `search_issues` |
| Actions | `list_workflow_runs`, `dispatch_workflow` |
| Releases / notifications | `list_releases`, `create_release`, `list_notifications` |

Notes:

- `get_authenticated_user` returns profile fields only, never the token.
- `get_file_contents` decodes base64 content to UTF-8 and returns the blob
  `sha`; directory paths return an entry listing instead.
- `create_or_update_file` base64-encodes `content` automatically. Pass the
  current blob `sha` to update an existing file; omit it to create a new one.
- `merge_pull_request` and `delete_file` are irreversible and say
  `DESTRUCTIVE` in their descriptions.
- List tools are paginated: `page` (1-based) and `per_page` (1-100, default 30;
  notifications default 50). Results are curated and bounded.
- `get_commit` caps changed files at 300; file content is capped at 200k chars.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the GitHub token (written by the core, never returned) |

This plugin stores no other data. It keeps no in-memory caches.

## Environment overrides

`CUSTOM_MCP_GITHUB_BASE_URL` overrides the API root (default
`https://api.github.com`; read at call time, used by tests and proxies).

## Behaviour notes

- Every HTTP call has a finite timeout (20 s; the health probe uses 5 s).
- Status mapping: 2xx success; 401/403 -> `auth_expired`; 404 -> `not_found`;
  422 -> `upstream_error` with a short GitHub message; 429 -> `rate_limited`
  (retryable); timeout/connection/5xx -> `upstream_unavailable` (retryable).
- `connect()` / `ping()` call `GET /user`.
- Owner, repo, refs, numbers and file-path segments are validated and quoted
  with `urllib.parse.quote(value, safe="")`; line breaks are rejected.

## Build

```bash
cd plugin_examples/github
python - <<'PY'
import zipfile
with zipfile.ZipFile("github.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```