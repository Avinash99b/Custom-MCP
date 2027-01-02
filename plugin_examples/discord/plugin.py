"""Discord connector plugin (bot token via the ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_discord`` and
resolves ``DiscordPlugin`` from the manifest entry ``plugin:DiscordPlugin``. It
advertises only ``api_key`` auth: the owner supplies a Discord **bot token**,
the core stores it at ``core.api_key`` and this plugin sends it as:

    Authorization: Bot <token>

All requests target the Discord API v10, ``https://discord.com/api/v10`` by
default, overridable with ``CUSTOM_MCP_DISCORD_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout.
* Guild/channel/user/message snowflake IDs are validated with a strict regex
  and path segments are quoted with ``urllib.parse.quote(value, safe="")``;
  raw input is never interpolated.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool`
  turns them into ``ToolResult.failure``. No credential is ever put in a result,
  a log line or a storage value, and raw upstream error bodies are never echoed.
* The tool set is static and does not depend on credentials, so
  ``list_tools()`` is fast and always works without any account state on the
  plugin instance.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests

from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    PluginContext,
    Status,
    Tool,
    ToolResult,
)

#: Reserved scoped secret key the core writes before ``on_api_key_set``.
CORE_API_KEY = "core.api_key"

#: Environment override for the API base URL (read at call time).
BASE_URL_ENV = "CUSTOM_MCP_DISCORD_BASE_URL"
DEFAULT_BASE_URL = "https://discord.com/api/v10"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

MAX_OUTPUT_CHARS = 150_000
MAX_NONCE_CHARS = 25
MAX_CONTENT_CHARS = 2000
MAX_EMOJI_CHARS = 200

DEFAULT_GUILD_LIMIT = 100
MAX_GUILD_LIMIT = 200
DEFAULT_MEMBER_LIMIT = 100
MAX_MEMBER_LIMIT = 1000
DEFAULT_MESSAGE_LIMIT = 50
MAX_MESSAGE_LIMIT = 100

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

_SNOWFLAKE_RE = re.compile(r"[0-9]{1,32}")


class _Fail(Exception):
    """An expected, structured tool failure."""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


# --------------------------------------------------------------------------
# HTTP plumbing
# --------------------------------------------------------------------------


def _base_url() -> str:
    """Return the API base URL from the environment (no trailing slash)."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


def _url(path: str) -> str:
    """Join the configured base URL with a leading-slash API path."""
    return f"{_base_url()}{path}"


def _seg(value: str) -> str:
    """Percent-encode a path segment so it cannot reshape the URL."""
    return quote(value, safe="")


def _request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> requests.Response:
    """Perform one upstream HTTP call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself.
    """
    return requests.request(
        method, url, params=params, json=json, headers=headers, timeout=timeout
    )


def _decode_json(response: Any) -> Any:
    """Return the decoded JSON body, or ``None`` when missing/malformed."""
    try:
        return response.json()
    except ValueError:
        return None


def _raise_for_status(code: int) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Discord rejected the bot token, or the bot lacks access to this resource. "
            "Check the token and the bot's permissions and intents.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Discord resource was not found.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Discord API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Discord API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"Discord returned status {code}.")


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _token_is_valid(value: Any) -> bool:
    """Return whether a stored value is a usable Discord bot token."""
    if not isinstance(value, str) or not value.strip():
        return False
    return not any(char in value for char in ("\r", "\n", "\x00"))


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 1000) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _opt_str(args: dict[str, Any], key: str, *, max_len: int = 1000) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if not value.strip():
        return None
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _snowflake_arg(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or _SNOWFLAKE_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be a numeric Discord snowflake id."
        )
    return value


def _opt_snowflake(args: dict[str, Any], key: str) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or _SNOWFLAKE_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be a numeric Discord snowflake id."
        )
    return value


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _limit_arg(args: dict[str, Any], default: int, maximum: int) -> int:
    """Return a page size clamped to ``1..maximum``."""
    value = args.get("limit", default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be an integer.")
    if value < 1:
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be at least 1.")
    return min(value, maximum)


def _content_arg(args: dict[str, Any]) -> str:
    value = args.get("content")
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, "'content' must be a non-empty string.")
    if len(value) > MAX_CONTENT_CHARS:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'content' must be at most {MAX_CONTENT_CHARS} characters."
        )
    return value


def _nonce_arg(args: dict[str, Any]) -> str | None:
    value = args.get("nonce")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, "'nonce' must be a non-empty string.")
    if len(value) > MAX_NONCE_CHARS:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'nonce' must be at most {MAX_NONCE_CHARS} characters."
        )
    if any(char in value for char in ("\r", "\n", "\x00")):
        raise _Fail(_INVALID_ARGUMENTS, "'nonce' contains unsupported characters.")
    return value


def _emoji_arg(args: dict[str, Any]) -> str:
    value = args.get("emoji")
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, "'emoji' must be a non-empty string.")
    if len(value) > MAX_EMOJI_CHARS:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'emoji' must be at most {MAX_EMOJI_CHARS} characters."
        )
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise _Fail(_INVALID_ARGUMENTS, "'emoji' contains control characters.")
    return value


def _bound_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = repr(payload)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Request fewer items or a smaller limit.",
    }


# --------------------------------------------------------------------------
# Response curation (safe subset of upstream objects)
# --------------------------------------------------------------------------

_USER_FIELDS = (
    "id",
    "username",
    "global_name",
    "discriminator",
    "bot",
    "verified",
    "locale",
)
_GUILD_FIELDS = (
    "id",
    "name",
    "icon",
    "description",
    "owner_id",
    "permissions",
    "features",
    "preferred_locale",
    "verification_level",
    "premium_tier",
    "approximate_member_count",
    "approximate_presence_count",
    "system_channel_id",
    "rules_channel_id",
    "nsfw_level",
)
_CHANNEL_FIELDS = (
    "id",
    "type",
    "guild_id",
    "name",
    "topic",
    "position",
    "parent_id",
    "nsfw",
    "rate_limit_per_user",
    "last_message_id",
    "flags",
    "permission_overwrites",
)
_ROLE_FIELDS = (
    "id",
    "name",
    "description",
    "permissions",
    "position",
    "color",
    "hoist",
    "managed",
    "mentionable",
    "icon",
    "unicode_emoji",
    "flags",
)
_MEMBER_FIELDS = (
    "nick",
    "roles",
    "joined_at",
    "premium_since",
    "deaf",
    "mute",
    "pending",
    "flags",
    "communication_disabled_until",
)


def _curate_user(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    return {field: data.get(field) for field in _USER_FIELDS}


def _curate_guild(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    return {field: data.get(field) for field in _GUILD_FIELDS}


def _curate_channel(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    return {field: data.get(field) for field in _CHANNEL_FIELDS}


def _curate_role(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    return {field: data.get(field) for field in _ROLE_FIELDS}


def _curate_member(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    curated: dict[str, Any] = {"user": _curate_user(data.get("user"))}
    for field in _MEMBER_FIELDS:
        value = data.get(field)
        if field == "roles" and isinstance(value, list):
            value = [role for role in value[:100] if isinstance(role, str)]
        curated[field] = value
    return curated


def _curate_message(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    author = data.get("author")
    attachments: list[dict[str, Any]] = []
    raw_attachments = data.get("attachments")
    if isinstance(raw_attachments, list):
        for item in raw_attachments[:25]:
            if isinstance(item, dict):
                attachments.append(
                    {
                        field: item.get(field)
                        for field in (
                            "id",
                            "filename",
                            "description",
                            "content_type",
                            "size",
                            "url",
                            "proxy_url",
                        )
                    }
                )
    embeds: list[dict[str, Any]] = []
    raw_embeds = data.get("embeds")
    if isinstance(raw_embeds, list):
        for item in raw_embeds[:10]:
            if isinstance(item, dict):
                embeds.append(
                    {
                        field: item.get(field)
                        for field in (
                            "title",
                            "type",
                            "description",
                            "url",
                            "timestamp",
                            "color",
                        )
                    }
                )
    mentions: list[dict[str, Any]] = []
    raw_mentions = data.get("mentions")
    if isinstance(raw_mentions, list):
        mentions = [_curate_user(item) for item in raw_mentions[:100] if isinstance(item, dict)]
    mention_roles = data.get("mention_roles")
    if isinstance(mention_roles, list):
        mention_roles = [role for role in mention_roles[:100] if isinstance(role, str)]

    return {
        "id": data.get("id"),
        "channel_id": data.get("channel_id"),
        "guild_id": data.get("guild_id"),
        "author": _curate_user(author) if isinstance(author, dict) else None,
        "content": data.get("content"),
        "timestamp": data.get("timestamp"),
        "edited_timestamp": data.get("edited_timestamp"),
        "tts": data.get("tts"),
        "mention_everyone": data.get("mention_everyone"),
        "mentions": mentions,
        "mention_roles": mention_roles if isinstance(mention_roles, list) else [],
        "attachments": attachments,
        "embeds": embeds,
        "pinned": data.get("pinned"),
        "type": data.get("type"),
        "flags": data.get("flags"),
    }


# --------------------------------------------------------------------------
# JSON-Schema fragments (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _b(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _snowflake_prop(desc: str) -> dict[str, Any]:
    return _s(
        desc,
        minLength=1,
        maxLength=32,
        pattern="^[0-9]{1,32}$",
    )


def _guild_id_prop() -> dict[str, Any]:
    return _snowflake_prop("Guild (server) snowflake ID (numeric string).")


def _channel_id_prop() -> dict[str, Any]:
    return _snowflake_prop("Channel snowflake ID (numeric string).")


def _message_id_prop() -> dict[str, Any]:
    return _snowflake_prop("Message snowflake ID (numeric string).")


def _user_id_prop() -> dict[str, Any]:
    return _snowflake_prop("User snowflake ID (numeric string).")


def _limit_prop(default: int, maximum: int) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": maximum,
        "default": default,
        "description": f"Page size (1-{maximum}, default {default}).",
    }


def _content_prop() -> dict[str, Any]:
    return _s(
        "Message text content (1-2000 characters).",
        minLength=1,
        maxLength=MAX_CONTENT_CHARS,
    )


def _emoji_prop() -> dict[str, Any]:
    return _s(
        "Reaction emoji: a Unicode emoji or a custom emoji in 'name:id' form.",
        minLength=1,
        maxLength=MAX_EMOJI_CHARS,
    )


def _opt_snowflake_prop(desc: str) -> dict[str, Any]:
    return _snowflake_prop(desc)


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Get the Discord bot user associated with the stored bot token (id, username, "
        "global_name, discriminator, bot, verified, locale). Side-effect free. Never "
        "returns the bot token.",
        dict,
    ),
    _Tool(
        "list_guilds",
        "List the guilds (servers) the bot is a member of. Side-effect free. limit is "
        "1-200 (default 100); optionally page with 'before' or 'after' guild snowflake "
        "IDs. No privileged intents are needed, but the bot must be installed in the guilds.",
        lambda: {
            "limit": _limit_prop(DEFAULT_GUILD_LIMIT, MAX_GUILD_LIMIT),
            "before": _opt_snowflake_prop(
                "Return guilds before this guild snowflake ID (pagination)."
            ),
            "after": _opt_snowflake_prop(
                "Return guilds after this guild snowflake ID (pagination)."
            ),
        },
    ),
    _Tool(
        "get_guild",
        "Get one guild (server) by snowflake ID. Side-effect free. Set 'with_counts' "
        "to include approximate member and presence counts. Requires the bot to be a "
        "member of the guild.",
        lambda: {
            "guild_id": _guild_id_prop(),
            "with_counts": _b(
                "Include approximate_member_count and approximate_presence_count."
            ),
        },
        ("guild_id",),
    ),
    _Tool(
        "list_guild_channels",
        "List the channels of a guild (server) by guild snowflake ID. Side-effect free. "
        "Requires the bot to be in the guild and VIEW_CHANNEL permission to see channels.",
        lambda: {"guild_id": _guild_id_prop()},
        ("guild_id",),
    ),
    _Tool(
        "get_channel",
        "Get one channel by snowflake ID. Side-effect free. Requires VIEW_CHANNEL "
        "permission on the channel.",
        lambda: {"channel_id": _channel_id_prop()},
        ("channel_id",),
    ),
    _Tool(
        "list_guild_members",
        "List members of a guild (server), optionally paging with 'after' (a user "
        "snowflake ID). Side-effect free. limit is 1-1000 (default 100). Requires the "
        "privileged GUILD_MEMBERS intent to be enabled for the bot.",
        lambda: {
            "guild_id": _guild_id_prop(),
            "limit": _limit_prop(DEFAULT_MEMBER_LIMIT, MAX_MEMBER_LIMIT),
            "after": _opt_snowflake_prop(
                "Return members after this user snowflake ID (pagination)."
            ),
        },
        ("guild_id",),
    ),
    _Tool(
        "get_guild_member",
        "Get one member of a guild by guild and user snowflake IDs. Side-effect free. "
        "Requires the privileged GUILD_MEMBERS intent (and the bot to share the guild).",
        lambda: {"guild_id": _guild_id_prop(), "user_id": _user_id_prop()},
        ("guild_id", "user_id"),
    ),
    _Tool(
        "list_guild_roles",
        "List the roles of a guild (server) by guild snowflake ID. Side-effect free. "
        "Requires the bot to be in the guild.",
        lambda: {"guild_id": _guild_id_prop()},
        ("guild_id",),
    ),
    _Tool(
        "list_channel_messages",
        "List recent messages in a channel, newest first. Side-effect free. limit is "
        "1-100 (default 50). At most one of 'before', 'after' or 'around' message "
        "snowflake ID may be supplied. Reading message content requires the privileged "
        "MESSAGE CONTENT intent and VIEW_CHANNEL and READ_MESSAGE_HISTORY permissions.",
        lambda: {
            "channel_id": _channel_id_prop(),
            "limit": _limit_prop(DEFAULT_MESSAGE_LIMIT, MAX_MESSAGE_LIMIT),
            "before": _opt_snowflake_prop(
                "Return messages before this message snowflake ID."
            ),
            "after": _opt_snowflake_prop(
                "Return messages after this message snowflake ID."
            ),
            "around": _opt_snowflake_prop(
                "Return messages around this message snowflake ID."
            ),
        },
        ("channel_id",),
    ),
    _Tool(
        "get_channel_message",
        "Get one message in a channel by channel and message snowflake IDs. "
        "Side-effect free. Reading message content requires the privileged MESSAGE "
        "CONTENT intent and VIEW_CHANNEL and READ_MESSAGE_HISTORY permissions.",
        lambda: {
            "channel_id": _channel_id_prop(),
            "message_id": _message_id_prop(),
        },
        ("channel_id", "message_id"),
    ),
    _Tool(
        "send_message",
        "Side effect: post a new message to a channel as the bot. content is required "
        "(1-2000 characters); optional tts boolean and nonce (<=25 characters). "
        "Requires SEND_MESSAGES permission. Returns the created message.",
        lambda: {
            "channel_id": _channel_id_prop(),
            "content": _content_prop(),
            "tts": _b("Whether to send the message as text-to-speech."),
            "nonce": _s(
                "Optional idempotency nonce (at most 25 characters).",
                minLength=1,
                maxLength=MAX_NONCE_CHARS,
            ),
        },
        ("channel_id", "content"),
    ),
    _Tool(
        "edit_message",
        "Side effect: edit a message's text in place. The bot can only edit messages "
        "it authored itself. content is required (1-2000 characters). Requires "
        "SEND_MESSAGES permission in the channel. Returns the updated message.",
        lambda: {
            "channel_id": _channel_id_prop(),
            "message_id": _message_id_prop(),
            "content": _content_prop(),
        },
        ("channel_id", "message_id", "content"),
    ),
    _Tool(
        "delete_message",
        "DESTRUCTIVE: permanently delete a message from a channel. This cannot be "
        "undone. Requires MANAGE_MESSAGES to delete other users' messages (the bot "
        "can delete its own messages in channels where it can send messages).",
        lambda: {
            "channel_id": _channel_id_prop(),
            "message_id": _message_id_prop(),
        },
        ("channel_id", "message_id"),
    ),
    _Tool(
        "add_reaction",
        "Side effect: add a reaction emoji to a message as the bot (@me). emoji is a "
        "Unicode emoji or a custom emoji in 'name:id' form. Requires ADD_REACTIONS and "
        "VIEW_CHANNEL and READ_MESSAGE_HISTORY permissions. Returns whether the "
        "reaction was added.",
        lambda: {
            "channel_id": _channel_id_prop(),
            "message_id": _message_id_prop(),
            "emoji": _emoji_prop(),
        },
        ("channel_id", "message_id", "emoji"),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class DiscordPlugin(MCPPlugin):
    """Discord connector backed by one stored bot token."""

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)

    # --- required methods --------------------------------------------

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.API_KEY]

    def list_tools(self) -> list[Tool]:
        return [
            Tool(
                name=spec.name,
                description=spec.description,
                input_schema={
                    "type": "object",
                    "properties": spec.props(),
                    "required": list(spec.required),
                    "additionalProperties": False,
                },
            )
            for spec in _TOOLS
        ]

    def connect(self) -> ConnectResult:
        if self._token() is None:
            return ConnectResult(status=Status.NOT_CONNECTED, message="No Discord bot token.")
        status = self._probe()
        messages = {
            Status.CONNECTED: "Connected with the stored Discord bot token.",
            Status.AUTH_EXPIRED: "Discord rejected the bot token.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "Discord is unavailable.")
        )

    def ping(self) -> Status:
        if self._token() is None:
            return Status.NOT_CONNECTED
        return self._probe()

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if name not in _TOOL_NAMES:
            return ToolResult.failure(_NOT_FOUND, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            return ToolResult.failure(_INVALID_ARGUMENTS, "Arguments must be an object.")
        try:
            handler = getattr(self, f"_tool_{name}")
            result = handler(args)
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)
        return ToolResult.success(_bound_output(result))

    # --- credential hooks --------------------------------------------

    def on_api_key_set(self, api_key: str) -> None:
        if _token_is_valid(api_key):
            self.ctx.log("info", "Discord bot token stored.")
        else:
            self.ctx.log(
                "warning", "Discord bot token is empty or contains unsupported characters."
            )

    # --- credential helpers ------------------------------------------

    def _token(self) -> str | None:
        token = self.ctx.secrets.get(CORE_API_KEY)
        return token if _token_is_valid(token) else None

    def _require_token(self) -> str:
        token = self._token()
        if token is None:
            raise _Fail(
                _AUTH_EXPIRED,
                "No valid Discord bot token is stored. Connect the plugin with a bot token.",
            )
        return token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bot {self._require_token()}",
            "Accept": "application/json",
            "User-Agent": "CustomMCP-Discord/1.0",
        }

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        try:
            response = _request(
                "GET",
                _url("/users/@me"),
                headers=self._headers(),
                timeout=PROBE_TIMEOUT,
            )
            code = int(response.status_code)
        except requests.RequestException:
            return Status.ERROR
        if 200 <= code < 300:
            return Status.CONNECTED
        if code in (401, 403):
            return Status.AUTH_EXPIRED
        return Status.ERROR

    # --- upstream plumbing -------------------------------------------

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        try:
            response = _request(
                method,
                _url(path),
                params=params,
                json=json_body,
                headers=self._headers(),
                timeout=HTTP_TIMEOUT,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Discord is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(code)
        return response

    def _read_dict(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Discord returned an invalid response.", True)
        return body

    def _read_list(self, path: str, params: dict[str, Any] | None = None) -> list[Any]:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if not isinstance(body, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Discord returned an invalid response.", True)
        return body

    def _write_json(
        self, method: str, path: str, *, json_body: Any, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = self._send(method, path, params=params, json_body=json_body)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Discord returned an invalid response.", True)
        return body

    # --- handlers: identity / guilds / channels ----------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        return _curate_user(self._read_dict("/users/@me"))

    def _tool_list_guilds(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _limit_arg(args, DEFAULT_GUILD_LIMIT, MAX_GUILD_LIMIT)
        params: dict[str, Any] = {"limit": limit}
        before = _opt_snowflake(args, "before")
        if before is not None:
            params["before"] = before
        after = _opt_snowflake(args, "after")
        if after is not None:
            params["after"] = after
        items = self._read_list("/users/@me/guilds", params)
        guilds = [_curate_guild(item) for item in items if isinstance(item, dict)]
        return {"guilds": guilds, "count": len(guilds), "limit": limit}

    def _tool_get_guild(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _snowflake_arg(args, "guild_id")
        params: dict[str, Any] = {}
        if args.get("with_counts") is not None:
            with_counts = _bool_arg(args, "with_counts", False)
            params["with_counts"] = "true" if with_counts else "false"
        data = self._read_dict(f"/guilds/{_seg(guild_id)}", params or None)
        return {"guild": _curate_guild(data)}

    def _tool_list_guild_channels(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _snowflake_arg(args, "guild_id")
        items = self._read_list(f"/guilds/{_seg(guild_id)}/channels")
        channels = [_curate_channel(item) for item in items if isinstance(item, dict)]
        return {"channels": channels, "count": len(channels)}

    def _tool_get_channel(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _snowflake_arg(args, "channel_id")
        return {"channel": _curate_channel(self._read_dict(f"/channels/{_seg(channel_id)}"))}

    def _tool_list_guild_members(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _snowflake_arg(args, "guild_id")
        limit = _limit_arg(args, DEFAULT_MEMBER_LIMIT, MAX_MEMBER_LIMIT)
        params: dict[str, Any] = {"limit": limit}
        after = _opt_snowflake(args, "after")
        if after is not None:
            params["after"] = after
        items = self._read_list(f"/guilds/{_seg(guild_id)}/members", params)
        members = [_curate_member(item) for item in items if isinstance(item, dict)]
        return {"members": members, "count": len(members), "limit": limit}

    def _tool_get_guild_member(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _snowflake_arg(args, "guild_id")
        user_id = _snowflake_arg(args, "user_id")
        path = f"/guilds/{_seg(guild_id)}/members/{_seg(user_id)}"
        return {"member": _curate_member(self._read_dict(path))}

    def _tool_list_guild_roles(self, args: dict[str, Any]) -> dict[str, Any]:
        guild_id = _snowflake_arg(args, "guild_id")
        items = self._read_list(f"/guilds/{_seg(guild_id)}/roles")
        roles = [_curate_role(item) for item in items if isinstance(item, dict)]
        return {"roles": roles, "count": len(roles)}

    # --- handlers: messages ------------------------------------------

    def _tool_list_channel_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _snowflake_arg(args, "channel_id")
        limit = _limit_arg(args, DEFAULT_MESSAGE_LIMIT, MAX_MESSAGE_LIMIT)
        cursor_args = ("before", "after", "around")
        selected = {key: _opt_snowflake(args, key) for key in cursor_args}
        present = [key for key, value in selected.items() if value is not None]
        if len(present) > 1:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "At most one of 'before', 'after' or 'around' may be supplied.",
            )
        params: dict[str, Any] = {"limit": limit}
        for key, value in selected.items():
            if value is not None:
                params[key] = value
        items = self._read_list(f"/channels/{_seg(channel_id)}/messages", params)
        messages = [_curate_message(item) for item in items if isinstance(item, dict)]
        return {"messages": messages, "count": len(messages), "limit": limit}

    def _tool_get_channel_message(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _snowflake_arg(args, "channel_id")
        message_id = _snowflake_arg(args, "message_id")
        path = f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}"
        return {"message": _curate_message(self._read_dict(path))}

    def _tool_send_message(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _snowflake_arg(args, "channel_id")
        content = _content_arg(args)
        body: dict[str, Any] = {"content": content}
        if args.get("tts") is not None:
            body["tts"] = _bool_arg(args, "tts", False)
        nonce = _nonce_arg(args)
        if nonce is not None:
            body["nonce"] = nonce
        data = self._write_json(
            "POST", f"/channels/{_seg(channel_id)}/messages", json_body=body
        )
        return {"message": _curate_message(data)}

    def _tool_edit_message(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _snowflake_arg(args, "channel_id")
        message_id = _snowflake_arg(args, "message_id")
        content = _content_arg(args)
        path = f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}"
        data = self._write_json("PATCH", path, json_body={"content": content})
        return {"message": _curate_message(data)}

    def _tool_delete_message(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _snowflake_arg(args, "channel_id")
        message_id = _snowflake_arg(args, "message_id")
        path = f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}"
        self._send("DELETE", path)
        return {"deleted": True, "channel_id": channel_id, "message_id": message_id}

    def _tool_add_reaction(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = _snowflake_arg(args, "channel_id")
        message_id = _snowflake_arg(args, "message_id")
        emoji = _emoji_arg(args)
        path = (
            f"/channels/{_seg(channel_id)}/messages/{_seg(message_id)}"
            f"/reactions/{_seg(emoji)}/@me"
        )
        self._send("PUT", path)
        return {
            "added": True,
            "channel_id": channel_id,
            "message_id": message_id,
            "emoji": emoji,
        }
