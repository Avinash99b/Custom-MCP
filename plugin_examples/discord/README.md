# Discord plugin

Custom MCP plugin for **Discord** using a **bot token** (auth mode `api_key`).
It sends `Authorization: Bot <token>` to the Discord API v10 and exposes 14
tools.

## Setup

1. Create a Discord application and bot at
   <https://discord.com/developers/applications>, then copy the **bot token**.
2. Enable the intents the bot needs on the *Bot* page:
   - **Message Content Intent** (privileged) to read message `content` in
     `list_channel_messages` and `get_channel_message`, and to send text.
   - **Server Members Intent** (privileged) to use `list_guild_members` and
     `get_guild_member`.
3. Invite the bot to your server with the permissions you need, for example
   `VIEW_CHANNEL`, `READ_MESSAGE_HISTORY`, `SEND_MESSAGES`, `ADD_REACTIONS` and
   `MANAGE_MESSAGES` (only needed to delete other users' messages).
4. Connect the plugin with
   `{"mode":"api_key","credentials":{"api_key":"<bot token>"}}`.

The base URL defaults to `https://discord.com/api/v10`; set
`CUSTOM_MCP_DISCORD_BASE_URL` to target a proxy or test server. The value is
read on every call.

## Tools

| Area | Tools |
| --- | --- |
| Identity | `whoami` |
| Guilds | `list_guilds`, `get_guild`, `list_guild_roles` |
| Channels | `list_guild_channels`, `get_channel` |
| Members | `list_guild_members`, `get_guild_member` |
| Messages | `list_channel_messages`, `get_channel_message`, `send_message`, `edit_message`, `delete_message` |
| Reactions | `add_reaction` |

`delete_message` is **DESTRUCTIVE** and cannot be undone. `send_message`,
`edit_message` and `add_reaction` are side-effecting. `edit_message` can only
edit messages authored by the bot.

Arguments and bounds:

- All guild, channel, user and message IDs are Discord snowflake strings
  (`^[0-9]{1,32}$`).
- `list_guilds`: `limit` 1-200 (default 100), optional `before`/`after`.
- `get_guild`: optional `with_counts` boolean.
- `list_guild_members`: `limit` 1-1000 (default 100), optional `after`.
- `list_channel_messages`: `limit` 1-100 (default 50), at most one of
  `before`, `after` or `around`.
- `send_message`: `content` required (1-2000 chars), optional `tts` and `nonce`
  (<=25 chars).
- `edit_message`: `content` required (1-2000 chars).
- `add_reaction`: `emoji` (Unicode emoji or `name:id` custom emoji), safely
  URL-encoded in the path.

Message responses are curated to safe fields (id, channel/guild id, author
summary, content, timestamps, mentions, attachments and embeds).

## Stored keys

| Namespace | Key | Purpose |
| --- | --- | --- |
| secrets | `core.api_key` | the Discord bot token (written by the core, never returned) |

## Environment overrides

`CUSTOM_MCP_DISCORD_BASE_URL` - API base URL, read at call time (default
`https://discord.com/api/v10`).

## Behaviour notes

- Every HTTP call carries a finite timeout (20 s; the connection probe
  `GET /users/@me` uses 5 s).
- Status mapping: 401/403 -> `auth_expired`, 404 -> `not_found`, 429 ->
  `rate_limited` (retryable), timeouts/connection errors/5xx/malformed JSON ->
  `upstream_unavailable` (retryable), other 4xx -> `upstream_error`.
- Tokens must be non-empty and contain no CR/LF (header-injection guard).
- Path segments are validated and percent-encoded; `limit` is clamped to the
  documented maximum; results are bounded (~150k chars).
- Raw upstream error bodies and the bot token never appear in results,
  descriptions, schemas, storage data or logs.

## Build

```bash
cd plugin_examples/discord
python - <<'PY'
import zipfile
with zipfile.ZipFile("discord.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("manifest.json", "plugin.py", "README.md"):
        z.write(f, f)
PY
```
