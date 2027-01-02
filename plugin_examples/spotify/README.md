# Spotify connector plugin

A Spotify Web API connector that uses only the dependency-free SDK
(`mcp_plugin_sdk`), the Python standard library, and `requests`. It advertises
exactly one auth mode, `oauth` (Authorization Code + PKCE), and stores derived
tokens only in scoped **secrets**. No account-specific state is cached on the
plugin instance or in module globals.

## Tools

`id` arguments are 22-character base62 Spotify ids (`^[A-Za-z0-9]{22}$`). Track
URIs are `spotify:track:<22-char id>`. Entity-specific aliases (`track_id`,
`artist_id`, `album_id`, `playlist_id`) are accepted for the matching `id`.
Pagination `limit` values are clamped to their bound and `offset` must be >= 0.
Invalid input is rejected with `invalid_arguments` before any HTTP request.

| Tool | Kind | Arguments | Result |
| --- | --- | --- | --- |
| `whoami` | read | none | Safe `/me` profile: `id`, `display_name`, `email`, `product`, `country`, `followers` |
| `search` | read | `q` (1-500), `type` (comma subset of `track,artist,album,playlist`, default `track`), `limit` (1-50, default 20), `offset`, optional `market` | Curated per-type lists plus totals |
| `get_track` | read | `id` | Curated track |
| `get_artist` | read | `id` | Curated artist |
| `get_album` | read | `id` | Curated album |
| `list_artist_top_tracks` | read | `id`, optional `market` | `tracks` |
| `list_playlists` | read | `limit`, `offset` | `playlists`, `limit`, `offset`, `total`, `next` |
| `get_playlist` | read | `id`, optional `market` | Curated playlist |
| `list_playlist_items` | read | `id`, `limit` (1-100, default 50), `offset`, optional `market` | `items`, `limit`, `offset`, `total`, `next` |
| `create_playlist` | side-effecting | `name` (1-100), optional `description` (<=300), `public` (bool, default false), `collaborative` (bool, default false) | Curated playlist |
| `add_playlist_items` | side-effecting | `id`, `uris` (1-100 track URIs), optional `position` (>=0) | `snapshot_id` |
| `remove_playlist_items` | **DESTRUCTIVE**, side-effecting | `id`, `uris` (1-100 track URIs), optional `snapshot_id` (<=256) | `snapshot_id` |
| `list_saved_tracks` | read | `limit` (1-50), `offset`, optional `market` | `items`, `limit`, `offset`, `total`, `next` |
| `save_tracks` | side-effecting | `ids` (1-50 track ids) | `saved`, `count` |
| `remove_saved_tracks` | **DESTRUCTIVE**, side-effecting | `ids` (1-50 track ids) | `removed`, `count` |
| `list_recently_played` | read | `limit` (1-50), optional `after`/`before` ISO 8601 timestamps | `items`, `next`, optional `cursors` |
| `get_playback_state` | read | optional `market` | `playback` (null when 204/no active playback) |
| `list_devices` | read | none | `devices` |
| `play` | side-effecting control | optional `device_id`, `context_uri`, `uris` (1-100 track URIs), `offset`, `position_ms` | `ok` |
| `pause` | side-effecting control | optional `device_id` | `ok` |
| `skip_next` | side-effecting control | optional `device_id` | `ok` |
| `skip_previous` | side-effecting control | optional `device_id` | `ok` |
| `set_volume` | side-effecting control | `volume_percent` (0-100), optional `device_id` | `ok` |
| `set_shuffle` | side-effecting control | `state` (bool), optional `device_id` | `ok` |
| `set_repeat` | side-effecting control | `state` (`track`/`context`/`off`), optional `device_id` | `ok` |
| `seek` | side-effecting control | `position_ms` (>=0), optional `device_id` | `ok` |
| `transfer_playback` | side-effecting control | `device_ids` (1-50 non-empty strings), optional `play` (bool) | `ok` |

`remove_playlist_items` and `remove_saved_tracks` are marked **DESTRUCTIVE** in
their descriptions and cannot be undone. Playback control tools require Spotify
Premium and an active playback device. `play` rejects passing both `context_uri`
and `uris`; its `offset` accepts `{"position": N}`, `{"uri": "spotify:track:..."}`,
a track URI string, or a non-negative integer position. `create_playlist` fetches
`GET /me` at call time to discover the current user id before posting the new
playlist. Results are bounded to roughly 150k characters and error messages never
echo upstream response bodies, headers, or credentials.

## OAuth flow and stored keys

The core owns the browser redirect and single-use state; the plugin only builds
URLs, exchanges codes, and refreshes tokens:

1. `connect()` returns `connected` when a stored access token is present and not
   past `spotify_expires_at`. If the access token is expired (or absent) but a
   refresh token is present, it attempts a refresh: success returns `connected`,
   `invalid_grant` returns `oauth_required`, and a transient token-endpoint
   failure returns `auth_expired`. A rejected OAuth client configuration returns
   `error`. With no tokens it returns `oauth_required`.
2. `ping()` probes `GET /me` with a 5s timeout when a locally valid access token
   is present (`2xx` -> `connected`, `401/403` -> `auth_expired`, other failure
   -> `error`). Expired-but-refreshable -> `auth_expired`; no token ->
   `not_connected`.
3. `get_oauth_sign_in_url(state)` generates a PKCE verifier
   (`secrets.token_urlsafe(64)`), stores it in data at `pkce:{state}` with TTL
   600, and returns the authorize URL with `response_type=code`, `client_id`,
   `redirect_uri=ctx.callback_url`, `state`, S256 `code_challenge` /
   `code_challenge_method=S256`, and the scopes below.
4. `on_oauth_result(code, state)` reads and deletes the verifier, then POSTs
   form-encoded `grant_type=authorization_code`, `code`, `redirect_uri`,
   `code_verifier`, `client_id`, and `client_secret` only when stored at
   `core.oauth_client_secret`. Success stores derived tokens in secrets and
   returns `connected`; `400/401/403` -> `auth_expired`; network/`5xx`/malformed
   -> `error`.
5. `refresh()` POSTs `grant_type=refresh_token` with `refresh_token`,
   `client_id`, and optional `client_secret`. On success it writes a rotated
   refresh token before the new access token (keeping the existing refresh token
   if Spotify omits it) and returns `connected`. `invalid_grant` clears the dead
   derived tokens and returns `auth_expired`; client-configuration errors,
   network errors, `429`, and `5xx` return `error` without discarding the
   refresh token.

Scopes requested:

```text
user-read-private user-read-email playlist-read-private
playlist-read-collaborative playlist-modify-private playlist-modify-public
user-read-playback-state user-modify-playback-state
user-read-currently-playing user-read-recently-played
user-library-read user-library-modify
```

| Scope | Key | Purpose |
| --- | --- | --- |
| data | `pkce:{state}` | PKCE verifier, TTL 600 (deleted when the callback consumes it) |
| data | `oauth_credentials_hook` | presence/matching booleans only from `on_oauth_credentials_set` |
| secrets | `spotify_access_token` | bearer token for Web API calls |
| secrets | `spotify_refresh_token` | rotating refresh token |
| secrets | `spotify_expires_at` | absolute epoch seconds |

The reserved `core.oauth_client_id` and optional `core.oauth_client_secret` are
written by the core and read from `ctx.secrets` on each call. They are never
copied into tool results, schema/descriptions, data, or logs. Disconnect wipes
the derived `spotify_*` secrets while preserving the OAuth app credentials.

## Callback URL and endpoints

Supply `client_id` (and optionally `client_secret`) through the connect dialog
or `POST /api/plugins/spotify/connect`. The Spotify app's redirect URI must equal
`ctx.callback_url`, for example
`https://mcp.example.com/mcp/spotify/oauth/callback`.

All HTTP goes through one module-level `_http_request` helper with finite
timeouts: `API_TIMEOUT` 20s for Web API calls, `PROBE_TIMEOUT` 5s for the `ping`
probe, and `TOKEN_TIMEOUT` 10s for token exchange/refresh. Endpoint overrides are
read at call time:

| Variable | Default |
| --- | --- |
| `CUSTOM_MCP_SPOTIFY_AUTHORIZE_URL` | `https://accounts.spotify.com/authorize` |
| `CUSTOM_MCP_SPOTIFY_TOKEN_URL` | `https://accounts.spotify.com/api/token` |
| `CUSTOM_MCP_SPOTIFY_BASE_URL` | `https://api.spotify.com/v1` |

API failures map as: `401/403` -> non-retryable `auth_expired`; `404` ->
`not_found`; `429` -> retryable `rate_limited`; timeouts, connection errors,
`5xx`, and malformed JSON -> retryable `upstream_unavailable`; other `4xx` ->
non-retryable `upstream_error`. `204 No Content` / empty playback-control
responses succeed cleanly.

## Build and test

```bash
python - <<'PY'
import zipfile
from pathlib import Path

with zipfile.ZipFile("/tmp/opencode/spotify.zip", "w", zipfile.ZIP_DEFLATED) as archive:
    for name in ("manifest.json", "plugin.py", "README.md"):
        archive.write(Path("plugin_examples/spotify") / name, name)
print("wrote /tmp/opencode/spotify.zip")
PY

uv run pytest -q tests/unit/test_spotify_demo.py
uv run ruff check plugin_examples/spotify tests/unit/test_spotify_demo.py
uv run mypy tests/unit/test_spotify_demo.py
```

`tests/unit/test_spotify_demo.py` imports the module directly, drives the OAuth
sign-in/exchange against the loopback `MockOAuthProvider`, and monkeypatches the
single `_http_request` helper for every tool and failure branch. No real external
network is used.
