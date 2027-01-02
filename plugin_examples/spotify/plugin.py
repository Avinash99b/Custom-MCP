"""Spotify connector plugin (Spotify OAuth 2.0 authorization code + PKCE).

The host loads this module as the isolated package ``mcp_plugin_spotify`` and
resolves ``SpotifyPlugin`` from the manifest entry ``plugin:SpotifyPlugin``. It
advertises only ``oauth`` auth and exposes read, library, playlist, and playback
control tools backed by the Spotify Web API.

The core drives the OAuth flow:

1. ``connect()`` reports ``oauth_required`` until a valid access token is stored.
2. ``get_oauth_sign_in_url(state)`` mints a PKCE ``code_verifier``, stores it in
   scoped data under ``pkce:{state}`` with a 600 second TTL, and returns the
   Spotify authorize URL carrying the S256 ``code_challenge``.
3. ``on_oauth_result(code, state)`` exchanges the code (plus verifier and the
   core-stored client secret when present) for tokens and stores the derived
   values in **secrets** under non-reserved names.
4. ``refresh()`` rotates the stored refresh token and reports ``connected``.

No token, verifier, code, or client secret is ever copied into a tool result, a
log line, or plugin data. Every upstream HTTP call goes through the single
module-level :func:`_http_request` helper so a test can monkeypatch one symbol.
No account-specific state is kept on the plugin instance or in module globals;
credentials are read from ``ctx.secrets`` on every call.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets as _secrets
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlencode

import requests

from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    Status,
    Tool,
    ToolResult,
)

#: Reserved scoped keys the core writes before calling ``on_oauth_credentials_set``.
CORE_OAUTH_CLIENT_ID = "core.oauth_client_id"
CORE_OAUTH_CLIENT_SECRET = "core.oauth_client_secret"

#: Non-reserved scoped secret keys holding the derived OAuth material.
ACCESS_TOKEN_KEY = "spotify_access_token"
REFRESH_TOKEN_KEY = "spotify_refresh_token"
EXPIRES_AT_KEY = "spotify_expires_at"

#: Scoped data key prefix for the per-state PKCE verifier and its TTL.
PKCE_PREFIX = "pkce:"
PKCE_TTL_SECONDS = 600

#: Scoped data key recording what ``on_oauth_credentials_set`` observed.
CREDENTIALS_HOOK_KEY = "oauth_credentials_hook"

#: Scopes requested at sign-in.
SCOPES = (
    "user-read-private",
    "user-read-email",
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-private",
    "playlist-modify-public",
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "user-read-recently-played",
    "user-library-read",
    "user-library-modify",
)

#: Environment variables overriding the Spotify endpoints (read at call time).
AUTHORIZE_URL_ENV = "CUSTOM_MCP_SPOTIFY_AUTHORIZE_URL"
TOKEN_URL_ENV = "CUSTOM_MCP_SPOTIFY_TOKEN_URL"
API_BASE_URL_ENV = "CUSTOM_MCP_SPOTIFY_BASE_URL"

DEFAULT_AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
DEFAULT_TOKEN_URL = "https://accounts.spotify.com/api/token"
DEFAULT_API_BASE_URL = "https://api.spotify.com/v1"

#: Finite timeouts so a stuck worker thread is always bounded.
API_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0
TOKEN_TIMEOUT = 10.0
HTTP_TIMEOUT = API_TIMEOUT

#: Default token lifetime when an upstream token response omits ``expires_in``.
DEFAULT_TOKEN_TTL_SECONDS = 3600

#: Page size bounds.
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_PLAYLIST_ITEM_LIMIT = 100
MAX_TRACK_URIS = 100
MAX_TRACK_IDS = 50
MAX_DEVICE_IDS = 50

#: Bound tool results well below the 1 MiB storage/serialization ceiling.
MAX_RESULT_CHARS = 150_000

#: PKCE verifier length (RFC 7636 allows 43-128 characters).
_VERIFIER_BYTES = 64

#: OAuth token-endpoint error code meaning the grant/refresh token is dead and
#: the owner must sign in again (other 4xx codes are client/config errors).
_REVOKED_REFRESH_ERRORS = frozenset({"invalid_grant"})

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

#: Spotify resource ids are 22-character base62 strings.
_ID_PATTERN = re.compile(r"[A-Za-z0-9]{22}")
_TRACK_URI_PATTERN = re.compile(r"spotify:track:[A-Za-z0-9]{22}")
_CONTEXT_URI_PATTERN = re.compile(
    r"spotify:(?:album|artist|playlist|track|show|episode):[A-Za-z0-9]{22}"
)
_MARKET_PATTERN = re.compile(r"[A-Za-z]{2}")
_USER_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,128}")
_DEVICE_ID_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_LIMIT_KEYS = frozenset({"track", "artist", "album", "playlist"})


def _authorize_url() -> str:
    """Return the Spotify authorize endpoint (environment overridable)."""
    return os.environ.get(AUTHORIZE_URL_ENV, DEFAULT_AUTHORIZE_URL)


def _token_url() -> str:
    """Return the Spotify token endpoint (environment overridable)."""
    return os.environ.get(TOKEN_URL_ENV, DEFAULT_TOKEN_URL)


def _api_base_url() -> str:
    """Return the Spotify Web API base URL without a trailing slash."""
    return os.environ.get(API_BASE_URL_ENV, DEFAULT_API_BASE_URL).rstrip("/")


def _http_request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    data: dict[str, str] | None = None,
    json: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = API_TIMEOUT,
) -> requests.Response:
    """Perform one upstream HTTP call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself.
    """
    return requests.request(
        method,
        url,
        params=params,
        data=data,
        json=json,
        headers=headers,
        timeout=timeout,
    )


def _code_challenge(verifier: str) -> str:
    """Return the RFC 7636 S256 challenge for ``verifier`` (unpadded base64url)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


# --- JSON Schemas (a fresh object per call, never a shared nested dict) ------


def _empty_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }


def _id_property(description: str = "22-character base62 Spotify id.") -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 22,
        "maxLength": 22,
        "pattern": "^[A-Za-z0-9]{22}$",
        "description": description,
    }


def _market_property() -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 2,
        "maxLength": 2,
        "pattern": "^[A-Za-z]{2}$",
        "description": "Optional ISO 3166-1 alpha-2 market code, e.g. 'US'.",
    }


def _limit_property(
    *, maximum: int, default: int = DEFAULT_LIMIT, default_description: str = "Page size"
) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": maximum,
        "default": min(default, maximum),
        "description": f"{default_description} (1-{maximum}; clamped defensively).",
    }


def _offset_property() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 0,
        "default": 0,
        "description": "Zero-based offset into the result set.",
    }


def _device_id_property() -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 1,
        "maxLength": 128,
        "pattern": "^[A-Za-z0-9._:-]{1,128}$",
        "description": "Optional Spotify playback device id.",
    }


def _id_schema(
    primary: str,
    alias: str,
    *,
    market: bool = False,
    limit_max: int | None = None,
    limit_description: str = "Page size",
    offset: bool = False,
) -> dict[str, Any]:
    properties: dict[str, Any] = {
        primary: _id_property(),
        alias: _id_property(f"Alias for '{primary}'."),
    }
    if limit_max is not None:
        properties["limit"] = _limit_property(
            maximum=limit_max,
            default=50 if limit_max == MAX_PLAYLIST_ITEM_LIMIT else DEFAULT_LIMIT,
            default_description=limit_description,
        )
    if offset:
        properties["offset"] = _offset_property()
    if market:
        properties["market"] = _market_property()
    return {
        "type": "object",
        "properties": properties,
        "anyOf": [{"required": [primary]}, {"required": [alias]}],
        "additionalProperties": False,
    }


def _track_uri_item() -> dict[str, Any]:
    return {
        "type": "string",
        "pattern": "^spotify:track:[A-Za-z0-9]{22}$",
        "description": "A Spotify track URI (spotify:track:<22-char id>).",
    }


def _track_uri_list_property() -> dict[str, Any]:
    return {
        "type": "array",
        "minItems": 1,
        "maxItems": MAX_TRACK_URIS,
        "items": _track_uri_item(),
        "description": f"1-{MAX_TRACK_URIS} Spotify track URIs.",
    }


def _track_id_list_property() -> dict[str, Any]:
    return {
        "type": "array",
        "minItems": 1,
        "maxItems": MAX_TRACK_IDS,
        "items": _id_property("A 22-character Spotify track id."),
        "description": f"1-{MAX_TRACK_IDS} Spotify track ids.",
    }


def _search_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "q": {
                "type": "string",
                "minLength": 1,
                "maxLength": 500,
                "description": "Search query (1-500 characters).",
            },
            "type": {
                "type": "string",
                "maxLength": 100,
                "default": "track",
                "description": (
                    "Comma-separated subset of track,artist,album,playlist "
                    "(default 'track')."
                ),
            },
            "limit": _limit_property(maximum=MAX_LIMIT, default_description="Max results"),
            "offset": _offset_property(),
            "market": _market_property(),
        },
        "required": ["q"],
        "additionalProperties": False,
    }


def _list_playlists_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "limit": _limit_property(maximum=MAX_LIMIT, default_description="Max playlists"),
            "offset": _offset_property(),
        },
        "required": [],
        "additionalProperties": False,
    }


def _list_saved_tracks_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "limit": _limit_property(maximum=MAX_LIMIT, default_description="Max tracks"),
            "offset": _offset_property(),
            "market": _market_property(),
        },
        "required": [],
        "additionalProperties": False,
    }


def _create_playlist_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": "Playlist name (1-100 characters).",
            },
            "description": {
                "type": "string",
                "maxLength": 300,
                "description": "Optional playlist description (up to 300 characters).",
            },
            "public": {
                "type": "boolean",
                "default": False,
                "description": "Whether the playlist is public (default false).",
            },
            "collaborative": {
                "type": "boolean",
                "default": False,
                "description": "Whether the playlist is collaborative (default false).",
            },
        },
        "required": ["name"],
        "additionalProperties": False,
    }


def _add_playlist_items_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "id": _id_property("22-character Spotify playlist id."),
            "playlist_id": _id_property("Alias for 'id'."),
            "uris": _track_uri_list_property(),
            "position": {
                "type": "integer",
                "minimum": 0,
                "description": "Optional zero-based position to insert the tracks at.",
            },
        },
        "anyOf": [{"required": ["id"]}, {"required": ["playlist_id"]}],
        "required": ["uris"],
        "additionalProperties": False,
    }


def _remove_playlist_items_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "id": _id_property("22-character Spotify playlist id."),
            "playlist_id": _id_property("Alias for 'id'."),
            "uris": _track_uri_list_property(),
            "snapshot_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 256,
                "description": "Optional playlist snapshot id for optimistic concurrency.",
            },
        },
        "anyOf": [{"required": ["id"]}, {"required": ["playlist_id"]}],
        "required": ["uris"],
        "additionalProperties": False,
    }


def _save_tracks_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"ids": _track_id_list_property()},
        "required": ["ids"],
        "additionalProperties": False,
    }


def _list_recently_played_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "limit": _limit_property(maximum=MAX_LIMIT, default_description="Max items"),
            "after": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": "Optional ISO 8601 timestamp lower bound.",
            },
            "before": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": "Optional ISO 8601 timestamp upper bound.",
            },
        },
        "required": [],
        "additionalProperties": False,
    }


def _play_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "device_id": _device_id_property(),
            "context_uri": {
                "type": "string",
                "pattern": "^spotify:(?:album|artist|playlist|track|show|episode):[A-Za-z0-9]{22}$",
                "description": "Optional Spotify context URI (mutually exclusive with uris).",
            },
            "uris": _track_uri_list_property(),
            "offset": {
                "description": (
                    "Optional offset object ({position} or {uri}), a track URI, or a "
                    "non-negative position integer."
                ),
                "anyOf": [
                    {
                        "type": "object",
                        "properties": {
                            "position": {"type": "integer", "minimum": 0},
                            "uri": {
                                "type": "string",
                                "pattern": "^spotify:track:[A-Za-z0-9]{22}$",
                            },
                        },
                        "minProperties": 1,
                        "maxProperties": 1,
                        "additionalProperties": False,
                    },
                    {
                        "type": "string",
                        "pattern": "^spotify:track:[A-Za-z0-9]{22}$",
                    },
                    {"type": "integer", "minimum": 0},
                ],
            },
            "position_ms": {
                "type": "integer",
                "minimum": 0,
                "description": "Optional playback start position in milliseconds.",
            },
        },
        "required": [],
        "additionalProperties": False,
    }


def _device_only_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"device_id": _device_id_property()},
        "required": [],
        "additionalProperties": False,
    }


def _set_volume_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "volume_percent": {
                "type": "integer",
                "minimum": 0,
                "maximum": 100,
                "description": "Target volume percentage (0-100).",
            },
            "device_id": _device_id_property(),
        },
        "required": ["volume_percent"],
        "additionalProperties": False,
    }


def _set_shuffle_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "state": {
                "type": "boolean",
                "description": "True to enable shuffle, false to disable it.",
            },
            "device_id": _device_id_property(),
        },
        "required": ["state"],
        "additionalProperties": False,
    }


def _set_repeat_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "state": {
                "type": "string",
                "enum": ["track", "context", "off"],
                "description": "Repeat mode: track, context, or off.",
            },
            "device_id": _device_id_property(),
        },
        "required": ["state"],
        "additionalProperties": False,
    }


def _seek_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "position_ms": {
                "type": "integer",
                "minimum": 0,
                "description": "Target position in milliseconds (>= 0).",
            },
            "device_id": _device_id_property(),
        },
        "required": ["position_ms"],
        "additionalProperties": False,
    }


def _transfer_playback_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "device_ids": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_DEVICE_IDS,
                "items": {"type": "string", "minLength": 1, "maxLength": 128},
                "description": f"1-{MAX_DEVICE_IDS} non-empty device ids to transfer to.",
            },
            "play": {
                "type": "boolean",
                "description": "Optional whether to start playback after transferring.",
            },
        },
        "required": ["device_ids"],
        "additionalProperties": False,
    }


def _premium_note(text: str) -> str:
    return (
        f"{text} Requires Spotify Premium and an active playback device; "
        "playback control is side-effecting."
    )


_ToolSpec = tuple[str, str, Callable[[], dict[str, Any]]]

_TOOL_SPECS: tuple[_ToolSpec, ...] = (
    (
        "whoami",
        "Show the signed-in Spotify user's safe profile fields (id, display_name, "
        "email, product, country, followers). Never returns tokens.",
        _empty_schema,
    ),
    (
        "search",
        "Search Spotify for tracks, artists, albums, or playlists and return "
        "curated results.",
        _search_schema,
    ),
    (
        "get_track",
        "Fetch one Spotify track by 22-character id.",
        lambda: _id_schema("id", "track_id"),
    ),
    (
        "get_artist",
        "Fetch one Spotify artist by 22-character id.",
        lambda: _id_schema("id", "artist_id"),
    ),
    (
        "get_album",
        "Fetch one Spotify album by 22-character id.",
        lambda: _id_schema("id", "album_id"),
    ),
    (
        "list_artist_top_tracks",
        "List an artist's top tracks, optionally for a market.",
        lambda: _id_schema("id", "artist_id", market=True),
    ),
    (
        "list_playlists",
        "List the signed-in user's playlists.",
        _list_playlists_schema,
    ),
    (
        "get_playlist",
        "Fetch one Spotify playlist by 22-character id, optionally for a market.",
        lambda: _id_schema("id", "playlist_id", market=True),
    ),
    (
        "list_playlist_items",
        "List tracks in a playlist with limit/offset and next-page info.",
        lambda: _id_schema(
            "id",
            "playlist_id",
            market=True,
            limit_max=MAX_PLAYLIST_ITEM_LIMIT,
            limit_description="Max playlist items",
            offset=True,
        ),
    ),
    (
        "create_playlist",
        "Side-effecting: create a new playlist owned by the signed-in user.",
        _create_playlist_schema,
    ),
    (
        "add_playlist_items",
        "Side-effecting: add 1-100 tracks to a playlist.",
        _add_playlist_items_schema,
    ),
    (
        "remove_playlist_items",
        "DESTRUCTIVE (side-effecting): remove 1-100 tracks from a playlist. "
        "This cannot be undone.",
        _remove_playlist_items_schema,
    ),
    (
        "list_saved_tracks",
        "List tracks saved in the signed-in user's library.",
        _list_saved_tracks_schema,
    ),
    (
        "save_tracks",
        "Side-effecting: save 1-50 tracks to the signed-in user's library.",
        _save_tracks_schema,
    ),
    (
        "remove_saved_tracks",
        "DESTRUCTIVE (side-effecting): remove 1-50 tracks from the user's saved "
        "library. This cannot be undone.",
        _save_tracks_schema,
    ),
    (
        "list_recently_played",
        "List the user's recently played tracks with optional ISO time bounds.",
        _list_recently_played_schema,
    ),
    (
        "get_playback_state",
        "Get the current playback state; returns playback=null when no device is active.",
        lambda: {
            "type": "object",
            "properties": {"market": _market_property()},
            "required": [],
            "additionalProperties": False,
        },
    ),
    (
        "list_devices",
        "List the user's available Spotify Connect devices.",
        _empty_schema,
    ),
    ("play", _premium_note("Start or resume playback."), _play_schema),
    ("pause", _premium_note("Pause playback."), _device_only_schema),
    ("skip_next", _premium_note("Skip to the next track."), _device_only_schema),
    (
        "skip_previous",
        _premium_note("Skip to the previous track."),
        _device_only_schema,
    ),
    ("set_volume", _premium_note("Set the playback volume."), _set_volume_schema),
    ("set_shuffle", _premium_note("Enable or disable shuffle."), _set_shuffle_schema),
    ("set_repeat", _premium_note("Set the repeat mode."), _set_repeat_schema),
    ("seek", _premium_note("Seek to a position in the current track."), _seek_schema),
    (
        "transfer_playback",
        _premium_note("Transfer playback to one or more devices."),
        _transfer_playback_schema,
    ),
)

_TOOL_METHODS: dict[str, str] = {
    "whoami": "_tool_whoami",
    "search": "_tool_search",
    "get_track": "_tool_get_track",
    "get_artist": "_tool_get_artist",
    "get_album": "_tool_get_album",
    "list_artist_top_tracks": "_tool_list_artist_top_tracks",
    "list_playlists": "_tool_list_playlists",
    "get_playlist": "_tool_get_playlist",
    "list_playlist_items": "_tool_list_playlist_items",
    "create_playlist": "_tool_create_playlist",
    "add_playlist_items": "_tool_add_playlist_items",
    "remove_playlist_items": "_tool_remove_playlist_items",
    "list_saved_tracks": "_tool_list_saved_tracks",
    "save_tracks": "_tool_save_tracks",
    "remove_saved_tracks": "_tool_remove_saved_tracks",
    "list_recently_played": "_tool_list_recently_played",
    "get_playback_state": "_tool_get_playback_state",
    "list_devices": "_tool_list_devices",
    "play": "_tool_play",
    "pause": "_tool_pause",
    "skip_next": "_tool_skip_next",
    "skip_previous": "_tool_skip_previous",
    "set_volume": "_tool_set_volume",
    "set_shuffle": "_tool_set_shuffle",
    "set_repeat": "_tool_set_repeat",
    "seek": "_tool_seek",
    "transfer_playback": "_tool_transfer_playback",
}


class SpotifyPlugin(MCPPlugin):
    """A Spotify read, library, playlist, and playback connector (OAuth)."""

    # --- required methods ---------------------------------------------------

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.OAUTH]

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name=name,
                description=description,
                input_schema=schema_builder(),
            )
            for name, description, schema_builder in _TOOL_SPECS
        ]

    def connect(self) -> ConnectResult:
        if self._has_valid_token():
            return ConnectResult(
                status=Status.CONNECTED,
                message="Connected with the stored Spotify token.",
            )
        if self._refresh_token() is not None:
            status, reason = self._refresh_outcome()
            if status is Status.CONNECTED:
                return ConnectResult(
                    status=Status.CONNECTED,
                    message="Refreshed the stored Spotify token.",
                )
            if reason == "transient":
                return ConnectResult(
                    status=Status.AUTH_EXPIRED,
                    message="The Spotify token endpoint is unavailable.",
                )
            if reason == "client_error":
                return ConnectResult(
                    status=Status.ERROR,
                    message="Spotify rejected the OAuth client configuration.",
                )
        return ConnectResult(
            status=Status.OAUTH_REQUIRED, message="Spotify OAuth sign-in required."
        )

    def ping(self) -> Status:
        if self._has_valid_token():
            return self._probe()
        if self._refresh_token() is not None:
            return Status.AUTH_EXPIRED
        return Status.NOT_CONNECTED

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        method_name = _TOOL_METHODS.get(name)
        if method_name is None:
            return ToolResult.failure(_NOT_FOUND, f"Unknown tool: {name}")
        handler = getattr(self, method_name)
        result: ToolResult = handler(args)
        return result

    # --- optional hooks -----------------------------------------------------

    def on_oauth_credentials_set(
        self, client_id: str, client_secret: str | None
    ) -> None:
        """Record only presence/matching booleans, never the credentials."""
        stored = self.ctx.secrets.get(CORE_OAUTH_CLIENT_ID)
        self.ctx.storage.set(
            CREDENTIALS_HOOK_KEY,
            {
                "stored": stored is not None,
                "matched": stored == client_id,
                "has_secret": client_secret is not None,
            },
        )

    def get_oauth_sign_in_url(self, state: str) -> str:
        """Mint a PKCE verifier for ``state`` and return the authorize URL."""
        verifier = _secrets.token_urlsafe(_VERIFIER_BYTES)
        self.ctx.storage.set(f"{PKCE_PREFIX}{state}", verifier, ttl=PKCE_TTL_SECONDS)
        params = {
            "response_type": "code",
            "client_id": self._client_id() or "",
            "redirect_uri": self.ctx.callback_url,
            "state": state,
            "scope": " ".join(SCOPES),
            "code_challenge": _code_challenge(verifier),
            "code_challenge_method": "S256",
        }
        return f"{_authorize_url()}?{urlencode(params)}"

    def on_oauth_result(self, code: str, state: str) -> ConnectResult:
        """Exchange the authorization code (plus verifier) for tokens."""
        verifier = self._pkce_verifier(state)
        if verifier is None:
            return ConnectResult(
                status=Status.AUTH_EXPIRED,
                message="The Spotify sign-in expired or was not started.",
            )
        self._delete_pkce(state)

        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": self.ctx.callback_url,
            "client_id": self._client_id() or "",
        }
        client_secret = self._client_secret()
        if client_secret is not None:
            payload["client_secret"] = client_secret

        try:
            response = _http_request(
                "POST",
                _token_url(),
                data=payload,
                headers={"Accept": "application/json"},
                timeout=TOKEN_TIMEOUT,
            )
            status_code = int(response.status_code)
        except requests.RequestException:
            return ConnectResult(
                status=Status.ERROR, message="The Spotify token endpoint is unavailable."
            )

        if not 200 <= status_code < 300:
            if status_code in (400, 401, 403):
                return ConnectResult(
                    status=Status.AUTH_EXPIRED,
                    message="Spotify rejected the authorization code.",
                )
            return ConnectResult(
                status=Status.ERROR,
                message=f"Spotify returned an unexpected status ({status_code}).",
            )

        body = _decode_payload(response)
        if body is None or not _valid_token(body.get("access_token")):
            return ConnectResult(
                status=Status.ERROR,
                message="Spotify returned an invalid token response.",
            )

        self._apply_token_payload(body, rotated=False)
        return ConnectResult(
            status=Status.CONNECTED, message="Connected with the Spotify OAuth token."
        )

    def refresh(self) -> Status:
        """Rotate the stored refresh token, or report an expired auth."""
        status, _reason = self._refresh_outcome()
        return status

    def _refresh_outcome(self) -> tuple[Status, str]:
        """Attempt a refresh, returning ``(status, reason)`` for connect()."""
        refresh_token = self._refresh_token()
        if refresh_token is None:
            return Status.AUTH_EXPIRED, "invalid_grant"

        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self._client_id() or "",
        }
        client_secret = self._client_secret()
        if client_secret is not None:
            payload["client_secret"] = client_secret

        try:
            response = _http_request(
                "POST",
                _token_url(),
                data=payload,
                headers={"Accept": "application/json"},
                timeout=TOKEN_TIMEOUT,
            )
            status_code = int(response.status_code)
        except requests.RequestException:
            return Status.ERROR, "transient"

        body = _decode_payload(response)
        if not 200 <= status_code < 300:
            error_code = _token_error_code(body)
            if status_code in (400, 401, 403):
                if error_code in _REVOKED_REFRESH_ERRORS:
                    self._clear_tokens()
                    return Status.AUTH_EXPIRED, "invalid_grant"
                return Status.ERROR, "client_error"
            return Status.ERROR, "transient"

        if body is None or not _valid_token(body.get("access_token")):
            return Status.ERROR, "transient"

        self._apply_token_payload(body, rotated=True)
        return Status.CONNECTED, "connected"

    def _clear_tokens(self) -> None:
        for key in (ACCESS_TOKEN_KEY, REFRESH_TOKEN_KEY, EXPIRES_AT_KEY):
            self.ctx.secrets.delete(key)

    def on_disconnect(self) -> None:
        """Drop derived token material so a reconnect needs a fresh sign-in."""
        self._clear_tokens()

    # --- stored credential helpers -----------------------------------------

    def _access_token(self) -> str | None:
        return _secret_string(self.ctx.secrets.get(ACCESS_TOKEN_KEY))

    def _refresh_token(self) -> str | None:
        return _secret_string(self.ctx.secrets.get(REFRESH_TOKEN_KEY))

    def _client_id(self) -> str | None:
        return _secret_string(self.ctx.secrets.get(CORE_OAUTH_CLIENT_ID))

    def _client_secret(self) -> str | None:
        return _secret_string(self.ctx.secrets.get(CORE_OAUTH_CLIENT_SECRET))

    def _has_valid_token(self) -> bool:
        return self._access_token() is not None and not self._is_expired()

    def _is_expired(self) -> bool:
        expires_at = self.ctx.secrets.get(EXPIRES_AT_KEY)
        if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
            return float(expires_at) <= time.time()
        return False

    def _pkce_verifier(self, state: str) -> str | None:
        return _secret_string(self.ctx.storage.get(f"{PKCE_PREFIX}{state}"))

    def _delete_pkce(self, state: str) -> None:
        self.ctx.storage.delete(f"{PKCE_PREFIX}{state}")

    def _apply_token_payload(self, payload: dict[str, Any], *, rotated: bool) -> None:
        """Persist derived token material without ever logging it.

        During a rotation the new refresh token is written first so the
        long-lived credential is never left stale relative to the access token.
        Spotify may omit a rotated refresh token; the previous one is kept.
        """
        access = payload.get("access_token")
        refresh = payload.get("refresh_token")
        if rotated:
            if _valid_token(refresh):
                self.ctx.secrets.set(REFRESH_TOKEN_KEY, refresh)
            if _valid_token(access):
                self.ctx.secrets.set(ACCESS_TOKEN_KEY, access)
        else:
            if _valid_token(access):
                self.ctx.secrets.set(ACCESS_TOKEN_KEY, access)
            if _valid_token(refresh):
                self.ctx.secrets.set(REFRESH_TOKEN_KEY, refresh)

        expires_in = payload.get("expires_in")
        if (
            isinstance(expires_in, (int, float))
            and not isinstance(expires_in, bool)
            and expires_in >= 0
        ):
            expires_at = time.time() + float(expires_in)
        else:
            expires_at = time.time() + DEFAULT_TOKEN_TTL_SECONDS
        self.ctx.secrets.set(EXPIRES_AT_KEY, expires_at)

    # --- Spotify API plumbing ----------------------------------------------

    def _probe(self) -> Status:
        """Validate the stored access token with one cheap /me request."""
        access = self._access_token()
        if access is None:
            return Status.AUTH_EXPIRED
        try:
            response = _http_request(
                "GET",
                f"{_api_base_url()}/me",
                headers={
                    "Authorization": f"Bearer {access}",
                    "Accept": "application/json",
                },
                timeout=PROBE_TIMEOUT,
            )
            status_code = int(response.status_code)
        except requests.RequestException:
            return Status.ERROR
        if 200 <= status_code < 300:
            return Status.CONNECTED
        if status_code in (401, 403):
            return Status.AUTH_EXPIRED
        return Status.ERROR

    def _api_call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_empty: bool = False,
    ) -> tuple[dict[str, Any] | None, ToolResult | None]:
        """Call a Spotify API endpoint; return ``(body, None)`` or ``(None, failure)``."""
        access = self._access_token()
        if access is None:
            return None, ToolResult.failure(
                _AUTH_EXPIRED, "No Spotify access token is stored."
            )

        try:
            response = _http_request(
                method,
                f"{_api_base_url()}{path}",
                params=params,
                json=json_body,
                headers={
                    "Authorization": f"Bearer {access}",
                    "Accept": "application/json",
                },
                timeout=API_TIMEOUT,
            )
            status_code = int(response.status_code)
        except requests.RequestException:
            return None, ToolResult.failure(
                _UPSTREAM_UNAVAILABLE, "The Spotify API is unavailable.", retryable=True
            )

        if 200 <= status_code < 300:
            if status_code in (204, 205):
                return {}, None
            body = _decode_payload(response)
            if body is None:
                if allow_empty and _response_is_empty(response):
                    return {}, None
                return None, ToolResult.failure(
                    _UPSTREAM_UNAVAILABLE,
                    "The Spotify API returned an invalid response.",
                    retryable=True,
                )
            return body, None
        return None, _map_status(status_code)

    def _success(self, payload: dict[str, Any]) -> ToolResult:
        return ToolResult.success(_fit_result(payload))

    # --- tool implementations ----------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> ToolResult:
        body, failure = self._api_call("GET", "/me")
        if failure is not None:
            return failure
        assert body is not None
        followers = body.get("followers")
        follower_count = (
            _int_or_none(followers.get("total")) if isinstance(followers, dict) else None
        )
        return self._success(
            {
                "id": _str_or_none(body.get("id")),
                "display_name": _str_or_none(body.get("display_name")),
                "email": _str_or_none(body.get("email")),
                "product": _str_or_none(body.get("product")),
                "country": _str_or_none(body.get("country")),
                "followers": follower_count,
            }
        )

    def _tool_search(self, args: dict[str, Any]) -> ToolResult:
        query = args.get("q")
        if (
            not isinstance(query, str)
            or not query.strip()
            or len(query) > 500
        ):
            return _invalid("'q' must be a non-empty string of at most 500 characters.")
        types, failure = _search_types(args)
        if failure is not None:
            return failure
        assert types is not None
        limit, failure = _bounded_limit(args, MAX_LIMIT)
        if failure is not None:
            return failure
        assert limit is not None
        offset, failure = _offset_arg(args)
        if failure is not None:
            return failure
        assert offset is not None
        market, failure = _market_arg(args)
        if failure is not None:
            return failure

        params: dict[str, Any] = {
            "q": query,
            "type": ",".join(types),
            "limit": limit,
            "offset": offset,
        }
        if market is not None:
            params["market"] = market
        body, failure = self._api_call("GET", "/search", params=params)
        if failure is not None:
            return failure
        assert body is not None

        result: dict[str, Any] = {
            "query": query,
            "type": ",".join(types),
            "limit": limit,
            "offset": offset,
        }
        for kind in types:
            page = body.get(f"{kind}s")
            if not isinstance(page, dict):
                continue
            raw_items = page.get("items")
            curated: list[dict[str, Any]] = []
            if isinstance(raw_items, list):
                for item in raw_items:
                    curated_item = _curate_by_kind(kind, item)
                    if curated_item is not None:
                        curated.append(curated_item)
            result[f"{kind}s"] = curated
            total = _int_or_none(page.get("total"))
            if total is not None:
                result[f"{kind}s_total"] = total
        return self._success(result)

    def _tool_get_track(self, args: dict[str, Any]) -> ToolResult:
        track_id, failure = _extract_id(args, "id", "track_id")
        if failure is not None:
            return failure
        assert track_id is not None
        body, failure = self._api_call(
            "GET", f"/tracks/{quote(track_id, safe='')}"
        )
        if failure is not None:
            return failure
        assert body is not None
        return self._success(_curate_track(body) or {})

    def _tool_get_artist(self, args: dict[str, Any]) -> ToolResult:
        artist_id, failure = _extract_id(args, "id", "artist_id")
        if failure is not None:
            return failure
        assert artist_id is not None
        body, failure = self._api_call(
            "GET", f"/artists/{quote(artist_id, safe='')}"
        )
        if failure is not None:
            return failure
        assert body is not None
        return self._success(_curate_artist(body) or {})

    def _tool_get_album(self, args: dict[str, Any]) -> ToolResult:
        album_id, failure = _extract_id(args, "id", "album_id")
        if failure is not None:
            return failure
        assert album_id is not None
        body, failure = self._api_call(
            "GET", f"/albums/{quote(album_id, safe='')}"
        )
        if failure is not None:
            return failure
        assert body is not None
        return self._success(_curate_album(body) or {})

    def _tool_list_artist_top_tracks(self, args: dict[str, Any]) -> ToolResult:
        artist_id, failure = _extract_id(args, "id", "artist_id")
        if failure is not None:
            return failure
        assert artist_id is not None
        market, failure = _market_arg(args)
        if failure is not None:
            return failure
        params = {"market": market} if market is not None else None
        body, failure = self._api_call(
            "GET",
            f"/artists/{quote(artist_id, safe='')}/top-tracks",
            params=params,
        )
        if failure is not None:
            return failure
        assert body is not None
        tracks = _curate_list(body.get("tracks"), _curate_track)
        return self._success({"tracks": tracks})

    def _tool_list_playlists(self, args: dict[str, Any]) -> ToolResult:
        limit, failure = _bounded_limit(args, MAX_LIMIT)
        if failure is not None:
            return failure
        assert limit is not None
        offset, failure = _offset_arg(args)
        if failure is not None:
            return failure
        assert offset is not None
        body, failure = self._api_call(
            "GET", "/me/playlists", params={"limit": limit, "offset": offset}
        )
        if failure is not None:
            return failure
        assert body is not None
        result = _page_result(
            body,
            "playlists",
            _curate_playlist,
            limit,
            offset,
            source_key="items",
        )
        return self._success(result)

    def _tool_get_playlist(self, args: dict[str, Any]) -> ToolResult:
        playlist_id, failure = _extract_id(args, "id", "playlist_id")
        if failure is not None:
            return failure
        assert playlist_id is not None
        market, failure = _market_arg(args)
        if failure is not None:
            return failure
        params = {"market": market} if market is not None else None
        body, failure = self._api_call(
            "GET",
            f"/playlists/{quote(playlist_id, safe='')}",
            params=params,
        )
        if failure is not None:
            return failure
        assert body is not None
        return self._success(_curate_playlist(body) or {})

    def _tool_list_playlist_items(self, args: dict[str, Any]) -> ToolResult:
        playlist_id, failure = _extract_id(args, "id", "playlist_id")
        if failure is not None:
            return failure
        assert playlist_id is not None
        limit, failure = _bounded_limit(args, MAX_PLAYLIST_ITEM_LIMIT, default=50)
        if failure is not None:
            return failure
        assert limit is not None
        offset, failure = _offset_arg(args)
        if failure is not None:
            return failure
        assert offset is not None
        market, failure = _market_arg(args)
        if failure is not None:
            return failure
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if market is not None:
            params["market"] = market
        body, failure = self._api_call(
            "GET",
            f"/playlists/{quote(playlist_id, safe='')}/tracks",
            params=params,
        )
        if failure is not None:
            return failure
        assert body is not None
        result = _page_result(
            body, "items", _curate_playlist_item, limit, offset
        )
        return self._success(result)

    def _tool_create_playlist(self, args: dict[str, Any]) -> ToolResult:
        name = args.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            return _invalid("'name' must be a non-empty string of at most 100 characters.")
        description = args.get("description")
        if description is not None and (
            not isinstance(description, str) or len(description) > 300
        ):
            return _invalid("'description' must be a string of at most 300 characters.")
        public, failure = _optional_bool(args, "public", False)
        if failure is not None:
            return failure
        assert public is not None
        collaborative, failure = _optional_bool(args, "collaborative", False)
        if failure is not None:
            return failure
        assert collaborative is not None

        profile, failure = self._api_call("GET", "/me")
        if failure is not None:
            return failure
        assert profile is not None
        user_id = profile.get("id")
        if not isinstance(user_id, str) or _USER_ID_PATTERN.fullmatch(user_id) is None:
            return ToolResult.failure(
                _UPSTREAM_UNAVAILABLE,
                "Spotify returned an invalid user profile.",
                retryable=True,
            )

        payload: dict[str, Any] = {
            "name": name,
            "public": public,
            "collaborative": collaborative,
        }
        if description is not None:
            payload["description"] = description

        body, failure = self._api_call(
            "POST",
            f"/users/{quote(user_id, safe='')}/playlists",
            json_body=payload,
        )
        if failure is not None:
            return failure
        assert body is not None
        return self._success(_curate_playlist(body) or {})

    def _tool_add_playlist_items(self, args: dict[str, Any]) -> ToolResult:
        playlist_id, failure = _extract_id(args, "id", "playlist_id")
        if failure is not None:
            return failure
        assert playlist_id is not None
        uris, failure = _track_uri_list_arg(args, "uris")
        if failure is not None:
            return failure
        assert uris is not None
        position, failure = _optional_int(args, "position", 0)
        if failure is not None:
            return failure

        payload: dict[str, Any] = {"uris": uris}
        if position is not None:
            payload["position"] = position
        body, failure = self._api_call(
            "POST",
            f"/playlists/{quote(playlist_id, safe='')}/tracks",
            json_body=payload,
            allow_empty=True,
        )
        if failure is not None:
            return failure
        assert body is not None
        return self._success({"snapshot_id": _str_or_none(body.get("snapshot_id"))})

    def _tool_remove_playlist_items(self, args: dict[str, Any]) -> ToolResult:
        playlist_id, failure = _extract_id(args, "id", "playlist_id")
        if failure is not None:
            return failure
        assert playlist_id is not None
        uris, failure = _track_uri_list_arg(args, "uris")
        if failure is not None:
            return failure
        assert uris is not None
        snapshot_id, failure = _snapshot_id_arg(args)
        if failure is not None:
            return failure

        payload: dict[str, Any] = {"tracks": [{"uri": uri} for uri in uris]}
        if snapshot_id is not None:
            payload["snapshot_id"] = snapshot_id
        body, failure = self._api_call(
            "DELETE",
            f"/playlists/{quote(playlist_id, safe='')}/tracks",
            json_body=payload,
            allow_empty=True,
        )
        if failure is not None:
            return failure
        assert body is not None
        return self._success({"snapshot_id": _str_or_none(body.get("snapshot_id"))})

    def _tool_list_saved_tracks(self, args: dict[str, Any]) -> ToolResult:
        limit, failure = _bounded_limit(args, MAX_LIMIT)
        if failure is not None:
            return failure
        assert limit is not None
        offset, failure = _offset_arg(args)
        if failure is not None:
            return failure
        assert offset is not None
        market, failure = _market_arg(args)
        if failure is not None:
            return failure
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if market is not None:
            params["market"] = market
        body, failure = self._api_call("GET", "/me/tracks", params=params)
        if failure is not None:
            return failure
        assert body is not None
        result = _page_result(body, "items", _curate_saved_item, limit, offset)
        return self._success(result)

    def _tool_save_tracks(self, args: dict[str, Any]) -> ToolResult:
        ids, failure = _id_list_arg(args, "ids")
        if failure is not None:
            return failure
        assert ids is not None
        _body, failure = self._api_call(
            "PUT", "/me/tracks", json_body={"ids": ids}, allow_empty=True
        )
        if failure is not None:
            return failure
        return self._success({"saved": True, "count": len(ids)})

    def _tool_remove_saved_tracks(self, args: dict[str, Any]) -> ToolResult:
        ids, failure = _id_list_arg(args, "ids")
        if failure is not None:
            return failure
        assert ids is not None
        _body, failure = self._api_call(
            "DELETE", "/me/tracks", json_body={"ids": ids}, allow_empty=True
        )
        if failure is not None:
            return failure
        return self._success({"removed": True, "count": len(ids)})

    def _tool_list_recently_played(self, args: dict[str, Any]) -> ToolResult:
        limit, failure = _bounded_limit(args, MAX_LIMIT)
        if failure is not None:
            return failure
        assert limit is not None
        after, failure = _iso_arg(args, "after")
        if failure is not None:
            return failure
        before, failure = _iso_arg(args, "before")
        if failure is not None:
            return failure
        params: dict[str, Any] = {"limit": limit}
        if after is not None:
            params["after"] = after
        if before is not None:
            params["before"] = before
        body, failure = self._api_call(
            "GET", "/me/player/recently-played", params=params
        )
        if failure is not None:
            return failure
        assert body is not None
        items = _curate_list(body.get("items"), _curate_recent_item)
        result: dict[str, Any] = {"items": items, "next": _str_or_none(body.get("next"))}
        cursors = body.get("cursors")
        if isinstance(cursors, dict):
            result["cursors"] = {
                "after": _str_or_none(cursors.get("after")),
                "before": _str_or_none(cursors.get("before")),
            }
        return self._success(result)

    def _tool_get_playback_state(self, args: dict[str, Any]) -> ToolResult:
        market, failure = _market_arg(args)
        if failure is not None:
            return failure
        params = {"market": market} if market is not None else None
        body, failure = self._api_call(
            "GET", "/me/player", params=params, allow_empty=True
        )
        if failure is not None:
            return failure
        assert body is not None
        if not body:
            return self._success({"playback": None})
        return self._success({"playback": _curate_playback(body)})

    def _tool_list_devices(self, args: dict[str, Any]) -> ToolResult:
        body, failure = self._api_call("GET", "/me/player/devices")
        if failure is not None:
            return failure
        assert body is not None
        devices = _curate_list(body.get("devices"), _curate_device)
        return self._success({"devices": devices})

    def _tool_play(self, args: dict[str, Any]) -> ToolResult:
        device_id, failure = _device_id_arg(args)
        if failure is not None:
            return failure
        context_uri = args.get("context_uri")
        uris = args.get("uris")
        if context_uri is not None and uris is not None:
            return _invalid("'context_uri' and 'uris' are mutually exclusive.")
        if context_uri is not None and (
            not isinstance(context_uri, str)
            or _CONTEXT_URI_PATTERN.fullmatch(context_uri) is None
        ):
            return _invalid(
                "'context_uri' must be a valid spotify:<type>:<22-char id> URI."
            )
        validated_uris: list[str] | None = None
        if uris is not None:
            validated_uris, failure = _track_uri_list_arg(args, "uris")
            if failure is not None:
                return failure
        offset, failure = _play_offset_arg(args)
        if failure is not None:
            return failure
        position_ms, failure = _optional_int(args, "position_ms", 0)
        if failure is not None:
            return failure

        payload: dict[str, Any] = {}
        if context_uri is not None:
            payload["context_uri"] = context_uri
        if validated_uris is not None:
            payload["uris"] = validated_uris
        if offset is not None:
            payload["offset"] = offset
        if position_ms is not None:
            payload["position_ms"] = position_ms
        params = {"device_id": device_id} if device_id is not None else None
        _body, failure = self._api_call(
            "PUT",
            "/me/player/play",
            params=params,
            json_body=payload or None,
            allow_empty=True,
        )
        if failure is not None:
            return failure
        return self._success({"ok": True})

    def _tool_pause(self, args: dict[str, Any]) -> ToolResult:
        return self._player_action(args, "PUT", "/me/player/pause")

    def _tool_skip_next(self, args: dict[str, Any]) -> ToolResult:
        return self._player_action(args, "POST", "/me/player/next")

    def _tool_skip_previous(self, args: dict[str, Any]) -> ToolResult:
        return self._player_action(args, "POST", "/me/player/previous")

    def _player_action(
        self, args: dict[str, Any], method: str, path: str
    ) -> ToolResult:
        device_id, failure = _device_id_arg(args)
        if failure is not None:
            return failure
        params = {"device_id": device_id} if device_id is not None else None
        _body, failure = self._api_call(
            method, path, params=params, allow_empty=True
        )
        if failure is not None:
            return failure
        return self._success({"ok": True})

    def _tool_set_volume(self, args: dict[str, Any]) -> ToolResult:
        volume, failure = _required_int(args, "volume_percent", 0, 100)
        if failure is not None:
            return failure
        assert volume is not None
        device_id, failure = _device_id_arg(args)
        if failure is not None:
            return failure
        params: dict[str, Any] = {"volume_percent": volume}
        if device_id is not None:
            params["device_id"] = device_id
        _body, failure = self._api_call(
            "PUT", "/me/player/volume", params=params, allow_empty=True
        )
        if failure is not None:
            return failure
        return self._success({"ok": True})

    def _tool_set_shuffle(self, args: dict[str, Any]) -> ToolResult:
        state, failure = _required_bool(args, "state")
        if failure is not None:
            return failure
        assert state is not None
        device_id, failure = _device_id_arg(args)
        if failure is not None:
            return failure
        params: dict[str, Any] = {"state": "true" if state else "false"}
        if device_id is not None:
            params["device_id"] = device_id
        _body, failure = self._api_call(
            "PUT", "/me/player/shuffle", params=params, allow_empty=True
        )
        if failure is not None:
            return failure
        return self._success({"ok": True})

    def _tool_set_repeat(self, args: dict[str, Any]) -> ToolResult:
        state = args.get("state")
        if state not in ("track", "context", "off"):
            return _invalid("'state' must be one of 'track', 'context', or 'off'.")
        device_id, failure = _device_id_arg(args)
        if failure is not None:
            return failure
        params: dict[str, Any] = {"state": state}
        if device_id is not None:
            params["device_id"] = device_id
        _body, failure = self._api_call(
            "PUT", "/me/player/repeat", params=params, allow_empty=True
        )
        if failure is not None:
            return failure
        return self._success({"ok": True})

    def _tool_seek(self, args: dict[str, Any]) -> ToolResult:
        position_ms, failure = _required_int(args, "position_ms", 0, None)
        if failure is not None:
            return failure
        assert position_ms is not None
        device_id, failure = _device_id_arg(args)
        if failure is not None:
            return failure
        params: dict[str, Any] = {"position_ms": position_ms}
        if device_id is not None:
            params["device_id"] = device_id
        _body, failure = self._api_call(
            "PUT", "/me/player/seek", params=params, allow_empty=True
        )
        if failure is not None:
            return failure
        return self._success({"ok": True})

    def _tool_transfer_playback(self, args: dict[str, Any]) -> ToolResult:
        device_ids, failure = _device_ids_arg(args)
        if failure is not None:
            return failure
        assert device_ids is not None
        play, failure = _optional_bool(args, "play", None)
        if failure is not None:
            return failure
        payload: dict[str, Any] = {"device_ids": device_ids}
        if play is not None:
            payload["play"] = play
        _body, failure = self._api_call(
            "PUT", "/me/player", json_body=payload, allow_empty=True
        )
        if failure is not None:
            return failure
        return self._success({"ok": True})


# --- argument validation helpers -------------------------------------------


def _invalid(message: str) -> ToolResult:
    return ToolResult.failure(_INVALID_ARGUMENTS, message)


def _extract_id(
    args: dict[str, Any], primary: str, alias: str
) -> tuple[str | None, ToolResult | None]:
    found: list[tuple[str, Any]] = []
    for key in (primary, alias):
        if key in args and args[key] is not None:
            found.append((key, args[key]))
    if not found:
        return None, _invalid(f"A non-empty '{primary}' argument is required.")
    if len(found) > 1:
        return None, _invalid(f"Provide only one of '{primary}' and '{alias}'.")
    key, value = found[0]
    if not isinstance(value, str) or _ID_PATTERN.fullmatch(value) is None:
        return None, _invalid(
            f"'{key}' must be a 22-character Spotify id (letters and digits)."
        )
    return value, None


def _market_arg(args: dict[str, Any]) -> tuple[str | None, ToolResult | None]:
    value = args.get("market")
    if value is None:
        return None, None
    if not isinstance(value, str) or _MARKET_PATTERN.fullmatch(value) is None:
        return None, _invalid("'market' must be a two-letter country code.")
    return value.upper(), None


def _bounded_limit(
    args: dict[str, Any], maximum: int, *, default: int = DEFAULT_LIMIT
) -> tuple[int | None, ToolResult | None]:
    value = args.get("limit", default)
    if isinstance(value, bool) or not isinstance(value, int):
        return None, _invalid("'limit' must be an integer.")
    return max(1, min(value, maximum)), None


def _offset_arg(args: dict[str, Any]) -> tuple[int | None, ToolResult | None]:
    value = args.get("offset", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None, _invalid("'offset' must be a non-negative integer.")
    return value, None


def _required_int(
    args: dict[str, Any], key: str, minimum: int, maximum: int | None
) -> tuple[int | None, ToolResult | None]:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None, _invalid(f"'{key}' must be an integer.")
    if value < minimum:
        return None, _invalid(f"'{key}' must be at least {minimum}.")
    if maximum is not None and value > maximum:
        return None, _invalid(f"'{key}' must be at most {maximum}.")
    return value, None


def _optional_int(
    args: dict[str, Any], key: str, minimum: int
) -> tuple[int | None, ToolResult | None]:
    value = args.get(key)
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None, _invalid(f"'{key}' must be an integer of at least {minimum}.")
    return value, None


def _required_bool(
    args: dict[str, Any], key: str
) -> tuple[bool | None, ToolResult | None]:
    value = args.get(key)
    if not isinstance(value, bool):
        return None, _invalid(f"'{key}' must be a boolean.")
    return value, None


def _optional_bool(
    args: dict[str, Any], key: str, default: bool | None
) -> tuple[bool | None, ToolResult | None]:
    value = args.get(key)
    if value is None:
        return default, None
    if not isinstance(value, bool):
        return None, _invalid(f"'{key}' must be a boolean.")
    return value, None


def _search_types(args: dict[str, Any]) -> tuple[list[str] | None, ToolResult | None]:
    raw = args.get("type", "track")
    if not isinstance(raw, str) or not raw.strip():
        return None, _invalid("'type' must be a comma-separated list of Spotify types.")
    seen: list[str] = []
    for part in raw.split(","):
        kind = part.strip().lower()
        if not kind or kind not in _LIMIT_KEYS:
            return None, _invalid(
                "'type' must contain only track, artist, album, or playlist."
            )
        if kind not in seen:
            seen.append(kind)
    if not seen:
        return None, _invalid("'type' must contain at least one Spotify type.")
    return seen, None


def _id_list_arg(
    args: dict[str, Any], key: str
) -> tuple[list[str] | None, ToolResult | None]:
    value = args.get(key)
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= MAX_TRACK_IDS
    ):
        return None, _invalid(
            f"'{key}' must be a non-empty array of at most {MAX_TRACK_IDS} track ids."
        )
    ids: list[str] = []
    for item in value:
        if not isinstance(item, str) or _ID_PATTERN.fullmatch(item) is None:
            return None, _invalid(
                f"Every item in '{key}' must be a 22-character Spotify track id."
            )
        ids.append(item)
    return ids, None


def _track_uri_list_arg(
    args: dict[str, Any], key: str
) -> tuple[list[str] | None, ToolResult | None]:
    value = args.get(key)
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= MAX_TRACK_URIS
    ):
        return None, _invalid(
            f"'{key}' must be a non-empty array of at most {MAX_TRACK_URIS} track URIs."
        )
    uris: list[str] = []
    for item in value:
        if not isinstance(item, str) or _TRACK_URI_PATTERN.fullmatch(item) is None:
            return None, _invalid(
                f"Every item in '{key}' must be a spotify:track:<22-char id> URI."
            )
        uris.append(item)
    return uris, None


def _snapshot_id_arg(args: dict[str, Any]) -> tuple[str | None, ToolResult | None]:
    value = args.get("snapshot_id")
    if value is None:
        return None, None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 256
        or _has_control(value)
    ):
        return None, _invalid(
            "'snapshot_id' must be a non-empty string of at most 256 characters."
        )
    return value, None


def _iso_arg(
    args: dict[str, Any], key: str
) -> tuple[str | None, ToolResult | None]:
    value = args.get(key)
    if value is None:
        return None, None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 64
        or _has_control(value)
    ):
        return None, _invalid(f"'{key}' must be a bounded ISO 8601 timestamp.")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None, _invalid(f"'{key}' must be a valid ISO 8601 timestamp.")
    return value, None


def _device_id_arg(args: dict[str, Any]) -> tuple[str | None, ToolResult | None]:
    value = args.get("device_id")
    if value is None:
        return None, None
    if not isinstance(value, str) or _DEVICE_ID_PATTERN.fullmatch(value) is None:
        return None, _invalid("'device_id' must be a bounded Spotify device id.")
    return value, None


def _device_ids_arg(
    args: dict[str, Any],
) -> tuple[list[str] | None, ToolResult | None]:
    value = args.get("device_ids")
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= MAX_DEVICE_IDS
    ):
        return None, _invalid(
            f"'device_ids' must be a non-empty array of at most {MAX_DEVICE_IDS} ids."
        )
    ids: list[str] = []
    for item in value:
        if (
            not isinstance(item, str)
            or not item.strip()
            or len(item) > 128
            or _has_control(item)
        ):
            return None, _invalid(
                "Every item in 'device_ids' must be a non-empty string of at most "
                "128 characters."
            )
        ids.append(item)
    return ids, None


def _play_offset_arg(
    args: dict[str, Any],
) -> tuple[dict[str, Any] | None, ToolResult | None]:
    value = args.get("offset")
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, _invalid("'offset' must be a non-negative position or URI object.")
    if isinstance(value, int):
        if value < 0:
            return None, _invalid("'offset' must be a non-negative position or URI object.")
        return {"position": value}, None
    if isinstance(value, str):
        if _TRACK_URI_PATTERN.fullmatch(value) is None:
            return None, _invalid("'offset' must be a valid Spotify track URI.")
        return {"uri": value}, None
    if isinstance(value, dict):
        keys = set(value)
        if keys == {"position"}:
            position = value.get("position")
            if (
                isinstance(position, bool)
                or not isinstance(position, int)
                or position < 0
            ):
                return None, _invalid("'offset.position' must be a non-negative integer.")
            return {"position": position}, None
        if keys == {"uri"}:
            uri = value.get("uri")
            if not isinstance(uri, str) or _TRACK_URI_PATTERN.fullmatch(uri) is None:
                return None, _invalid("'offset.uri' must be a valid Spotify track URI.")
            return {"uri": uri}, None
    return None, _invalid("'offset' must be a non-negative position or URI object.")


def _has_control(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _secret_string(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _valid_token(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _token_error_code(body: Any) -> str:
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, str):
            return error.strip().lower()
    return ""


def _decode_payload(response: requests.Response) -> dict[str, Any] | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if isinstance(payload, dict):
        return payload
    return None


def _response_is_empty(response: requests.Response) -> bool:
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)):
        return not content.strip()
    if isinstance(content, str):
        return not content.strip()
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return not text.strip()
    return False


def _map_status(status_code: int) -> ToolResult:
    """Map an upstream HTTP status to the structured failure contract."""
    if status_code in (401, 403):
        return ToolResult.failure(
            _AUTH_EXPIRED, "Spotify rejected the access token. Sign in again."
        )
    if status_code == 404:
        return ToolResult.failure(
            _NOT_FOUND, "The requested Spotify resource was not found."
        )
    if status_code == 429:
        return ToolResult.failure(
            _RATE_LIMITED, "The Spotify API rate limit was hit.", retryable=True
        )
    if status_code >= 500:
        return ToolResult.failure(
            _UPSTREAM_UNAVAILABLE, "The Spotify API is unavailable.", retryable=True
        )
    return ToolResult.failure(
        _UPSTREAM_ERROR,
        f"The Spotify API returned an unexpected status ({status_code}).",
    )


# --- curated response shaping ----------------------------------------------


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _bool_or_none(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _external_urls(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    url = value.get("spotify")
    return {"spotify": url} if isinstance(url, str) else {}


def _first_image(value: Any) -> str | None:
    if isinstance(value, list):
        for image in value:
            if isinstance(image, dict):
                url = image.get("url")
                if isinstance(url, str):
                    return url
    return None


def _artist_names(value: Any) -> list[str]:
    names: list[str] = []
    if isinstance(value, list):
        for artist in value:
            if isinstance(artist, dict):
                name = artist.get("name")
                if isinstance(name, str):
                    names.append(name)
    return names


def _curate_track(track: Any) -> dict[str, Any] | None:
    if not isinstance(track, dict):
        return None
    album = track.get("album")
    album_summary = None
    if isinstance(album, dict):
        album_summary = {
            "id": _str_or_none(album.get("id")),
            "name": _str_or_none(album.get("name")),
            "release_date": _str_or_none(album.get("release_date")),
            "image": _first_image(album.get("images")),
        }
    return {
        "id": _str_or_none(track.get("id")),
        "name": _str_or_none(track.get("name")),
        "uri": _str_or_none(track.get("uri")),
        "artists": _artist_names(track.get("artists")),
        "album": album_summary,
        "duration_ms": _int_or_none(track.get("duration_ms")),
        "popularity": _int_or_none(track.get("popularity")),
        "explicit": _bool_or_none(track.get("explicit")),
        "preview_url": _str_or_none(track.get("preview_url")),
        "external_urls": _external_urls(track.get("external_urls")),
        "image": _first_image(track.get("images")),
    }


def _curate_artist(artist: Any) -> dict[str, Any] | None:
    if not isinstance(artist, dict):
        return None
    followers = artist.get("followers")
    follower_count = (
        _int_or_none(followers.get("total")) if isinstance(followers, dict) else None
    )
    genres = artist.get("genres")
    return {
        "id": _str_or_none(artist.get("id")),
        "name": _str_or_none(artist.get("name")),
        "uri": _str_or_none(artist.get("uri")),
        "genres": [g for g in genres if isinstance(g, str)]
        if isinstance(genres, list)
        else [],
        "followers": follower_count,
        "popularity": _int_or_none(artist.get("popularity")),
        "external_urls": _external_urls(artist.get("external_urls")),
        "image": _first_image(artist.get("images")),
    }


def _curate_album(album: Any) -> dict[str, Any] | None:
    if not isinstance(album, dict):
        return None
    return {
        "id": _str_or_none(album.get("id")),
        "name": _str_or_none(album.get("name")),
        "uri": _str_or_none(album.get("uri")),
        "album_type": _str_or_none(album.get("album_type")),
        "artists": _artist_names(album.get("artists")),
        "release_date": _str_or_none(album.get("release_date")),
        "total_tracks": _int_or_none(album.get("total_tracks")),
        "external_urls": _external_urls(album.get("external_urls")),
        "image": _first_image(album.get("images")),
    }


def _curate_playlist(playlist: Any) -> dict[str, Any] | None:
    if not isinstance(playlist, dict):
        return None
    owner = playlist.get("owner")
    owner_summary = None
    if isinstance(owner, dict):
        owner_summary = {
            "id": _str_or_none(owner.get("id")),
            "display_name": _str_or_none(owner.get("display_name")),
        }
    tracks = playlist.get("tracks")
    tracks_total = (
        _int_or_none(tracks.get("total")) if isinstance(tracks, dict) else None
    )
    return {
        "id": _str_or_none(playlist.get("id")),
        "name": _str_or_none(playlist.get("name")),
        "description": _str_or_none(playlist.get("description")),
        "public": _bool_or_none(playlist.get("public")),
        "collaborative": _bool_or_none(playlist.get("collaborative")),
        "owner": owner_summary,
        "tracks_total": tracks_total,
        "snapshot_id": _str_or_none(playlist.get("snapshot_id")),
        "uri": _str_or_none(playlist.get("uri")),
        "external_urls": _external_urls(playlist.get("external_urls")),
        "image": _first_image(playlist.get("images")),
    }


def _curate_playlist_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    added_by = item.get("added_by")
    added_by_id = (
        _str_or_none(added_by.get("id")) if isinstance(added_by, dict) else None
    )
    return {
        "added_at": _str_or_none(item.get("added_at")),
        "added_by": added_by_id,
        "is_local": _bool_or_none(item.get("is_local")),
        "track": _curate_track(item.get("track")),
    }


def _curate_saved_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    return {
        "added_at": _str_or_none(item.get("added_at")),
        "track": _curate_track(item.get("track")),
    }


def _curate_recent_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    return {
        "played_at": _str_or_none(item.get("played_at")),
        "track": _curate_track(item.get("track")),
    }


def _curate_device(device: Any) -> dict[str, Any] | None:
    if not isinstance(device, dict):
        return None
    return {
        "id": _str_or_none(device.get("id")),
        "name": _str_or_none(device.get("name")),
        "type": _str_or_none(device.get("type")),
        "is_active": _bool_or_none(device.get("is_active")),
        "is_private_session": _bool_or_none(device.get("is_private_session")),
        "is_restricted": _bool_or_none(device.get("is_restricted")),
        "volume_percent": _int_or_none(device.get("volume_percent")),
    }


def _curate_playback(state: dict[str, Any]) -> dict[str, Any]:
    device = state.get("device")
    context = state.get("context")
    context_summary = None
    if isinstance(context, dict):
        context_summary = {
            "type": _str_or_none(context.get("type")),
            "uri": _str_or_none(context.get("uri")),
        }
    return {
        "device": _curate_device(device) if isinstance(device, dict) else None,
        "shuffle_state": _bool_or_none(state.get("shuffle_state")),
        "repeat_state": _str_or_none(state.get("repeat_state")),
        "timestamp": _int_or_none(state.get("timestamp")),
        "progress_ms": _int_or_none(state.get("progress_ms")),
        "is_playing": _bool_or_none(state.get("is_playing")),
        "currently_playing_type": _str_or_none(state.get("currently_playing_type")),
        "item": _curate_track(state.get("item")),
        "context": context_summary,
    }


def _curate_by_kind(kind: str, item: Any) -> dict[str, Any] | None:
    if kind == "track":
        return _curate_track(item)
    if kind == "artist":
        return _curate_artist(item)
    if kind == "album":
        return _curate_album(item)
    return _curate_playlist(item)


def _curate_list(
    raw: Any, curate: Callable[[Any], dict[str, Any] | None]
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            curated = curate(item)
            if curated is not None:
                items.append(curated)
    return items


def _page_result(
    body: dict[str, Any],
    key: str,
    curate: Callable[[Any], dict[str, Any] | None],
    limit: int,
    offset: int,
    *,
    source_key: str | None = None,
) -> dict[str, Any]:
    body_limit = _int_or_none(body.get("limit"))
    body_offset = _int_or_none(body.get("offset"))
    source = source_key if source_key is not None else key
    result: dict[str, Any] = {
        key: _curate_list(body.get(source), curate),
        "limit": body_limit if body_limit is not None else limit,
        "offset": body_offset if body_offset is not None else offset,
        "next": _str_or_none(body.get("next")),
    }
    total = _int_or_none(body.get("total"))
    if total is not None:
        result["total"] = total
    return result


# --- output size bounding ---------------------------------------------------


def _json_size(value: Any) -> int:
    try:
        return len(
            json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
        )
    except (TypeError, ValueError):
        return MAX_RESULT_CHARS + 1


def _shrink_value(
    value: Any, max_str: int, max_items: int, depth: int
) -> Any:
    if depth > 10:
        return None
    if isinstance(value, str):
        return value[:max_str]
    if isinstance(value, list):
        return [
            _shrink_value(item, max_str, max_items, depth + 1)
            for item in value[:max_items]
        ]
    if isinstance(value, dict):
        keys = list(value)[:200]
        return {
            key: _shrink_value(value[key], max_str, max_items, depth + 1)
            for key in keys
        }
    return value


def _fit_result(payload: dict[str, Any]) -> dict[str, Any]:
    if _json_size(payload) <= MAX_RESULT_CHARS:
        return payload
    for max_str, max_items in ((4000, 100), (1000, 25), (200, 5)):
        shrunk = _shrink_value(payload, max_str, max_items, 0)
        if isinstance(shrunk, dict):
            shrunk["truncated"] = True
            if _json_size(shrunk) <= MAX_RESULT_CHARS:
                return shrunk
    return {"truncated": True, "message": "Response exceeded the size limit."}
