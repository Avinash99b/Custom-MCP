"""ClickUp connector plugin (personal API token via the ``api_key`` mode).

The host loads this module as the isolated package ``mcp_plugin_clickup`` and
resolves ``ClickUpPlugin`` from the manifest entry ``plugin:ClickUpPlugin``. It
advertises only ``api_key`` auth: the owner supplies a ClickUp **personal API
token**, the core stores it at ``core.api_key`` and this plugin sends it as:

    Authorization: <token>

(no ``Bearer`` prefix, as required by the ClickUp API v2).

All requests target the ClickUp API v2, ``https://api.clickup.com/api/v2`` by
default, overridable with ``CUSTOM_MCP_CLICKUP_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout (20 s for API calls, 5 s for the connect/ping
  probe).
* ClickUp ids (numeric or alphanumeric such as ``86a...``) are validated
  against ``^[A-Za-z0-9_-]{1,64}$`` and always quoted with
  ``urllib.parse.quote(value, safe="")`` before being placed in a URL path.
* Arguments are validated defensively before any network call; invalid input
  never reaches ClickUp.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool`
  turns them into ``ToolResult.failure``. No credential is ever put in a
  result, a log line, a description, a schema or a storage value.
* The plugin keeps no state on ``self`` or in module globals; every call reads
  the active account's credential from ``ctx.secrets``.
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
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
    Status,
    Tool,
    ToolResult,
)

#: Reserved scoped secret key the core writes before ``on_api_key_set``.
CORE_API_KEY = "core.api_key"

#: Environment override for the API base URL (read at call time).
BASE_URL_ENV = "CUSTOM_MCP_CLICKUP_BASE_URL"
DEFAULT_BASE_URL = "https://api.clickup.com/api/v2"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

DEFAULT_PAGE = 0
MAX_PAGE = 100
MAX_LIST_ITEMS = 50
MAX_OUTPUT_CHARS = 150_000
MAX_NAME_CHARS = 255
MAX_DESCRIPTION_CHARS = 20_000
MAX_COMMENT_CHARS = 10_000
MAX_STATUS_CHARS = 200
MAX_TAG_CHARS = 255
MAX_DUE_DATE_MS = 10**16

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"

_ORDER_BY_VALUES = ("id", "created", "updated", "due_date")

_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DIGITS_RE = re.compile(r"[0-9]{1,20}")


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


def _body_is_empty(response: Any) -> bool:
    """Return whether an HTTP response has a truly empty body."""
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)) and len(content) == 0:
        return True
    text = getattr(response, "text", None)
    return isinstance(text, str) and text == ""


def _raise_for_status(code: int) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "ClickUp rejected the API token, or it cannot access this resource. "
            "Check the token and its permissions.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested ClickUp resource was not found.")
    if code == 409:
        raise _Fail(_CONFLICT, "ClickUp reported a conflict for this request.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The ClickUp API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The ClickUp API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"ClickUp returned status {code}.")


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _bool_param(value: bool) -> str:
    return "true" if value else "false"


def _req_str(
    args: dict[str, Any],
    key: str,
    *,
    max_len: int,
    single_line: bool = False,
) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    if "\x00" in value or (single_line and ("\r" in value or "\n" in value)):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _opt_str(
    args: dict[str, Any],
    key: str,
    *,
    max_len: int,
    allow_empty: bool = False,
    single_line: bool = False,
) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if not allow_empty and not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    if "\x00" in value or (single_line and ("\r" in value or "\n" in value)):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _id_arg(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or _ID_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a ClickUp id (1-64 letters, digits, '_' or '-').",
        )
    return value


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _opt_bool_arg(args: dict[str, Any], key: str) -> bool | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _page_arg(args: dict[str, Any]) -> int:
    value = args.get("page", DEFAULT_PAGE)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'page' must be an integer.")
    if value < 0:
        raise _Fail(_INVALID_ARGUMENTS, "'page' must be at least 0.")
    return min(value, MAX_PAGE)


def _priority_arg(args: dict[str, Any]) -> int | None:
    value = args.get("priority")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'priority' must be an integer from 1 to 4.")
    if not 1 <= value <= 4:
        raise _Fail(_INVALID_ARGUMENTS, "'priority' must be between 1 and 4.")
    return value


def _due_date_arg(args: dict[str, Any]) -> int | None:
    value = args.get("due_date")
    if value is None:
        return None
    if isinstance(value, bool):
        raise _Fail(
            _INVALID_ARGUMENTS,
            "'due_date' must be an epoch-milliseconds integer or numeric string.",
        )
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and _DIGITS_RE.fullmatch(value) is not None:
        number = int(value)
    else:
        raise _Fail(
            _INVALID_ARGUMENTS,
            "'due_date' must be an epoch-milliseconds integer or numeric string.",
        )
    if not 0 <= number <= MAX_DUE_DATE_MS:
        raise _Fail(_INVALID_ARGUMENTS, "'due_date' is out of range.")
    return number


def _str_list_arg(
    args: dict[str, Any], key: str, *, max_len: int
) -> list[str] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_LIST_ITEMS:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a list of 1-{MAX_LIST_ITEMS} strings.",
        )
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"Each item in '{key}' must be a non-empty string.",
            )
        if len(item) > max_len:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"Each item in '{key}' must be at most {max_len} characters.",
            )
        if "\r" in item or "\n" in item or "\x00" in item:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"Each item in '{key}' contains unsupported characters.",
            )
        items.append(item)
    return items


def _assignees_arg(args: dict[str, Any], key: str) -> list[int] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_LIST_ITEMS:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a list of 1-{MAX_LIST_ITEMS} user ids.",
        )
    ids: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"Each item in '{key}' must be a positive integer user id.",
            )
        ids.append(item)
    return ids


def _order_by_arg(args: dict[str, Any]) -> str | None:
    value = args.get("order_by")
    if value is None:
        return None
    if not isinstance(value, str) or value not in _ORDER_BY_VALUES:
        raise _Fail(
            _INVALID_ARGUMENTS,
            "'order_by' must be one of: id, created, updated, due_date.",
        )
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
        "hint": "Result was too large. Narrow the request or paginate with 'page'.",
    }


# --------------------------------------------------------------------------
# JSON-Schema fragments (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _b(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _e(desc: str, values: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc}


def _id_prop(desc: str) -> dict[str, Any]:
    return _s(
        desc,
        minLength=1,
        maxLength=64,
        pattern="^[A-Za-z0-9_-]{1,64}$",
    )


def _page_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 0,
        "maximum": MAX_PAGE,
        "default": DEFAULT_PAGE,
        "description": f"Zero-based page number (0-{MAX_PAGE}, default {DEFAULT_PAGE}).",
    }


def _priority_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": 4,
        "description": "Priority: 1=urgent, 2=high, 3=normal, 4=low.",
    }


def _due_date_prop() -> dict[str, Any]:
    return {
        "description": "Due date as epoch milliseconds (integer or numeric string).",
        "oneOf": [
            {"type": "integer", "minimum": 0, "maximum": MAX_DUE_DATE_MS},
            {"type": "string", "pattern": "^[0-9]{1,20}$"},
        ],
    }


def _name_prop() -> dict[str, Any]:
    return _s(
        "Task name (1-255 characters).",
        minLength=1,
        maxLength=MAX_NAME_CHARS,
    )


def _description_prop() -> dict[str, Any]:
    return _s(
        "Task description (up to 20000 characters).",
        maxLength=MAX_DESCRIPTION_CHARS,
    )


def _status_prop() -> dict[str, Any]:
    return _s(
        "Status name (1-200 characters).",
        minLength=1,
        maxLength=MAX_STATUS_CHARS,
    )


def _assignees_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "integer", "minimum": 1},
        "minItems": 1,
        "maxItems": MAX_LIST_ITEMS,
        "description": "Optional user ids (1-50 positive integers).",
    }


def _tags_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "items": _s("Tag name.", minLength=1, maxLength=MAX_TAG_CHARS),
        "minItems": 1,
        "maxItems": MAX_LIST_ITEMS,
        "description": "Optional tag names (1-50).",
    }


def _statuses_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "items": _s("Status name.", minLength=1, maxLength=MAX_STATUS_CHARS),
        "minItems": 1,
        "maxItems": MAX_LIST_ITEMS,
        "description": "Optional status filter (1-50 status names).",
    }


def _order_by_prop() -> dict[str, Any]:
    return _e(
        "Optional task sort order.",
        _ORDER_BY_VALUES,
    )


def _list_lists_extra() -> dict[str, Any]:
    return {
        "oneOf": [
            {"required": ["folder_id"], "not": {"required": ["space_id"]}},
            {"required": ["space_id"], "not": {"required": ["folder_id"]}},
        ]
    }


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()
    extra: Callable[[], dict[str, Any]] = dict


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Fetch the authenticated ClickUp user from GET /user and return only safe "
        "profile fields (id, username, email, color, profilePicture, timezone). "
        "Never returns the API token.",
        dict,
    ),
    _Tool(
        "list_workspaces",
        "List the ClickUp workspaces (teams) the token can access, with id, name, "
        "color, avatar and member count.",
        dict,
    ),
    _Tool(
        "list_spaces",
        "List the spaces in a ClickUp workspace (team). Side-effect free. "
        "'archived' defaults to false.",
        lambda: {
            "team_id": _id_prop("Workspace (team) id."),
            "archived": _b("Include archived spaces (default false)."),
        },
        ("team_id",),
    ),
    _Tool(
        "get_space",
        "Get one ClickUp space by id.",
        lambda: {"space_id": _id_prop("Space id.")},
        ("space_id",),
    ),
    _Tool(
        "list_folders",
        "List the folders in a ClickUp space. Side-effect free. "
        "'archived' defaults to false.",
        lambda: {
            "space_id": _id_prop("Space id."),
            "archived": _b("Include archived folders (default false)."),
        },
        ("space_id",),
    ),
    _Tool(
        "list_lists",
        "List the lists in a ClickUp folder (folder_id) or directly in a space "
        "(space_id). Provide exactly one of folder_id or space_id; they are "
        "mutually exclusive. Side-effect free. 'archived' defaults to false.",
        lambda: {
            "folder_id": _id_prop("Folder id (mutually exclusive with space_id)."),
            "space_id": _id_prop(
                "Space id for folderless lists (mutually exclusive with folder_id)."
            ),
            "archived": _b("Include archived lists (default false)."),
        },
        extra=_list_lists_extra,
    ),
    _Tool(
        "get_list",
        "Get one ClickUp list by id.",
        lambda: {"list_id": _id_prop("List id.")},
        ("list_id",),
    ),
    _Tool(
        "list_tasks",
        "List tasks in a ClickUp list. Side-effect free. Page is 0-100 (default 0); "
        "filters: archived, include_closed, subtasks, statuses (up to 50), "
        "assignees (up to 50 user ids), order_by (id, created, updated, due_date). "
        "Returns curated tasks plus last_page and next_page.",
        lambda: {
            "list_id": _id_prop("List id."),
            "page": _page_prop(),
            "archived": _b("Include archived tasks (default false)."),
            "include_closed": _b("Include closed tasks (default false)."),
            "subtasks": _b("Include subtasks (default false)."),
            "statuses": _statuses_prop(),
            "assignees": _assignees_prop(),
            "order_by": _order_by_prop(),
        },
        ("list_id",),
    ),
    _Tool(
        "get_task",
        "Get one ClickUp task by id.",
        lambda: {"task_id": _id_prop("Task id.")},
        ("task_id",),
    ),
    _Tool(
        "create_task",
        "Side effect: create a task in a ClickUp list. 'name' is required (1-255 "
        "chars); description <=20000 chars; priority 1-4; assignees up to 50 user "
        "ids; due_date epoch milliseconds; tags up to 50; parent task id optional.",
        lambda: {
            "list_id": _id_prop("List id."),
            "name": _name_prop(),
            "description": _description_prop(),
            "status": _status_prop(),
            "priority": _priority_prop(),
            "assignees": _assignees_prop(),
            "due_date": _due_date_prop(),
            "tags": _tags_prop(),
            "parent": _id_prop("Optional parent task id."),
        },
        ("list_id", "name"),
    ),
    _Tool(
        "update_task",
        "Side effect: update fields of a ClickUp task by id. Provide at least one "
        "of name, description, status, priority, assignees, due_date or archived.",
        lambda: {
            "task_id": _id_prop("Task id."),
            "name": _name_prop(),
            "description": _description_prop(),
            "status": _status_prop(),
            "priority": _priority_prop(),
            "assignees": _assignees_prop(),
            "due_date": _due_date_prop(),
            "archived": _b("Archive or unarchive the task."),
        },
        ("task_id",),
    ),
    _Tool(
        "delete_task",
        "DESTRUCTIVE: permanently delete a ClickUp task by id. Cannot be undone.",
        lambda: {"task_id": _id_prop("Task id.")},
        ("task_id",),
    ),
    _Tool(
        "add_comment",
        "Side effect: add a comment to a ClickUp task. comment_text is required "
        "(1-10000 chars); notify_all is optional.",
        lambda: {
            "task_id": _id_prop("Task id."),
            "comment_text": _s(
                "Comment text (1-10000 characters).",
                minLength=1,
                maxLength=MAX_COMMENT_CHARS,
            ),
            "notify_all": _b("Notify all task assignees (optional)."),
        },
        ("task_id", "comment_text"),
    ),
    _Tool(
        "list_comments",
        "List comments on a ClickUp task. Side-effect free.",
        lambda: {"task_id": _id_prop("Task id.")},
        ("task_id",),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# Curators (select safe, bounded fields from upstream payloads)
# --------------------------------------------------------------------------


def _curate_ref(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {"id": value.get("id"), "name": value.get("name")}


def _curate_user(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "id": value.get("id"),
        "username": value.get("username"),
        "email": value.get("email"),
        "color": value.get("color"),
        "profilePicture": value.get("profilePicture"),
        "timezone": value.get("timezone"),
    }


def _curate_status(value: Any) -> Any:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return None
    return {
        "status": value.get("status"),
        "type": value.get("type"),
        "color": value.get("color"),
    }


def _curate_priority(value: Any) -> Any:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, dict):
        return None
    return {
        "id": value.get("id"),
        "priority": value.get("priority"),
        "color": value.get("color"),
    }


def _curate_workspace(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    members = value.get("members")
    return {
        "id": value.get("id"),
        "name": value.get("name"),
        "color": value.get("color"),
        "avatar": value.get("avatar"),
        "member_count": len(members) if isinstance(members, list) else 0,
    }


def _curate_space(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "id": value.get("id"),
        "name": value.get("name"),
        "private": value.get("private"),
        "status": value.get("status"),
        "archived": value.get("archived"),
        "multiple_assignees": value.get("multiple_assignees"),
    }


def _curate_folder(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "id": value.get("id"),
        "name": value.get("name"),
        "hidden": value.get("hidden"),
        "archived": value.get("archived"),
        "task_count": value.get("task_count"),
        "space": _curate_ref(value.get("space")),
    }


def _curate_list(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "id": value.get("id"),
        "name": value.get("name"),
        "content": value.get("content"),
        "status": _curate_status(value.get("status")),
        "priority": _curate_priority(value.get("priority")),
        "task_count": value.get("task_count"),
        "due_date": value.get("due_date"),
        "start_date": value.get("start_date"),
        "archived": value.get("archived"),
        "folder": _curate_ref(value.get("folder")),
        "space": _curate_ref(value.get("space")),
    }


def _tag_names(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    names: list[str] = []
    for item in value:
        if isinstance(item, dict):
            name = item.get("name")
            if isinstance(name, str):
                names.append(name)
        elif isinstance(item, str):
            names.append(item)
    return names


def _curate_users(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    users: list[dict[str, Any]] = []
    for item in value:
        curated = _curate_user(item)
        if curated is not None:
            users.append(curated)
    return users


def _curate_task(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "id": value.get("id"),
        "custom_id": value.get("custom_id"),
        "name": value.get("name"),
        "description": value.get("description"),
        "text_content": value.get("text_content"),
        "status": _curate_status(value.get("status")),
        "priority": _curate_priority(value.get("priority")),
        "assignees": _curate_users(value.get("assignees")),
        "creator": _curate_user(value.get("creator")),
        "tags": _tag_names(value.get("tags")),
        "due_date": value.get("due_date"),
        "start_date": value.get("start_date"),
        "date_created": value.get("date_created"),
        "date_updated": value.get("date_updated"),
        "date_closed": value.get("date_closed"),
        "archived": value.get("archived"),
        "parent": value.get("parent"),
        "url": value.get("url"),
        "list": _curate_ref(value.get("list")),
        "folder": _curate_ref(value.get("folder")),
        "space": _curate_ref(value.get("space")),
    }


def _comment_text(value: dict[str, Any]) -> str | None:
    text = value.get("comment_text")
    if isinstance(text, str):
        return text
    blocks = value.get("comment")
    if not isinstance(blocks, list):
        return None
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, dict):
            part = block.get("text")
            if isinstance(part, str):
                parts.append(part)
    return "".join(parts) if parts else None


def _curate_comment(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "id": value.get("id"),
        "comment_text": _comment_text(value),
        "date": value.get("date"),
        "user": _curate_user(value.get("user")),
        "resolved": value.get("resolved"),
        "reply_count": value.get("reply_count"),
    }


def _curate_many(
    items: list[Any], curator: Callable[[Any], dict[str, Any] | None]
) -> list[dict[str, Any]]:
    curated: list[dict[str, Any]] = []
    for item in items:
        entry = curator(item)
        if entry is not None:
            curated.append(entry)
    return curated


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class ClickUpPlugin(MCPPlugin):
    """ClickUp connector backed by one stored personal API token."""

    # --- required methods --------------------------------------------

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.API_KEY]

    def list_tools(self) -> list[Tool]:
        tools: list[Tool] = []
        for spec in _TOOLS:
            schema: dict[str, Any] = {
                "type": "object",
                "properties": spec.props(),
                "required": list(spec.required),
                "additionalProperties": False,
            }
            schema.update(spec.extra())
            tools.append(
                Tool(
                    name=spec.name,
                    description=spec.description,
                    input_schema=schema,
                )
            )
        return tools

    def connect(self) -> ConnectResult:
        if self._token() is None:
            return ConnectResult(status=Status.NOT_CONNECTED, message="No ClickUp API token.")
        status = self._probe()
        messages = {
            Status.CONNECTED: "Connected with the stored ClickUp API token.",
            Status.AUTH_EXPIRED: "ClickUp rejected the API token.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "ClickUp is unavailable.")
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

    # --- credential helpers ------------------------------------------

    def _token(self) -> str | None:
        token = self.ctx.secrets.get(CORE_API_KEY)
        if not isinstance(token, str) or not token.strip():
            return None
        if any(char in token for char in ("\r", "\n", "\x00")):
            return None
        return token

    def _require_token(self) -> str:
        token = self._token()
        if token is None:
            raise _Fail(
                _AUTH_EXPIRED,
                "No valid ClickUp API token is stored. Connect the plugin.",
            )
        return token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": self._require_token(),
            "Accept": "application/json",
        }

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        try:
            response = _request(
                "GET",
                _url("/user"),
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
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(code)
        return response

    def _read(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        return body

    def _read_list(
        self, path: str, key: str, params: dict[str, Any] | None = None
    ) -> list[Any]:
        body = self._read(path, params=params)
        items = body.get(key)
        if not isinstance(items, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        return items

    def _write(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        response = self._send(method, path, json_body=json_body)
        if allow_empty and int(response.status_code) == 204:
            return {}
        body = _decode_json(response)
        if body is None:
            if allow_empty and _body_is_empty(response):
                return {}
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        if isinstance(body, dict):
            return body
        if allow_empty:
            return {}
        raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)

    # --- handlers: account / hierarchy -------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        body = self._read("/user")
        user = _curate_user(body.get("user"))
        if user is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        return {
            "mode": AuthMode.API_KEY.value,
            "credential_present": True,
            "base_url": _base_url(),
            "user": user,
        }

    def _tool_list_workspaces(self, args: dict[str, Any]) -> dict[str, Any]:
        items = self._read_list("/team", "teams")
        workspaces = _curate_many(items, _curate_workspace)
        return {"workspaces": workspaces, "count": len(workspaces)}

    def _tool_list_spaces(self, args: dict[str, Any]) -> dict[str, Any]:
        team_id = _id_arg(args, "team_id")
        archived = _bool_arg(args, "archived", False)
        path = f"/team/{_seg(team_id)}/space"
        items = self._read_list(path, "spaces", params={"archived": _bool_param(archived)})
        spaces = _curate_many(items, _curate_space)
        return {"spaces": spaces, "count": len(spaces)}

    def _tool_get_space(self, args: dict[str, Any]) -> dict[str, Any]:
        space_id = _id_arg(args, "space_id")
        body = self._read(f"/space/{_seg(space_id)}")
        space = _curate_space(body)
        if space is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        return {"space": space}

    def _tool_list_folders(self, args: dict[str, Any]) -> dict[str, Any]:
        space_id = _id_arg(args, "space_id")
        archived = _bool_arg(args, "archived", False)
        path = f"/space/{_seg(space_id)}/folder"
        items = self._read_list(path, "folders", params={"archived": _bool_param(archived)})
        folders = _curate_many(items, _curate_folder)
        return {"folders": folders, "count": len(folders)}

    def _tool_list_lists(self, args: dict[str, Any]) -> dict[str, Any]:
        has_folder = args.get("folder_id") is not None
        has_space = args.get("space_id") is not None
        if has_folder == has_space:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide exactly one of 'folder_id' or 'space_id'.",
            )
        archived = _bool_arg(args, "archived", False)
        params = {"archived": _bool_param(archived)}
        if has_folder:
            folder_id = _id_arg(args, "folder_id")
            path = f"/folder/{_seg(folder_id)}/list"
        else:
            space_id = _id_arg(args, "space_id")
            path = f"/space/{_seg(space_id)}/list"
        items = self._read_list(path, "lists", params=params)
        lists = _curate_many(items, _curate_list)
        return {"lists": lists, "count": len(lists)}

    def _tool_get_list(self, args: dict[str, Any]) -> dict[str, Any]:
        list_id = _id_arg(args, "list_id")
        body = self._read(f"/list/{_seg(list_id)}")
        curated = _curate_list(body)
        if curated is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        return {"list": curated}

    # --- handlers: tasks ---------------------------------------------

    def _tool_list_tasks(self, args: dict[str, Any]) -> dict[str, Any]:
        list_id = _id_arg(args, "list_id")
        page = _page_arg(args)
        archived = _bool_arg(args, "archived", False)
        include_closed = _bool_arg(args, "include_closed", False)
        subtasks = _bool_arg(args, "subtasks", False)
        statuses = _str_list_arg(args, "statuses", max_len=MAX_STATUS_CHARS)
        assignees = _assignees_arg(args, "assignees")
        order_by = _order_by_arg(args)
        params: dict[str, Any] = {
            "page": page,
            "archived": _bool_param(archived),
            "include_closed": _bool_param(include_closed),
            "subtasks": _bool_param(subtasks),
        }
        if statuses is not None:
            params["statuses[]"] = statuses
        if assignees is not None:
            params["assignees[]"] = assignees
        if order_by is not None:
            params["order_by"] = order_by
        body = self._read(f"/list/{_seg(list_id)}/task", params=params)
        tasks_raw = body.get("tasks")
        if not isinstance(tasks_raw, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        last_raw = body.get("last_page")
        last_page = last_raw if isinstance(last_raw, bool) else False
        tasks = _curate_many(tasks_raw, _curate_task)
        next_page = page + 1 if not last_page and page < MAX_PAGE else None
        return {
            "tasks": tasks,
            "count": len(tasks),
            "page": page,
            "last_page": last_page,
            "next_page": next_page,
        }

    def _tool_get_task(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = _id_arg(args, "task_id")
        body = self._read(f"/task/{_seg(task_id)}")
        task = _curate_task(body)
        if task is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        return {"task": task}

    def _tool_create_task(self, args: dict[str, Any]) -> dict[str, Any]:
        list_id = _id_arg(args, "list_id")
        name = _req_str(args, "name", max_len=MAX_NAME_CHARS, single_line=True)
        body: dict[str, Any] = {"name": name}
        description = _opt_str(
            args, "description", max_len=MAX_DESCRIPTION_CHARS, allow_empty=True
        )
        if description is not None:
            body["description"] = description
        status = _opt_str(
            args, "status", max_len=MAX_STATUS_CHARS, single_line=True
        )
        if status is not None:
            body["status"] = status
        priority = _priority_arg(args)
        if priority is not None:
            body["priority"] = priority
        assignees = _assignees_arg(args, "assignees")
        if assignees is not None:
            body["assignees"] = assignees
        due_date = _due_date_arg(args)
        if due_date is not None:
            body["due_date"] = due_date
        tags = _str_list_arg(args, "tags", max_len=MAX_TAG_CHARS)
        if tags is not None:
            body["tags"] = tags
        if args.get("parent") is not None:
            body["parent"] = _id_arg(args, "parent")
        response = self._write("POST", f"/list/{_seg(list_id)}/task", json_body=body)
        task = _curate_task(response)
        if task is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        return {"task": task}

    def _tool_update_task(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = _id_arg(args, "task_id")
        body: dict[str, Any] = {}
        if args.get("name") is not None:
            body["name"] = _req_str(
                args, "name", max_len=MAX_NAME_CHARS, single_line=True
            )
        if args.get("description") is not None:
            body["description"] = _opt_str(
                args, "description", max_len=MAX_DESCRIPTION_CHARS, allow_empty=True
            )
        if args.get("status") is not None:
            body["status"] = _req_str(
                args, "status", max_len=MAX_STATUS_CHARS, single_line=True
            )
        priority = _priority_arg(args)
        if priority is not None:
            body["priority"] = priority
        assignees = _assignees_arg(args, "assignees")
        if assignees is not None:
            body["assignees"] = assignees
        due_date = _due_date_arg(args)
        if due_date is not None:
            body["due_date"] = due_date
        archived = _opt_bool_arg(args, "archived")
        if archived is not None:
            body["archived"] = archived
        if not body:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide at least one of: name, description, status, priority, "
                "assignees, due_date, archived.",
            )
        response = self._write("PUT", f"/task/{_seg(task_id)}", json_body=body)
        task = _curate_task(response)
        if task is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        return {"task": task}

    def _tool_delete_task(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = _id_arg(args, "task_id")
        self._write("DELETE", f"/task/{_seg(task_id)}", allow_empty=True)
        return {"deleted": True, "task_id": task_id}

    # --- handlers: comments ------------------------------------------

    def _tool_add_comment(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = _id_arg(args, "task_id")
        text = _req_str(args, "comment_text", max_len=MAX_COMMENT_CHARS)
        notify_all = _opt_bool_arg(args, "notify_all")
        body: dict[str, Any] = {"comment_text": text}
        if notify_all is not None:
            body["notify_all"] = notify_all
        response = self._write("POST", f"/task/{_seg(task_id)}/comment", json_body=body)
        comment = _curate_comment(response)
        if comment is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        return {"comment": comment}

    def _tool_list_comments(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = _id_arg(args, "task_id")
        body = self._read(f"/task/{_seg(task_id)}/comment")
        comments_raw = body.get("comments")
        if not isinstance(comments_raw, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "ClickUp returned an invalid response.", True)
        last_raw = body.get("last_page")
        last_page = last_raw if isinstance(last_raw, bool) else False
        comments = _curate_many(comments_raw, _curate_comment)
        return {
            "comments": comments,
            "count": len(comments),
            "last_page": last_page,
        }


