# Slack plugin

Custom MCP plugin for Slack using one **bot token** (`xoxb-...`) or **user
token** (`xoxp-...`), auth mode `api_key`. It calls the Slack Web API
(`https://slack.com/api`) and exposes 22 tools for messages, channels, users,
reactions, files and user groups.

Create a token under *Settings & administration* -> *Manage apps* -> *OAuth &
Permissions* (bot) or use a user token, then connect with
`{"mode":"api_key","credentials":{"api_key":"xoxb-..."}}`. The token is sent only
as `Authorization: Bearer <token>`; it is never placed in the body or query
string.

## Tools

| Area | Tools |
| --- | --- |
| Identity | `whoami` (calls `auth.test`) |
| Messages | `post_message`, `reply_in_thread`, `update_message`, `delete_message` (DESTRUCTIVE), `get_permalink` |
| Channels | `list_channels`, `get_channel`, `create_channel`, `get_channel_history`, `get_thread_replies`, `set_channel_topic`, `invite_user` |
| Users | `list_users`, `get_user`, `get_user_profile`, `open_conversation`, `list_usergroups` |
| Reactions | `add_reaction`, `remove_reaction` |
| Files | `list_files`, `get_file_info` |

Key arguments:

- `post_message` / `reply_in_thread`: `channel`, `text`, optional `blocks`,
  `thread_ts` (required for `reply_in_thread`), `reply_broadcast`,
  `unfurl_links`, `unfurl_media`.
- `update_message`: `channel`, `ts`, plus `text` and/or `blocks`.
- `delete_message`: `channel`, `ts`.
- `list_channels`: `types` (comma-separated `public_channel`, `private_channel`,
  `mpim`, `im`), `limit` (max 1000), `cursor`, `exclude_archived`.
- `get_channel_history` / `get_thread_replies`: `limit` (max 200), `oldest`,
  `latest`, `cursor`.
- `list_users`: `limit` (max 500), `cursor`.
- `list_files`: optional `channel`, `user`, `types`; `limit` (max 200), `cursor`.
- `open_conversation`: exactly one of `channel` or `users` (1-8 user ids).

`delete_message` and other irreversible actions say **DESTRUCTIVE** in their
description. Channel/user/file ids, Slack `ts` timestamps and limits are validated
before any request is made.

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Slack token (written by the core, never returned) |

No other plugin data is written.

## Environment overrides

`CUSTOM_MCP_SLACK_BASE_URL` overrides the API base URL (default
`https://slack.com/api`). It is read at call time and is used by tests/proxies.

## Behaviour notes

- Slack returns HTTP 200 with `{"ok": false, "error": "..."}` for most failures.
  `ok` is always checked and mapped: auth errors -> `auth_expired`,
  `*_not_found` -> `not_found`, `ratelimited` -> `rate_limited` (retryable),
  other errors -> `upstream_error`.
- HTTP 401/403 -> `auth_expired`, 429 -> `rate_limited` (retryable),
  5xx/timeouts/network -> `upstream_unavailable` (retryable).
- Every HTTP call has a 20 s timeout and results are capped (~150k characters).
- Slack `ts` and timestamp values are always returned as strings.
- `connect()`/`ping()` call `auth.test` and report `connected`, `auth_expired` or
  `error` accordingly.

## Build

```bash
cd plugin_examples/slack
python - <<'PY'
import zipfile
with zipfile.ZipFile("slack.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```