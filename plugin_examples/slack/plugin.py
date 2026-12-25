"""Slack connector plugin (bot/user token auth, ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_slack`` and
resolves ``SlackPlugin`` from the manifest entry ``plugin:SlackPlugin``. The
owner supplies one Slack **bot** token (``xoxb-``) or **user** token (``xoxp-``);
the core stores it at ``core.api_key`` and this plugin sends it as
``Authorization: Bearer <token>`` to the Slack Web API.

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper, always with a finite timeout, so tests can
  monkeypatch exactly one symbol and no call can hang a worker thread.
* Slack's Web API returns **HTTP 200** with ``{"ok": false, "error": "..."}`` for
  most failures. :meth:`SlackPlugin._call` checks ``ok`` and maps the ``error``
  code into the SDK failure vocabulary (``auth_expired``, ``not_found``,
  ``rate_limited``, ``upstream_error``).
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
* No token is ever copied into a tool result, description, schema, storage value
  or log line.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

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

#: Environment override for the Slack Web API base URL (read at call time).
BASE_URL_ENV = "CUSTOM_MCP_SLACK_BASE_URL"
DEFAULT_BASE_URL = "https://slack.com/api"

#: HTTP timeouts. The host kills a tool call at 30 s and a ping at 10 s, so
#: stay clearly below both.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: Methods Slack documents as form-only; they ignore a JSON body. Sending GET
#: query parameters is the safest cross-method encoding for these reads.
_READ_METHODS = frozenset(
    {
        "auth.test",
        "conversations.info",
        "conversations.history",
        "conversations.list",
        "conversations.replies",
        "files.info",
        "files.list",
        "chat.getPermalink",
        "users.info",
        "users.list",
        "users.profile.get",
        "usergroups.list",
    }
)

#: Result/output bounds.
MAX_OUTPUT_CHARS = 150_000
MAX_ERROR_CHARS = 300
MAX_TEXT_CHARS = 40_000

#: Page-size defaults and caps per endpoint.
DEFAULT_CHANNEL_LIMIT = 100
MAX_CHANNEL_LIMIT = 1000
DEFAULT_HISTORY_LIMIT = 100
MAX_HISTORY_LIMIT = 200
DEFAULT_USER_LIMIT = 100
MAX_USER_LIMIT = 500
DEFAULT_FILE_LIMIT = 100
MAX_FILE_LIMIT = 200

_AUTH_EXPIRED = "auth_expired"
_NOT_FOUND = "not_found"
_RATE_LIMITED = "rate_limited"
_UPSTREAM_ERROR = "upstream_error"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_INVALID_ARGUMENTS = "invalid_arguments"

#: Slack ``error`` codes grouped by the SDK failure they map to.
_AUTH_ERRORS = frozenset(
    {
        "not_authed",
        "invalid_auth",
        "account_inactive",
        "token_revoked",
        "token_expired",
        "missing_scope",
        "not_allowed_token_type",
        "no_permission",
    }
)
_NOT_FOUND_ERRORS = frozenset(
    {"channel_not_found", "user_not_found", "file_not_found", "message_not_found"}
)
_RATE_ERRORS = frozenset({"ratelimited", "rate_limited"})
#: Documented transient Slack conditions that are worth retrying.
_TRANSIENT_ERRORS = frozenset(
    {
        "fatal_error",
        "internal_error",
        "service_unavailable",
        "request_timeout",
        "accesslimited",
    }
)

_CHANNEL_TYPES = frozenset({"public_channel", "private_channel", "mpim", "im"})

_TS_RE = re.compile(r"[0-9]{1,20}(?:\.[0-9]{1,10})?")
_CHANNEL_RE = re.compile(r"[A-Za-z0-9#@._-]{1,120}")
_USER_RE = re.compile(r"[A-Za-z0-9@._-]{1,120}")
_FILE_RE = re.compile(r"[A-Za-z0-9_-]{1,120}")
_EMOJI_RE = re.compile(r"[A-Za-z0-9_+-]{1,100}")
_CHANNEL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")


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
    """Return the Slack Web API base URL without a trailing slash."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


def _form_value(value: Any) -> str:
    """Encode one Slack parameter for form/query transport."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        # Slack expects JSON-encoded strings for structured args (e.g. blocks).
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def _form_params(payload: dict[str, Any]) -> dict[str, str]:
    return {
        key: _form_value(value)
        for key, value in payload.items()
        if value is not None
    }


def _request(
    method_name: str,
    payload: dict[str, Any],
    *,
    token: str,
    timeout: float = HTTP_TIMEOUT,
) -> requests.Response:
    """Perform one Slack Web API call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself. The token is
    sent only in the ``Authorization`` header, never in the body or query string.

    Slack ignores JSON bodies on methods that only advertise
    ``application/x-www-form-urlencoded``. Reads therefore use GET query
    parameters and writes use a form-encoded POST; both carry every argument.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    params = _form_params(payload)
    url = f"{_base_url()}/{method_name}"
    if method_name in _READ_METHODS:
        return requests.get(url, params=params, headers=headers, timeout=timeout)
    return requests.post(url, data=params, headers=headers, timeout=timeout)


def _decode_payload(response: Any) -> dict[str, Any] | None:
    """Return a JSON object body, or ``None`` when missing/malformed."""
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _clip(text: str, limit: int = MAX_ERROR_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _failure_for_error(error: str) -> _Fail:
    """Map a Slack ``error`` code to a structured ``_Fail``."""
    code = error.lower()
    if code in _AUTH_ERRORS:
        return _Fail(
            _AUTH_EXPIRED,
            f"Slack rejected the credential or its scopes ({code}).",
        )
    if code in _NOT_FOUND_ERRORS:
        return _Fail(_NOT_FOUND, f"Slack could not find that resource ({code}).")
    if code in _RATE_ERRORS:
        return _Fail(_RATE_LIMITED, "Slack rate limit reached; retry later.", True)
    if code in _TRANSIENT_ERRORS:
        return _Fail(
            _UPSTREAM_UNAVAILABLE,
            f"Slack is temporarily unavailable ({code}).",
            True,
        )
    detail = f" ({code})" if code else ""
    return _Fail(_UPSTREAM_ERROR, f"Slack returned an error{detail}.")


def _ts_str(value: Any) -> str | None:
    """Return a Slack ``ts``/timestamp as a string, or ``None``."""
    if value is None:
        return None
    return str(value)


def _dig(obj: Any, *path: str) -> Any:
    for part in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _bound_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = json.dumps(payload, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Lower the limit or paginate with the cursor.",
    }


# --------------------------------------------------------------------------
# Argument validation helpers
# --------------------------------------------------------------------------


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


def _limit_arg(args: dict[str, Any], key: str, default: int, *, cap: int) -> int:
    """Validate a page-size argument and clamp it to ``[1, cap]``."""
    value = args.get(key, default)
    if value is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' is required.")
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer.")
    if value < 1:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at least 1.")
    return min(value, cap)


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _ts_arg(args: dict[str, Any], key: str, *, required: bool = False) -> str | None:
    value = args.get(key)
    if value is None:
        if required:
            raise _Fail(_INVALID_ARGUMENTS, f"'{key}' is required.")
        return None
    if not isinstance(value, str) or _TS_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Slack timestamp string like '1700000000.000100'.",
        )
    return value


def _channel_arg(args: dict[str, Any], key: str = "channel") -> str:
    value = _req_str(args, key, max_len=120)
    if _CHANNEL_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _user_arg(args: dict[str, Any], key: str = "user") -> str:
    value = _req_str(args, key, max_len=120)
    if _USER_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _file_arg(args: dict[str, Any], key: str = "file") -> str:
    value = _req_str(args, key, max_len=120)
    if _FILE_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _emoji_arg(args: dict[str, Any], key: str = "name") -> str:
    value = _req_str(args, key, max_len=100)
    if _EMOJI_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be an emoji name without colons, e.g. 'thumbsup'.",
        )
    return value


def _blocks_arg(args: dict[str, Any], key: str = "blocks") -> list[dict[str, Any]] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty array of blocks.")
    if len(value) > 50:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must contain at most 50 blocks.")
    if not all(isinstance(item, dict) for item in value):
        raise _Fail(_INVALID_ARGUMENTS, f"Each item of '{key}' must be an object.")
    return value


def _channel_types_arg(args: dict[str, Any]) -> str:
    value = _opt_str(args, "types", max_len=100) or "public_channel"
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if not parts or any(part not in _CHANNEL_TYPES for part in parts):
        raise _Fail(
            _INVALID_ARGUMENTS,
            "'types' must be a comma-separated subset of public_channel, "
            "private_channel, mpim, im.",
        )
    return ",".join(parts)


# --------------------------------------------------------------------------
# Result shaping helpers
# --------------------------------------------------------------------------


def _channel_summary(channel: Any) -> dict[str, Any] | None:
    if not isinstance(channel, dict):
        return None
    return {
        "id": channel.get("id"),
        "name": channel.get("name"),
        "is_private": channel.get("is_private"),
        "is_archived": channel.get("is_archived"),
        "is_im": channel.get("is_im"),
        "is_mpim": channel.get("is_mpim"),
        "num_members": channel.get("num_members"),
        "topic": _dig(channel, "topic", "value"),
        "purpose": _dig(channel, "purpose", "value"),
    }


def _user_summary(user: Any) -> dict[str, Any] | None:
    if not isinstance(user, dict):
        return None
    profile = user.get("profile") if isinstance(user.get("profile"), dict) else {}
    return {
        "id": user.get("id"),
        "name": user.get("name"),
        "real_name": user.get("real_name") or profile.get("real_name"),
        "display_name": profile.get("display_name"),
        "email": profile.get("email"),
        "title": profile.get("title"),
        "is_bot": user.get("is_bot"),
        "is_admin": user.get("is_admin"),
        "deleted": user.get("deleted"),
        "tz": user.get("tz"),
    }


def _file_summary(file: Any) -> dict[str, Any] | None:
    if not isinstance(file, dict):
        return None
    return {
        "id": file.get("id"),
        "name": file.get("name"),
        "title": file.get("title"),
        "mimetype": file.get("mimetype"),
        "filetype": file.get("filetype"),
        "size": file.get("size"),
        "created": _ts_str(file.get("created")),
        "user": file.get("user"),
        "permalink": file.get("permalink"),
    }


def _message_summary(message: Any) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return None
    reactions = message.get("reactions")
    return {
        "type": message.get("type"),
        "subtype": message.get("subtype"),
        "user": message.get("user"),
        "bot_id": message.get("bot_id"),
        "text": _clip(str(message.get("text") or ""), 2_000),
        "ts": _ts_str(message.get("ts")),
        "thread_ts": _ts_str(message.get("thread_ts")),
        "reply_count": message.get("reply_count"),
        "reactions": reactions if isinstance(reactions, list) else None,
    }


def _post_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "channel": payload.get("channel"),
        "ts": _ts_str(payload.get("ts")),
        "message": _message_summary(payload.get("message")),
    }


def _next_cursor(payload: dict[str, Any]) -> str | None:
    cursor = _dig(payload, "response_metadata", "next_cursor")
    return cursor if isinstance(cursor, str) and cursor else None


# --------------------------------------------------------------------------
# JSON-Schema helpers (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _i(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": desc, **extra}


def _b(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "boolean", "description": desc, **extra}


def _channel_prop() -> dict[str, Any]:
    return _s(
        "Slack channel id (e.g. 'C0123456789') or channel name.",
        minLength=1,
        maxLength=120,
    )


def _user_prop() -> dict[str, Any]:
    return _s(
        "Slack user id (e.g. 'U0123456789') or '@name'.",
        minLength=1,
        maxLength=120,
    )


def _ts_prop(desc: str) -> dict[str, Any]:
    return _s(desc, pattern=_TS_RE.pattern, maxLength=40)


def _blocks_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "description": "Slack Block Kit blocks (array of block objects, max 50).",
        "items": {"type": "object"},
        "maxItems": 50,
    }


def _optional_channel_prop() -> dict[str, Any]:
    return _s(
        "Only files shared in this channel (id or name).",
        minLength=1,
        maxLength=120,
    )


def _unfurl_props() -> dict[str, Any]:
    return {
        "unfurl_links": _b("Unfurl text URLs in the message (Slack default: off)."),
        "unfurl_media": _b("Unfurl media in the message (Slack default: on)."),
    }


def _channel_summary_props(limit_default: int, limit_cap: int) -> dict[str, Any]:
    return {
        "limit": _i(
            f"Maximum channels to return (default {limit_default}, max {limit_cap}).",
            minimum=1,
            maximum=limit_cap,
            default=limit_default,
        ),
        "cursor": _s("Pagination cursor from a previous page's next_cursor."),
    }


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Call Slack auth.test and report the token's team, user and bot identity. "
        "Returns only presence booleans about the credential, never any part of it.",
        dict,
    ),
    _Tool(
        "post_message",
        "Post a message to a channel as the connected bot or user. Supports Block Kit "
        "and threaded replies. Returns the new message ts (timestamp).",
        lambda: {
            "channel": _channel_prop(),
            "text": _s(
                "Message text (also the fallback when 'blocks' is supplied).",
                minLength=1,
                maxLength=MAX_TEXT_CHARS,
            ),
            "blocks": _blocks_prop(),
            "thread_ts": _ts_prop("Optional parent message ts to reply in a thread."),
            "reply_broadcast": _b(
                "Also broadcast a threaded reply to the channel (default false)."
            ),
            **_unfurl_props(),
        },
        ("channel", "text"),
    ),
    _Tool(
        "reply_in_thread",
        "Reply to an existing message thread. 'thread_ts' is required. Returns the new reply's ts.",
        lambda: {
            "channel": _channel_prop(),
            "thread_ts": _ts_prop("Parent message ts to reply under (required)."),
            "text": _s(
                "Reply text (also the fallback when 'blocks' is supplied).",
                minLength=1,
                maxLength=MAX_TEXT_CHARS,
            ),
            "blocks": _blocks_prop(),
            "reply_broadcast": _b("Also broadcast the reply to the channel (default false)."),
            **_unfurl_props(),
        },
        ("channel", "thread_ts", "text"),
    ),
    _Tool(
        "update_message",
        "Update the text and/or Block Kit of a message the token authored. "
        "Returns the updated message's ts.",
        lambda: {
            "channel": _channel_prop(),
            "ts": _ts_prop("ts of the message to update (required)."),
            "text": _s("New message text (optional if 'blocks' is supplied)."),
            "blocks": _blocks_prop(),
        },
        ("channel", "ts"),
    ),
    _Tool(
        "delete_message",
        "DESTRUCTIVE: delete a message the token authored. This cannot be undone.",
        lambda: {
            "channel": _channel_prop(),
            "ts": _ts_prop("ts of the message to delete (required)."),
        },
        ("channel", "ts"),
    ),
    _Tool(
        "list_channels",
        "List conversations (channels) the token can see, with pagination.",
        lambda: {
            "types": _s(
                "Comma-separated conversation types: public_channel, private_channel, "
                "mpim, im (default 'public_channel')."
            ),
            "exclude_archived": _b("Exclude archived channels (default false)."),
            **_channel_summary_props(DEFAULT_CHANNEL_LIMIT, MAX_CHANNEL_LIMIT),
        },
    ),
    _Tool(
        "get_channel",
        "Get metadata for one channel: name, privacy, archive state, topic and purpose.",
        lambda: {"channel": _channel_prop()},
        ("channel",),
    ),
    _Tool(
        "create_channel",
        "Create a public or private channel. Side effect: a real channel is created.",
        lambda: {
            "name": _s(
                "Channel name (lowercase letters, digits, '-' and '_' are safest).",
                minLength=1,
                maxLength=80,
            ),
            "is_private": _b("Create a private channel (default false)."),
        },
        ("name",),
    ),
    _Tool(
        "get_channel_history",
        "Read recent messages from a channel, newest first, with pagination.",
        lambda: {
            "channel": _channel_prop(),
            "limit": _i(
                f"Maximum messages (default {DEFAULT_HISTORY_LIMIT}, max {MAX_HISTORY_LIMIT}).",
                minimum=1,
                maximum=MAX_HISTORY_LIMIT,
                default=DEFAULT_HISTORY_LIMIT,
            ),
            "oldest": _ts_prop("Only messages at or after this ts."),
            "latest": _ts_prop("Only messages at or before this ts."),
            "inclusive": _b("Include messages matching oldest/latest (default false)."),
            "cursor": _s("Pagination cursor from a previous page's next_cursor."),
        },
        ("channel",),
    ),
    _Tool(
        "get_thread_replies",
        "Read the replies in a message thread, with pagination.",
        lambda: {
            "channel": _channel_prop(),
            "ts": _ts_prop("ts of the parent message (required)."),
            "limit": _i(
                f"Maximum replies (default {DEFAULT_HISTORY_LIMIT}, max {MAX_HISTORY_LIMIT}).",
                minimum=1,
                maximum=MAX_HISTORY_LIMIT,
                default=DEFAULT_HISTORY_LIMIT,
            ),
            "oldest": _ts_prop("Only replies at or after this ts."),
            "latest": _ts_prop("Only replies at or before this ts."),
            "cursor": _s("Pagination cursor from a previous page's next_cursor."),
        },
        ("channel", "ts"),
    ),
    _Tool(
        "list_users",
        "List workspace users with pagination, including bots and deleted accounts.",
        lambda: {
            "limit": _i(
                f"Maximum users (default {DEFAULT_USER_LIMIT}, max {MAX_USER_LIMIT}).",
                minimum=1,
                maximum=MAX_USER_LIMIT,
                default=DEFAULT_USER_LIMIT,
            ),
            "cursor": _s("Pagination cursor from a previous page's next_cursor."),
        },
    ),
    _Tool(
        "get_user",
        "Get one user's id, name, real name, email, bot/admin flags and timezone.",
        lambda: {"user": _user_prop()},
        ("user",),
    ),
    _Tool(
        "get_user_profile",
        "Get one user's profile fields: display name, title, email, phone and status.",
        lambda: {
            "user": _user_prop(),
            "include_labels": _b("Include profile field labels (default false)."),
        },
        ("user",),
    ),
    _Tool(
        "open_conversation",
        "Open (or resume) a direct or multi-person conversation. Supply either one "
        "'channel' or a list of 'users', not both. Returns the conversation id.",
        lambda: {
            "channel": _channel_prop(),
            "users": {
                "type": "array",
                "description": "User ids for a direct/multi-person conversation (1-8).",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 8,
            },
        },
    ),
    _Tool(
        "add_reaction",
        "Add an emoji reaction to a message.",
        lambda: {
            "channel": _channel_prop(),
            "timestamp": _ts_prop("ts of the message to react to (required)."),
            "name": _s(
                "Emoji name without colons, e.g. 'thumbsup' or 'white_check_mark'.",
                minLength=1,
                maxLength=100,
            ),
        },
        ("channel", "timestamp", "name"),
    ),
    _Tool(
        "remove_reaction",
        "Remove an emoji reaction that the token's identity added to a message.",
        lambda: {
            "channel": _channel_prop(),
            "timestamp": _ts_prop("ts of the message to un-react (required)."),
            "name": _s(
                "Emoji name without colons, e.g. 'thumbsup'.",
                minLength=1,
                maxLength=100,
            ),
        },
        ("channel", "timestamp", "name"),
    ),
    _Tool(
        "list_files",
        "List files visible to the token, optionally filtered by channel, user or type.",
        lambda: {
            "channel": _optional_channel_prop(),
            "user": _user_prop(),
            "types": _s("Comma-separated file types, e.g. 'images,pdfs'."),
            "limit": _i(
                f"Maximum files (default {DEFAULT_FILE_LIMIT}, max {MAX_FILE_LIMIT}).",
                minimum=1,
                maximum=MAX_FILE_LIMIT,
                default=DEFAULT_FILE_LIMIT,
            ),
            "page": _i(
                "1-based page number from a previous result's next_page.",
                minimum=1,
                default=1,
            ),
        },
    ),
    _Tool(
        "get_file_info",
        "Get metadata for one file by id (name, type, size, creator, permalink).",
        lambda: {"file": _s("Slack file id, e.g. 'F0123456789'.", minLength=1)},
        ("file",),
    ),
    _Tool(
        "get_permalink",
        "Get the permanent shareable URL for a message.",
        lambda: {
            "channel": _channel_prop(),
            "message_ts": _ts_prop("ts of the message (required)."),
        },
        ("channel", "message_ts"),
    ),
    _Tool(
        "set_channel_topic",
        "Set a channel's topic. Side effect: visible to channel members.",
        lambda: {
            "channel": _channel_prop(),
            "topic": _s("New topic text.", maxLength=250),
        },
        ("channel", "topic"),
    ),
    _Tool(
        "invite_user",
        "Invite a user to a channel. Side effect: the user is added to the channel.",
        lambda: {
            "channel": _channel_prop(),
            "user": _user_prop(),
            "force": _b("Force the invite for restricted channels (default false)."),
        },
        ("channel", "user"),
    ),
    _Tool(
        "list_usergroups",
        "List user groups (handles that can be notified with @group) in the workspace.",
        lambda: {
            "include_users": _b("Include each group's member ids (default false)."),
            "include_disabled": _b("Include disabled groups (default false)."),
            "include_count": _b("Include each group's user count (default false)."),
        },
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class SlackPlugin(MCPPlugin):
    """Slack Web API connector backed by one stored bot/user token."""

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._statuses: dict[str, Status] = {}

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
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return ConnectResult(status=Status.NOT_CONNECTED, message="No Slack token.")
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored Slack token.",
            Status.AUTH_EXPIRED: "Slack rejected the token.",
        }
        return ConnectResult(status=status, message=messages.get(status, "Slack is unavailable."))

    def ping(self) -> Status:
        if self._token() is None:
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return Status.NOT_CONNECTED
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        return status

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

    # --- credential helpers ------------------------------------------

    def _token(self) -> str | None:
        value = self.ctx.secrets.get(CORE_API_KEY)
        if isinstance(value, str) and value.strip():
            return value
        return None

    def _require_token(self) -> str:
        token = self._token()
        if token is None:
            raise _Fail(_AUTH_EXPIRED, "No Slack token is stored. Connect the plugin.")
        return token

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        token = self._token()
        if token is None:
            return Status.NOT_CONNECTED
        try:
            response = _request("auth.test", {}, token=token, timeout=PROBE_TIMEOUT)
        except requests.RequestException:
            return Status.ERROR
        code = int(response.status_code)
        if code in (401, 403):
            return Status.AUTH_EXPIRED
        if not 200 <= code < 300:
            return Status.ERROR
        payload = _decode_payload(response)
        if payload is None:
            return Status.ERROR
        if payload.get("ok") is True:
            return Status.CONNECTED
        error = payload.get("error")
        if isinstance(error, str) and error.lower() in _AUTH_ERRORS:
            return Status.AUTH_EXPIRED
        return Status.ERROR

    # --- upstream call -----------------------------------------------

    def _call(
        self,
        method_name: str,
        payload: dict[str, Any],
        *,
        timeout: float = HTTP_TIMEOUT,
    ) -> dict[str, Any]:
        """Call a Slack method and map its outcome to success or ``_Fail``."""
        token = self._require_token()
        try:
            response = _request(method_name, payload, token=token, timeout=timeout)
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "The Slack API is unavailable.", True) from exc
        code = int(response.status_code)
        if code in (401, 403):
            raise _Fail(_AUTH_EXPIRED, "Slack rejected the token.")
        if code == 429:
            raise _Fail(_RATE_LIMITED, "Slack rate limit reached; retry later.", True)
        if code >= 500:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "The Slack API is unavailable.", True)
        if not 200 <= code < 300:
            raise _Fail(_UPSTREAM_ERROR, f"Slack returned HTTP status {code}.")
        body = _decode_payload(response)
        if body is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Slack returned an invalid response.", True)
        if body.get("ok") is not True:
            error = body.get("error")
            raise _failure_for_error(error if isinstance(error, str) else "")
        return body

    # --- message tools -----------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        token = self._token()
        result: dict[str, Any] = {
            "mode": AuthMode.API_KEY.value,
            "connected": False,
            "credential_present": token is not None,
        }
        if token is None:
            return result
        data = self._call("auth.test", {})
        result.update(
            {
                "connected": True,
                "ok": True,
                "url": data.get("url"),
                "team": data.get("team"),
                "user": data.get("user"),
                "team_id": data.get("team_id"),
                "user_id": data.get("user_id"),
                "bot_id": data.get("bot_id"),
                "is_enterprise_install": data.get("is_enterprise_install"),
            }
        )
        return result

    def _message_payload(self, args: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        text = _opt_str(args, "text", max_len=MAX_TEXT_CHARS)
        blocks = _blocks_arg(args)
        if text is not None:
            payload["text"] = text
        if blocks is not None:
            payload["blocks"] = blocks
        return payload

    def _tool_post_message(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        text = _req_str(args, "text", max_len=MAX_TEXT_CHARS)
        payload: dict[str, Any] = {"channel": channel, "text": text}
        blocks = _blocks_arg(args)
        if blocks is not None:
            payload["blocks"] = blocks
        thread_ts = _ts_arg(args, "thread_ts")
        if thread_ts is not None:
            payload["thread_ts"] = thread_ts
        if args.get("reply_broadcast") is not None:
            payload["reply_broadcast"] = _bool_arg(args, "reply_broadcast", False)
        for key in ("unfurl_links", "unfurl_media"):
            if args.get(key) is not None:
                payload[key] = _bool_arg(args, key, False)
        return _post_result(self._call("chat.postMessage", payload))

    def _tool_reply_in_thread(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        thread_ts = _ts_arg(args, "thread_ts", required=True)
        text = _req_str(args, "text", max_len=MAX_TEXT_CHARS)
        payload: dict[str, Any] = {
            "channel": channel,
            "thread_ts": thread_ts,
            "text": text,
        }
        blocks = _blocks_arg(args)
        if blocks is not None:
            payload["blocks"] = blocks
        if args.get("reply_broadcast") is not None:
            payload["reply_broadcast"] = _bool_arg(args, "reply_broadcast", False)
        for key in ("unfurl_links", "unfurl_media"):
            if args.get(key) is not None:
                payload[key] = _bool_arg(args, key, False)
        return _post_result(self._call("chat.postMessage", payload))

    def _tool_update_message(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        ts = _ts_arg(args, "ts", required=True)
        payload: dict[str, Any] = {"channel": channel, "ts": ts}
        content = self._message_payload(args)
        if not content:
            raise _Fail(_INVALID_ARGUMENTS, "Provide 'text' or 'blocks' to update the message.")
        payload.update(content)
        return _post_result(self._call("chat.update", payload))

    def _tool_delete_message(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        ts = _ts_arg(args, "ts", required=True)
        data = self._call("chat.delete", {"channel": channel, "ts": ts})
        return {
            "ok": True,
            "channel": data.get("channel") or channel,
            "ts": _ts_str(data.get("ts")) or ts,
        }

    # --- channel tools -----------------------------------------------

    def _tool_list_channels(self, args: dict[str, Any]) -> dict[str, Any]:
        types = _channel_types_arg(args)
        limit = _limit_arg(args, "limit", DEFAULT_CHANNEL_LIMIT, cap=MAX_CHANNEL_LIMIT)
        payload: dict[str, Any] = {
            "types": types,
            "limit": limit,
            "exclude_archived": _bool_arg(args, "exclude_archived", False),
        }
        cursor = _opt_str(args, "cursor", max_len=500)
        if cursor is not None:
            payload["cursor"] = cursor
        data = self._call("conversations.list", payload)
        channels = data.get("channels")
        items = (
            [_channel_summary(item) for item in channels if isinstance(item, dict)]
            if isinstance(channels, list)
            else []
        )
        return {
            "count": len(items),
            "channels": items,
            "next_cursor": _next_cursor(data),
        }

    def _tool_get_channel(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        data = self._call("conversations.info", {"channel": channel})
        return {"channel": _channel_summary(data.get("channel"))}

    def _tool_create_channel(self, args: dict[str, Any]) -> dict[str, Any]:
        name = _req_str(args, "name", max_len=80)
        if _CHANNEL_NAME_RE.fullmatch(name) is None:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "'name' must start with a letter or digit and use only letters, "
                "digits, '-' and '_'.",
            )
        payload = {
            "name": name,
            "is_private": _bool_arg(args, "is_private", False),
        }
        data = self._call("conversations.create", payload)
        return {"channel": _channel_summary(data.get("channel"))}

    def _tool_get_channel_history(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        limit = _limit_arg(args, "limit", DEFAULT_HISTORY_LIMIT, cap=MAX_HISTORY_LIMIT)
        payload: dict[str, Any] = {"channel": channel, "limit": limit}
        for key in ("oldest", "latest"):
            value = _ts_arg(args, key)
            if value is not None:
                payload[key] = value
        if args.get("inclusive") is not None:
            payload["inclusive"] = _bool_arg(args, "inclusive", False)
        cursor = _opt_str(args, "cursor", max_len=500)
        if cursor is not None:
            payload["cursor"] = cursor
        data = self._call("conversations.history", payload)
        return self._messages_result(data)

    def _tool_get_thread_replies(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        ts = _ts_arg(args, "ts", required=True)
        limit = _limit_arg(args, "limit", DEFAULT_HISTORY_LIMIT, cap=MAX_HISTORY_LIMIT)
        payload: dict[str, Any] = {"channel": channel, "ts": ts, "limit": limit}
        for key in ("oldest", "latest"):
            value = _ts_arg(args, key)
            if value is not None:
                payload[key] = value
        cursor = _opt_str(args, "cursor", max_len=500)
        if cursor is not None:
            payload["cursor"] = cursor
        data = self._call("conversations.replies", payload)
        return self._messages_result(data)

    @staticmethod
    def _messages_result(data: dict[str, Any]) -> dict[str, Any]:
        raw = data.get("messages")
        items = (
            [_message_summary(item) for item in raw if isinstance(item, dict)]
            if isinstance(raw, list)
            else []
        )
        return {
            "count": len(items),
            "messages": items,
            "has_more": data.get("has_more"),
            "next_cursor": _next_cursor(data),
        }

    # --- user tools --------------------------------------------------

    def _tool_list_users(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _limit_arg(args, "limit", DEFAULT_USER_LIMIT, cap=MAX_USER_LIMIT)
        payload: dict[str, Any] = {"limit": limit}
        cursor = _opt_str(args, "cursor", max_len=500)
        if cursor is not None:
            payload["cursor"] = cursor
        data = self._call("users.list", payload)
        raw = data.get("members")
        items = (
            [_user_summary(item) for item in raw if isinstance(item, dict)]
            if isinstance(raw, list)
            else []
        )
        return {
            "count": len(items),
            "users": items,
            "next_cursor": _next_cursor(data),
        }

    def _tool_get_user(self, args: dict[str, Any]) -> dict[str, Any]:
        user = _user_arg(args)
        data = self._call("users.info", {"user": user})
        return {"user": _user_summary(data.get("user"))}

    def _tool_get_user_profile(self, args: dict[str, Any]) -> dict[str, Any]:
        user = _user_arg(args)
        payload: dict[str, Any] = {"user": user}
        if args.get("include_labels") is not None:
            payload["include_labels"] = _bool_arg(args, "include_labels", False)
        data = self._call("users.profile.get", payload)
        profile = data.get("profile") if isinstance(data.get("profile"), dict) else {}
        return {
            "profile": {
                "display_name": profile.get("display_name"),
                "real_name": profile.get("real_name"),
                "title": profile.get("title"),
                "email": profile.get("email"),
                "phone": profile.get("phone"),
                "status_text": profile.get("status_text"),
                "status_emoji": profile.get("status_emoji"),
                "image_192": profile.get("image_192"),
            }
        }

    def _tool_open_conversation(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _opt_str(args, "channel", max_len=120)
        users = args.get("users")
        if (channel is None) == (users is None):
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide exactly one of 'channel' or 'users'.",
            )
        payload: dict[str, Any] = {}
        if channel is not None:
            payload["channel"] = _channel_arg(args)
        else:
            if (
                not isinstance(users, list)
                or not 1 <= len(users) <= 8
                or not all(isinstance(item, str) and _USER_RE.fullmatch(item) for item in users)
            ):
                raise _Fail(
                    _INVALID_ARGUMENTS,
                    "'users' must contain 1-8 Slack user ids.",
                )
            payload["users"] = ",".join(users)
        data = self._call("conversations.open", payload)
        return {"channel": _channel_summary(data.get("channel"))}

    # --- reaction tools ----------------------------------------------

    def _tool_add_reaction(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        timestamp = _ts_arg(args, "timestamp", required=True)
        name = _emoji_arg(args)
        self._call(
            "reactions.add",
            {"channel": channel, "timestamp": timestamp, "name": name},
        )
        return {
            "ok": True,
            "channel": channel,
            "timestamp": timestamp,
            "name": name,
        }

    def _tool_remove_reaction(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        timestamp = _ts_arg(args, "timestamp", required=True)
        name = _emoji_arg(args)
        self._call(
            "reactions.remove",
            {"channel": channel, "timestamp": timestamp, "name": name},
        )
        return {
            "ok": True,
            "channel": channel,
            "timestamp": timestamp,
            "name": name,
        }

    # --- file tools --------------------------------------------------

    def _tool_list_files(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _limit_arg(args, "limit", DEFAULT_FILE_LIMIT, cap=MAX_FILE_LIMIT)
        page = args.get("page", 1)
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise _Fail(_INVALID_ARGUMENTS, "'page' must be a positive integer.")
        # `files.list` is offset-paged (`count`/`page` + a `paging` block), not
        # cursor-paged like the other list methods.
        payload: dict[str, Any] = {"count": limit, "page": page}
        channel = _opt_str(args, "channel", max_len=120)
        if channel is not None:
            if _CHANNEL_RE.fullmatch(channel) is None:
                raise _Fail(_INVALID_ARGUMENTS, "'channel' contains unsupported characters.")
            payload["channel"] = channel
        user = _opt_str(args, "user", max_len=120)
        if user is not None:
            if _USER_RE.fullmatch(user) is None:
                raise _Fail(_INVALID_ARGUMENTS, "'user' contains unsupported characters.")
            payload["user"] = user
        file_types = _opt_str(args, "types", max_len=100)
        if file_types is not None:
            payload["types"] = file_types
        data = self._call("files.list", payload)
        raw = data.get("files")
        items = (
            [_file_summary(item) for item in raw if isinstance(item, dict)]
            if isinstance(raw, list)
            else []
        )
        paging = data.get("paging") if isinstance(data.get("paging"), dict) else {}
        current = paging.get("page")
        pages = paging.get("pages")
        next_page: int | None = None
        if (
            isinstance(current, int)
            and not isinstance(current, bool)
            and isinstance(pages, int)
            and not isinstance(pages, bool)
            and current < pages
        ):
            next_page = current + 1
        return {
            "count": len(items),
            "files": items,
            "paging": paging or None,
            "next_page": next_page,
        }

    def _tool_get_file_info(self, args: dict[str, Any]) -> dict[str, Any]:
        file_id = _file_arg(args)
        data = self._call("files.info", {"file": file_id})
        return {"file": _file_summary(data.get("file"))}

    # --- misc tools --------------------------------------------------

    def _tool_get_permalink(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        message_ts = _ts_arg(args, "message_ts", required=True)
        data = self._call(
            "chat.getPermalink",
            {"channel": channel, "message_ts": message_ts},
        )
        return {
            "channel": data.get("channel") or channel,
            "permalink": data.get("permalink"),
        }

    def _tool_set_channel_topic(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        topic = _req_str(args, "topic", max_len=250)
        data = self._call("conversations.setTopic", {"channel": channel, "topic": topic})
        return {
            "ok": True,
            "channel": _channel_summary(data.get("channel")),
            "topic": _dig(data, "channel", "topic", "value") or topic,
        }

    def _tool_invite_user(self, args: dict[str, Any]) -> dict[str, Any]:
        channel = _channel_arg(args)
        user = _user_arg(args)
        # `conversations.invite` takes a comma-separated `users` list.
        payload: dict[str, Any] = {"channel": channel, "users": user}
        if args.get("force") is not None:
            payload["force"] = _bool_arg(args, "force", False)
        data = self._call("conversations.invite", payload)
        return {
            "ok": True,
            "channel": _channel_summary(data.get("channel")),
            "user": user,
        }

    def _tool_list_usergroups(self, args: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for key in ("include_users", "include_disabled", "include_count"):
            if args.get(key) is not None:
                payload[key] = _bool_arg(args, key, False)
        data = self._call("usergroups.list", payload)
        raw = data.get("usergroups")
        groups: list[dict[str, Any]] = []
        if isinstance(raw, list):
            for group in raw:
                if not isinstance(group, dict):
                    continue
                groups.append(
                    {
                        "id": group.get("id"),
                        "team_id": group.get("team_id"),
                        "name": group.get("name"),
                        "handle": group.get("handle"),
                        "description": group.get("description"),
                        "is_external": group.get("is_external"),
                        "date_create": _ts_str(group.get("date_create")),
                        "date_update": _ts_str(group.get("date_update")),
                        "user_count": group.get("user_count"),
                    }
                )
        return {"count": len(groups), "usergroups": groups}
