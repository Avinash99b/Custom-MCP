"""Notion connector plugin (internal integration token / ``api_key`` auth).

The host loads this module as the isolated package ``mcp_plugin_notion`` and
resolves ``NotionPlugin`` from the manifest entry ``plugin:NotionPlugin``. It
advertises only ``api_key`` auth: the owner supplies a Notion **internal
integration token** (``ntn_...`` or ``secret_...``), the core stores it at
``core.api_key`` and this plugin sends it as an ``Authorization: Bearer`` header
to the Notion API (``https://api.notion.com/v1``).

Design notes
------------
* Every upstream HTTP call funnels through :func:`_request` so tests can
  monkeypatch exactly one symbol, and every call has a finite timeout.
* Tool identifiers are validated and URL-quoted before they enter a path.
* Expected failures raise :class:`_Fail`; :meth:`invoke_tool` converts them to
  ``ToolResult.failure``. The token is never put into a result, a log line, or
  storage.
* Pagination is bounded to :data:`MAX_PAGE_SIZE` (100) results per call.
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
BASE_URL_ENV = "CUSTOM_MCP_NOTION_BASE_URL"

#: Default Notion API base URL.
DEFAULT_BASE_URL = "https://api.notion.com/v1"

#: Pinned Notion API version sent on every request.
NOTION_VERSION = "2022-06-28"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: Pagination bounds.
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 100

#: Result/output caps.
MAX_ERROR_CHARS = 300

#: Stable failure codes.
_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

#: Notion object ids are UUID-shaped (hex + dashes); keep the path segment safe.
_ID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")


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
    """Return the Notion API base URL (environment overridable, no trailing slash)."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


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


def _upstream_message(payload: dict[str, Any] | None) -> str:
    """Pull a short human message out of a Notion error body."""
    if not isinstance(payload, dict):
        return ""
    message = payload.get("message")
    if isinstance(message, str) and message:
        return _clip(message)
    return ""


def _raise_for_status(code: int, payload: dict[str, Any] | None) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Notion rejected the token. Reconnect with a valid internal integration token.",
        )
    if code == 404:
        raise _Fail(
            _NOT_FOUND,
            "The requested Notion resource was not found or is not shared with the integration.",
        )
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Notion API rate limit was hit. Retry later.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Notion API is unavailable.", True)
    detail = _upstream_message(payload)
    suffix = f": {detail}" if detail else ""
    raise _Fail(_UPSTREAM_ERROR, f"Notion returned status {code}{suffix}")


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _q(value: str) -> str:
    """Quote one path segment so it cannot reshape the URL."""
    return quote(value, safe="")


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 2000) -> str:
    value = _opt_str(args, key, max_len=max_len)
    if value is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' is required.")
    return value


def _opt_str(args: dict[str, Any], key: str, *, max_len: int = 2000) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    text = value.strip()
    if not text:
        return None
    if len(text) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return text


def _page_size_arg(args: dict[str, Any], default: int = DEFAULT_PAGE_SIZE) -> int:
    """Return a page size clamped to ``1..MAX_PAGE_SIZE``."""
    value = args.get("page_size", default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'page_size' must be an integer.")
    return max(1, min(value, MAX_PAGE_SIZE))


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _obj_arg(
    args: dict[str, Any], key: str, *, required: bool = True
) -> dict[str, Any] | None:
    value = args.get(key)
    if value is None:
        if required:
            raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a JSON object.")
        return None
    if not isinstance(value, dict) or (required and not value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty JSON object.")
    return value


def _obj_list_arg(
    args: dict[str, Any],
    key: str,
    *,
    required: bool = True,
    max_items: int = 100,
) -> list[dict[str, Any]] | None:
    value = args.get(key)
    if value is None:
        if required:
            raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty list of objects.")
        return None
    if not isinstance(value, list) or not value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty list of objects.")
    if len(value) > max_items:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must hold at most {max_items} items.")
    if not all(isinstance(item, dict) for item in value):
        raise _Fail(_INVALID_ARGUMENTS, f"Every item of '{key}' must be an object.")
    return list(value)


def _enum_arg(
    args: dict[str, Any], key: str, allowed: tuple[str, ...], default: str | None = None
) -> str:
    value = args.get(key, default)
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _opt_enum(args: dict[str, Any], key: str, allowed: tuple[str, ...]) -> str | None:
    if args.get(key) is None:
        return None
    return _enum_arg(args, key, allowed)


def _id_arg(args: dict[str, Any], key: str) -> str:
    """Return a validated Notion object id (raw; caller URL-quotes it)."""
    value = args.get(key)
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a Notion id string.")
    text = value.strip()
    if not text:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty Notion id.")
    if _ID_RE.fullmatch(text) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a Notion id (letters, digits, '-').")
    return text


def _opt_id_arg(args: dict[str, Any], key: str) -> str | None:
    if args.get(key) is None:
        return None
    return _id_arg(args, key)


def _property_arg(args: dict[str, Any], key: str) -> str:
    """Return a validated page-property id/name (raw; caller URL-quotes it)."""
    value = args.get(key)
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a property id or name string.")
    text = value.strip()
    if not text:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be non-empty.")
    if len(text) > 200 or any(char in text for char in "/\\?#") or any(
        ord(char) < 0x20 for char in text
    ):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return text


# --------------------------------------------------------------------------
# Result shaping
# --------------------------------------------------------------------------


def _page_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a bounded ``list`` response with its pagination fields."""
    results = payload.get("results")
    return {
        "results": results if isinstance(results, list) else [],
        "has_more": bool(payload.get("has_more", False)),
        "next_cursor": payload.get("next_cursor"),
    }


def _user_summary(payload: Any) -> dict[str, Any] | None:
    """Return a compact user object without any credential material."""
    if not isinstance(payload, dict):
        return None
    person = payload.get("person")
    email = person.get("email") if isinstance(person, dict) else None
    return {
        "id": payload.get("id"),
        "name": payload.get("name"),
        "type": payload.get("type"),
        "email": email,
        "avatar_url": payload.get("avatar_url"),
        "bot": payload.get("bot"),
    }


# --------------------------------------------------------------------------
# JSON-Schema helpers (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _i(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": desc, **extra}


def _b(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "boolean", "description": desc, **extra}


def _o(desc: str) -> dict[str, Any]:
    return {"type": "object", "description": desc}


def _e(desc: str, values: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc}


def _arr(desc: str, items: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"type": "array", "description": desc, "items": items, **extra}


def _page_size_prop() -> dict[str, Any]:
    return _i(
        f"Maximum items per page (1-{MAX_PAGE_SIZE}, default {DEFAULT_PAGE_SIZE}).",
        minimum=1,
        maximum=MAX_PAGE_SIZE,
        default=DEFAULT_PAGE_SIZE,
    )


def _cursor_prop() -> dict[str, Any]:
    return _s("Pagination cursor from a previous response (next_cursor).")


def _id_prop(desc: str) -> dict[str, Any]:
    return _s(desc, minLength=1, maxLength=64)


def _children_prop() -> dict[str, Any]:
    return _arr(
        "Notion block objects to create.",
        _o("A Notion block object."),
        minItems=1,
        maxItems=100,
    )


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Return the integration's own Notion user (id, name, email) and confirm the stored "
        "token is usable. Never returns any part of the token.",
        lambda: {},
    ),
    _Tool(
        "search",
        "Search pages or databases shared with the integration by title. "
        "Returns at most page_size (<=100) results plus has_more/next_cursor.",
        lambda: {
            "query": _s("Text matched against page/database titles (optional)."),
            "object_type": _e(
                "Restrict results to an object type (optional).",
                ("page", "database"),
            ),
            "page_size": _page_size_prop(),
            "start_cursor": _cursor_prop(),
        },
    ),
    _Tool(
        "get_page",
        "Retrieve one page's properties, parent, timestamps and URL. The page must be shared "
        "with the integration.",
        lambda: {"page_id": _id_prop("Notion page id (UUID with or without dashes).")},
        ("page_id",),
    ),
    _Tool(
        "create_page",
        "Create a page under a parent page or database. 'properties' holds the Notion property "
        "values keyed by name/id; optional 'children' adds content blocks.",
        lambda: {
            "parent_id": _id_prop("Id of the parent page or database."),
            "parent_type": _e(
                "Whether parent_id is a page or a database (default page).",
                ("page", "database"),
            ),
            "properties": _o("Notion property values keyed by property name or id."),
            "children": _children_prop(),
            "icon": _o("Optional page icon object."),
            "cover": _o("Optional page cover object."),
        },
        ("parent_id", "properties"),
    ),
    _Tool(
        "update_page",
        "Update a page's properties, icon or cover. Set archived=true to archive (reversible) "
        "or in_trash=true to move it to the trash.",
        lambda: {
            "page_id": _id_prop("Notion page id."),
            "properties": _o("Property values to update."),
            "archived": _b("Set true to archive the page (reversible)."),
            "in_trash": _b("Set true to move the page to the trash."),
            "icon": _o("Optional page icon object."),
            "cover": _o("Optional page cover object."),
        },
        ("page_id",),
    ),
    _Tool(
        "get_block",
        "Retrieve one block (paragraph, heading, list, code, ...) by id.",
        lambda: {"block_id": _id_prop("Notion block id.")},
        ("block_id",),
    ),
    _Tool(
        "get_block_children",
        "List the direct children of a block or page. Returns at most page_size (<=100) "
        "results plus has_more/next_cursor.",
        lambda: {
            "block_id": _id_prop("Notion block id (use the page id to read page content)."),
            "page_size": _page_size_prop(),
            "start_cursor": _cursor_prop(),
        },
        ("block_id",),
    ),
    _Tool(
        "append_block_children",
        "Append up to 100 content blocks to a block or page.",
        lambda: {
            "block_id": _id_prop("Parent block id (or page id) to append to."),
            "children": _children_prop(),
        },
        ("block_id", "children"),
    ),
    _Tool(
        "update_block",
        "Update an existing block. 'block' holds the Notion block fields to change, e.g. "
        "{'archived': true} or {'paragraph': {'rich_text': [...]}}.",
        lambda: {
            "block_id": _id_prop("Notion block id."),
            "block": _o("Block object containing the fields to update."),
        },
        ("block_id", "block"),
    ),
    _Tool(
        "delete_block",
        "DESTRUCTIVE: delete (archive) a block and, for container blocks, its children. "
        "The block is moved to the trash and this cannot be undone from the API.",
        lambda: {"block_id": _id_prop("Id of the block to delete.")},
        ("block_id",),
    ),
    _Tool(
        "get_database",
        "Retrieve one database's title, property schema and parent.",
        lambda: {"database_id": _id_prop("Notion database id.")},
        ("database_id",),
    ),
    _Tool(
        "query_database",
        "Query a database's pages with an optional Notion filter and sorts. Returns at most "
        "page_size (<=100) results plus has_more/next_cursor.",
        lambda: {
            "database_id": _id_prop("Notion database id."),
            "filter": _o("Notion filter object (see the Notion filter reference)."),
            "sorts": _arr(
                "Sort objects, e.g. [{'property': 'Name', 'direction': 'ascending'}].",
                _o("A Notion sort object."),
                maxItems=10,
            ),
            "page_size": _page_size_prop(),
            "start_cursor": _cursor_prop(),
        },
        ("database_id",),
    ),
    _Tool(
        "create_database",
        "Create a database as a child of a page. 'title' is plain text; 'properties' is the "
        "database property schema keyed by property name.",
        lambda: {
            "parent_page_id": _id_prop("Id of the parent page."),
            "title": _s("Database title (plain text).", maxLength=2000),
            "properties": _o("Database property schema keyed by property name."),
            "is_inline": _b("Render the database inline in the parent page."),
            "icon": _o("Optional database icon object."),
            "cover": _o("Optional database cover object."),
        },
        ("parent_page_id", "title", "properties"),
    ),
    _Tool(
        "update_database",
        "Update a database's title, property schema, icon or cover. Set archived=true to "
        "archive the database (reversible).",
        lambda: {
            "database_id": _id_prop("Notion database id."),
            "title": _s("New database title (plain text).", maxLength=2000),
            "properties": _o("Property schema changes keyed by property name."),
            "archived": _b("Set true to archive the database (reversible)."),
            "is_inline": _b("Render the database inline in its parent page."),
            "icon": _o("Optional database icon object."),
            "cover": _o("Optional database cover object."),
        },
        ("database_id",),
    ),
    _Tool(
        "create_database_entry",
        "Create a new page (row) inside a database. 'properties' holds the row's property "
        "values keyed by property name/id.",
        lambda: {
            "database_id": _id_prop("Id of the database to add the entry to."),
            "properties": _o("Row property values keyed by property name or id."),
            "children": _children_prop(),
            "icon": _o("Optional page icon object."),
            "cover": _o("Optional page cover object."),
        },
        ("database_id", "properties"),
    ),
    _Tool(
        "update_database_entry",
        "Update a database row (page) property values. Set archived=true or in_trash=true to "
        "remove it from the database view.",
        lambda: {
            "page_id": _id_prop("Page id of the database entry."),
            "properties": _o("Property values to update."),
            "archived": _b("Set true to archive the entry (reversible)."),
            "in_trash": _b("Set true to move the entry to the trash."),
            "icon": _o("Optional page icon object."),
            "cover": _o("Optional page cover object."),
        },
        ("page_id",),
    ),
    _Tool(
        "retrieve_page_property",
        "Retrieve a single page property value by property id or name.",
        lambda: {
            "page_id": _id_prop("Notion page id."),
            "property_id": _s(
                "Property id or property name (URL-encoded automatically).",
                minLength=1,
                maxLength=200,
            ),
        },
        ("page_id", "property_id"),
    ),
    _Tool(
        "list_users",
        "List the users (people and bots) in the workspace. Returns at most page_size (<=100) "
        "results plus has_more/next_cursor.",
        lambda: {
            "page_size": _page_size_prop(),
            "start_cursor": _cursor_prop(),
        },
    ),
    _Tool(
        "get_user",
        "Retrieve one workspace user (id, name, email, avatar) by id.",
        lambda: {"user_id": _id_prop("Notion user id.")},
        ("user_id",),
    ),
    _Tool(
        "create_comment",
        "Create a comment on a page or in an existing discussion. Provide exactly one of "
        "page_id/discussion_id and exactly one of text/rich_text.",
        lambda: {
            "page_id": _id_prop("Page id to comment on."),
            "discussion_id": _id_prop("Existing discussion id to reply to."),
            "text": _s("Comment text (convenience; builds a rich_text array)."),
            "rich_text": _arr(
                "Notion rich text objects for the comment body.",
                _o("A Notion rich text object."),
                maxItems=100,
            ),
        },
    ),
    _Tool(
        "get_comments",
        "List comments for a block or page. Returns at most page_size (<=100) results plus "
        "has_more/next_cursor.",
        lambda: {
            "block_id": _id_prop("Block or page id to read comments for."),
            "page_size": _page_size_prop(),
            "start_cursor": _cursor_prop(),
        },
        ("block_id",),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class NotionPlugin(MCPPlugin):
    """A Notion connector backed by one stored internal integration token."""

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
        if self._api_key() is None:
            return ConnectResult(status=Status.NOT_CONNECTED, message="No API key.")
        status = self._probe()
        messages = {
            Status.CONNECTED: "Connected with the stored Notion token.",
            Status.AUTH_EXPIRED: "Notion rejected the token.",
            Status.ERROR: "Notion is unavailable.",
        }
        return ConnectResult(status=status, message=messages.get(status))

    def ping(self) -> Status:
        if self._api_key() is None:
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
        return ToolResult.success(result)

    # --- credential helpers ------------------------------------------

    def _api_key(self) -> str | None:
        key = self.ctx.secrets.get(CORE_API_KEY)
        return key if isinstance(key, str) and key else None

    def _require_key(self) -> str:
        key = self._api_key()
        if key is None:
            raise _Fail(_AUTH_EXPIRED, "No Notion token is stored. Connect the plugin.")
        return key

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        token = self._api_key()
        if token is None:
            return Status.NOT_CONNECTED
        headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            response = _request(
                "GET",
                f"{_base_url()}/users/me",
                headers=headers,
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

    def _api(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float = HTTP_TIMEOUT,
    ) -> dict[str, Any]:
        token = self._require_key()
        headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            response = _request(
                method,
                f"{_base_url()}{path}",
                params=params,
                json=json_body,
                headers=headers,
                timeout=timeout,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "The Notion API is unavailable.", True
            ) from exc
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code, payload)
        if payload is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Notion returned an invalid response.", True)
        return payload

    # --- connection tools --------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._api("GET", "/users/me")
        return {
            "mode": AuthMode.API_KEY.value,
            "connected": True,
            "credential_present": True,
            "user": _user_summary(payload),
        }

    # --- search / pages ----------------------------------------------

    def _tool_search(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"page_size": _page_size_arg(args)}
        query = _opt_str(args, "query", max_len=2000)
        if query is not None:
            body["query"] = query
        object_type = _opt_enum(args, "object_type", ("page", "database"))
        if object_type is not None:
            body["filter"] = {"property": "object", "value": object_type}
        cursor = _opt_str(args, "start_cursor", max_len=500)
        if cursor is not None:
            body["start_cursor"] = cursor
        return _page_payload(self._api("POST", "/search", json_body=body))

    def _tool_get_page(self, args: dict[str, Any]) -> dict[str, Any]:
        page_id = _id_arg(args, "page_id")
        return {"page": self._api("GET", f"/pages/{_q(page_id)}")}

    def _tool_create_page(self, args: dict[str, Any]) -> dict[str, Any]:
        parent_type = _opt_enum(args, "parent_type", ("page", "database")) or "page"
        parent_id = _id_arg(args, "parent_id")
        properties = _obj_arg(args, "properties")
        body: dict[str, Any] = {
            "parent": {f"{parent_type}_id": parent_id},
            "properties": properties,
        }
        children = _obj_list_arg(args, "children", required=False, max_items=100)
        if children is not None:
            body["children"] = children
        icon = _obj_arg(args, "icon", required=False)
        if icon is not None:
            body["icon"] = icon
        cover = _obj_arg(args, "cover", required=False)
        if cover is not None:
            body["cover"] = cover
        return {"page": self._api("POST", "/pages", json_body=body)}

    def _page_update_body(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {}
        properties = _obj_arg(args, "properties", required=False)
        if properties is not None:
            body["properties"] = properties
        if args.get("archived") is not None:
            body["archived"] = _bool_arg(args, "archived", False)
        if args.get("in_trash") is not None:
            body["in_trash"] = _bool_arg(args, "in_trash", False)
        icon = _obj_arg(args, "icon", required=False)
        if icon is not None:
            body["icon"] = icon
        cover = _obj_arg(args, "cover", required=False)
        if cover is not None:
            body["cover"] = cover
        if not body:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one field to update.")
        return body

    def _tool_update_page(self, args: dict[str, Any]) -> dict[str, Any]:
        page_id = _id_arg(args, "page_id")
        body = self._page_update_body(args)
        return {"page": self._api("PATCH", f"/pages/{_q(page_id)}", json_body=body)}

    # --- blocks -------------------------------------------------------

    def _tool_get_block(self, args: dict[str, Any]) -> dict[str, Any]:
        block_id = _id_arg(args, "block_id")
        return {"block": self._api("GET", f"/blocks/{_q(block_id)}")}

    def _tool_get_block_children(self, args: dict[str, Any]) -> dict[str, Any]:
        block_id = _id_arg(args, "block_id")
        params: dict[str, Any] = {"page_size": _page_size_arg(args)}
        cursor = _opt_str(args, "start_cursor", max_len=500)
        if cursor is not None:
            params["start_cursor"] = cursor
        payload = self._api("GET", f"/blocks/{_q(block_id)}/children", params=params)
        return _page_payload(payload)

    def _tool_append_block_children(self, args: dict[str, Any]) -> dict[str, Any]:
        block_id = _id_arg(args, "block_id")
        children = _obj_list_arg(args, "children", required=True, max_items=100)
        payload = self._api(
            "PATCH",
            f"/blocks/{_q(block_id)}/children",
            json_body={"children": children},
        )
        return _page_payload(payload)

    def _tool_update_block(self, args: dict[str, Any]) -> dict[str, Any]:
        block_id = _id_arg(args, "block_id")
        block = _obj_arg(args, "block")
        return {"block": self._api("PATCH", f"/blocks/{_q(block_id)}", json_body=block)}

    def _tool_delete_block(self, args: dict[str, Any]) -> dict[str, Any]:
        block_id = _id_arg(args, "block_id")
        payload = self._api("DELETE", f"/blocks/{_q(block_id)}")
        return {"block": payload, "archived": payload.get("archived")}

    # --- databases ----------------------------------------------------

    def _tool_get_database(self, args: dict[str, Any]) -> dict[str, Any]:
        database_id = _id_arg(args, "database_id")
        return {"database": self._api("GET", f"/databases/{_q(database_id)}")}

    def _tool_query_database(self, args: dict[str, Any]) -> dict[str, Any]:
        database_id = _id_arg(args, "database_id")
        body: dict[str, Any] = {"page_size": _page_size_arg(args)}
        filter_obj = _obj_arg(args, "filter", required=False)
        if filter_obj is not None:
            body["filter"] = filter_obj
        sorts = _obj_list_arg(args, "sorts", required=False, max_items=10)
        if sorts is not None:
            body["sorts"] = sorts
        cursor = _opt_str(args, "start_cursor", max_len=500)
        if cursor is not None:
            body["start_cursor"] = cursor
        payload = self._api(
            "POST", f"/databases/{_q(database_id)}/query", json_body=body
        )
        return _page_payload(payload)

    def _tool_create_database(self, args: dict[str, Any]) -> dict[str, Any]:
        parent_page_id = _id_arg(args, "parent_page_id")
        title = _req_str(args, "title", max_len=2000)
        properties = _obj_arg(args, "properties")
        body: dict[str, Any] = {
            "parent": {"page_id": parent_page_id},
            "title": [{"type": "text", "text": {"content": title}}],
            "properties": properties,
        }
        if args.get("is_inline") is not None:
            body["is_inline"] = _bool_arg(args, "is_inline", False)
        icon = _obj_arg(args, "icon", required=False)
        if icon is not None:
            body["icon"] = icon
        cover = _obj_arg(args, "cover", required=False)
        if cover is not None:
            body["cover"] = cover
        return {"database": self._api("POST", "/databases", json_body=body)}

    def _tool_update_database(self, args: dict[str, Any]) -> dict[str, Any]:
        database_id = _id_arg(args, "database_id")
        body: dict[str, Any] = {}
        title = _opt_str(args, "title", max_len=2000)
        if title is not None:
            body["title"] = [{"type": "text", "text": {"content": title}}]
        properties = _obj_arg(args, "properties", required=False)
        if properties is not None:
            body["properties"] = properties
        if args.get("archived") is not None:
            body["archived"] = _bool_arg(args, "archived", False)
        if args.get("is_inline") is not None:
            body["is_inline"] = _bool_arg(args, "is_inline", False)
        icon = _obj_arg(args, "icon", required=False)
        if icon is not None:
            body["icon"] = icon
        cover = _obj_arg(args, "cover", required=False)
        if cover is not None:
            body["cover"] = cover
        if not body:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one field to update.")
        return {"database": self._api("PATCH", f"/databases/{_q(database_id)}", json_body=body)}

    # --- database entries (pages) ------------------------------------

    def _tool_create_database_entry(self, args: dict[str, Any]) -> dict[str, Any]:
        database_id = _id_arg(args, "database_id")
        properties = _obj_arg(args, "properties")
        body: dict[str, Any] = {
            "parent": {"database_id": database_id},
            "properties": properties,
        }
        children = _obj_list_arg(args, "children", required=False, max_items=100)
        if children is not None:
            body["children"] = children
        icon = _obj_arg(args, "icon", required=False)
        if icon is not None:
            body["icon"] = icon
        cover = _obj_arg(args, "cover", required=False)
        if cover is not None:
            body["cover"] = cover
        return {"page": self._api("POST", "/pages", json_body=body)}

    def _tool_update_database_entry(self, args: dict[str, Any]) -> dict[str, Any]:
        page_id = _id_arg(args, "page_id")
        body = self._page_update_body(args)
        return {"page": self._api("PATCH", f"/pages/{_q(page_id)}", json_body=body)}

    def _tool_retrieve_page_property(self, args: dict[str, Any]) -> dict[str, Any]:
        page_id = _id_arg(args, "page_id")
        property_id = _property_arg(args, "property_id")
        return {
            "property": self._api(
                "GET", f"/pages/{_q(page_id)}/properties/{_q(property_id)}"
            )
        }

    # --- users --------------------------------------------------------

    def _tool_list_users(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {"page_size": _page_size_arg(args)}
        cursor = _opt_str(args, "start_cursor", max_len=500)
        if cursor is not None:
            params["start_cursor"] = cursor
        return _page_payload(self._api("GET", "/users", params=params))

    def _tool_get_user(self, args: dict[str, Any]) -> dict[str, Any]:
        user_id = _id_arg(args, "user_id")
        payload = self._api("GET", f"/users/{_q(user_id)}")
        return {"user": _user_summary(payload)}

    # --- comments -----------------------------------------------------

    def _tool_create_comment(self, args: dict[str, Any]) -> dict[str, Any]:
        page_id = _opt_id_arg(args, "page_id")
        discussion_id = _opt_id_arg(args, "discussion_id")
        if (page_id is None) == (discussion_id is None):
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide exactly one of 'page_id' or 'discussion_id'.",
            )
        text = _opt_str(args, "text", max_len=2000)
        rich_text = _obj_list_arg(args, "rich_text", required=False, max_items=100)
        if text is None and rich_text is None:
            raise _Fail(_INVALID_ARGUMENTS, "Provide either 'text' or 'rich_text'.")
        if text is not None and rich_text is not None:
            raise _Fail(_INVALID_ARGUMENTS, "Provide only one of 'text' or 'rich_text'.")
        content = (
            rich_text
            if rich_text is not None
            else [{"type": "text", "text": {"content": text or ""}}]
        )
        body: dict[str, Any] = {"rich_text": content}
        if page_id is not None:
            body["parent"] = {"page_id": page_id}
        else:
            body["discussion_id"] = discussion_id
        return {"comment": self._api("POST", "/comments", json_body=body)}

    def _tool_get_comments(self, args: dict[str, Any]) -> dict[str, Any]:
        block_id = _id_arg(args, "block_id")
        params: dict[str, Any] = {
            "block_id": block_id,
            "page_size": _page_size_arg(args),
        }
        cursor = _opt_str(args, "start_cursor", max_len=500)
        if cursor is not None:
            params["start_cursor"] = cursor
        return _page_payload(self._api("GET", "/comments", params=params))
