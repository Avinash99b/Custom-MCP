"""GitLab connector plugin (personal/project/group access token auth).

The host loads this module as the isolated package ``mcp_plugin_gitlab`` and
resolves ``GitLabPlugin`` from the manifest entry ``plugin:GitLabPlugin``. It
advertises only ``api_key`` auth: the owner supplies a GitLab personal, project
or group **access token**, the core stores it at ``core.api_key`` and this
plugin sends it on every request as the standard GitLab REST header
``PRIVATE-TOKEN: <token>`` to the GitLab API (``https://gitlab.com/api/v4`` by
default; override with ``CUSTOM_MCP_GITLAB_BASE_URL`` for self-hosted GitLab).

Design notes
------------
* Every upstream HTTP call funnels through :func:`_request` so tests can
  monkeypatch exactly one symbol, and every call has a finite timeout.
* GitLab project identifiers may be a numeric id or a namespaced path such as
  ``group/project``; the whole identifier is quoted with
  ``urllib.parse.quote(value, safe="")`` (so ``/`` becomes ``%2F``) after being
  validated. The same is done for other path segments (branches, file paths and
  the project paths used by the project-scoped search).
* The credential is sent only in the ``PRIVATE-TOKEN`` header, never in a query
  string, and never appears in a result, log line, description, schema or
  storage value.
* The tool set is table driven (``_TOOLS``) and does not depend on credentials,
  so ``list_tools()`` is fast and always works.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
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

#: Environment override for the API base URL (read at call time; used by tests).
BASE_URL_ENV = "CUSTOM_MCP_GITLAB_BASE_URL"
DEFAULT_BASE_URL = "https://gitlab.com/api/v4"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: GitLab page/per_page bounds (the API caps ``per_page`` at 100).
DEFAULT_PER_PAGE = 20
PAGE_MAX = 100

#: Output bounds so one call cannot flood the caller.
MAX_OUTPUT_CHARS = 150_000
MAX_ERROR_CHARS = 300
#: File content cap, deliberately below ``MAX_OUTPUT_CHARS`` so the structured
#: result (content + metadata) survives ``_bound`` instead of being replaced by
#: an unparseable preview.
MAX_FILE_CHARS = 120_000

#: Stable failure codes.
_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"

#: Enum value sets.
_PROJECT_ORDER = (
    "id",
    "name",
    "path",
    "created_at",
    "updated_at",
    "last_activity_at",
    "similarity",
)
_SORT = ("asc", "desc")
_ISSUE_STATES = ("opened", "closed", "all")
_ISSUE_ORDER = ("created_at", "updated_at", "priority")
_ISSUE_EVENTS = ("close", "reopen")
_MR_STATES = ("opened", "closed", "locked", "merged", "all")
_MR_ORDER = ("created_at", "updated_at", "title")
_MR_EVENTS = ("close", "reopen")
_PIPELINE_ORDER = ("id", "status", "ref", "updated_at")
_PIPELINE_STATUSES = (
    "created",
    "waiting_for_resource",
    "preparing",
    "pending",
    "running",
    "failed",
    "success",
    "canceled",
    "skipped",
    "manual",
    "scheduled",
)
_JOB_STATUSES = (
    "created",
    "pending",
    "running",
    "failed",
    "success",
    "canceled",
    "skipped",
    "manual",
)
_SEARCH_SCOPES = ("projects", "issues", "merge_requests", "blobs")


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
    """Return the GitLab API root without a trailing slash (env overridable)."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


def _auth_headers(token: str) -> dict[str, str]:
    """Build the authenticated GitLab request headers.

    The access token is sent as ``PRIVATE-TOKEN`` (the standard GitLab REST
    header) and never in a query string. Line breaks are rejected to prevent
    header injection.
    """
    if "\r" in token or "\n" in token:
        raise _Fail(_AUTH_EXPIRED, "The stored GitLab token is invalid.")
    return {"PRIVATE-TOKEN": token, "Accept": "application/json"}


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


def _decode_payload(response: Any) -> Any:
    """Return the decoded JSON body, or ``None`` when missing/malformed."""
    try:
        return response.json()
    except ValueError:
        return None


def _clip(text: str, limit: int = MAX_ERROR_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _upstream_message(payload: Any) -> str:
    """Pull a short, safe human message out of a GitLab error body."""
    if isinstance(payload, str):
        return _clip(payload)
    if not isinstance(payload, dict):
        return ""
    for key in ("error", "message", "error_description"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return _clip(value)
        if isinstance(value, dict):
            parts = [str(item) for item in value.values() if item]
            if parts:
                return _clip("; ".join(parts))
    errors = payload.get("errors")
    if isinstance(errors, list):
        parts = [str(item) for item in errors if item]
        if parts:
            return _clip("; ".join(parts))
    return ""


def _raise_for_status(code: int, payload: Any) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "GitLab rejected the token, or the token lacks the required scope.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested GitLab resource was not found.")
    if code == 409:
        raise _Fail(_CONFLICT, "GitLab reported a conflict for this resource.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The GitLab API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The GitLab API is unavailable.", True)
    detail = _upstream_message(payload)
    suffix = f": {detail}" if detail else ""
    raise _Fail(_UPSTREAM_ERROR, f"GitLab returned status {code}{suffix}")


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _reject_control(value: str, key: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must not contain control characters.")


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 1000) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    _reject_control(value, key)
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
    _reject_control(value, key)
    return value


def _int_arg(
    args: dict[str, Any],
    key: str,
    default: int | None,
    *,
    lo: int = 1,
    hi: int = 1_000_000_000,
) -> int:
    value = args.get(key, default)
    if value is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' is required.")
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer between {lo} and {hi}.")
    return value


def _opt_int(args: dict[str, Any], key: str, *, lo: int = 1, hi: int = 1_000_000_000) -> int | None:
    if args.get(key) is None:
        return None
    return _int_arg(args, key, None, lo=lo, hi=hi)


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _bool_text(args: dict[str, Any], key: str) -> str | None:
    """Return ``"true"``/``"false"`` for an optional boolean argument."""
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return "true" if value else "false"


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


def _int_list_arg(
    args: dict[str, Any], key: str, *, max_items: int = 50
) -> list[int] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not value or len(value) > max_items:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a non-empty list of up to {max_items} integers.",
        )
    out: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must contain positive integers.")
        out.append(item)
    return out


def _bounded_int(
    args: dict[str, Any], key: str, default: int, *, lo: int, hi: int
) -> int:
    """Return an integer argument clamped to ``[lo, hi]`` (defensive bound)."""
    value = args.get(key, default)
    if value is None:
        value = default
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer.")
    if value < lo:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at least {lo}.")
    return min(value, hi)


def _page_params(args: dict[str, Any], default_per_page: int = DEFAULT_PER_PAGE) -> dict[str, Any]:
    """Return bounded ``page``/``per_page`` query parameters."""
    return {
        "page": _bounded_int(args, "page", 1, lo=1, hi=1_000_000),
        "per_page": _bounded_int(args, "per_page", default_per_page, lo=1, hi=PAGE_MAX),
    }


def _segment(value: str, what: str) -> str:
    """Quote one URL path segment so it cannot reshape the request."""
    if "\r" in value or "\n" in value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{what}' must not contain line breaks.")
    return quote(value, safe="")


def _project(args: dict[str, Any], key: str = "project") -> str:
    """Return a quoted project id/path (numeric id or ``group/project``)."""
    return _segment(_req_str(args, key, max_len=255), key)


def _project_path(args: dict[str, Any], prefix: str) -> str:
    return f"/projects/{_project(args)}{prefix}"


def _as_dict(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _Fail(_UPSTREAM_UNAVAILABLE, "GitLab returned an unexpected response.", True)
    return data


def _as_list(data: Any) -> list[Any]:
    return data if isinstance(data, list) else []


def _header_int(headers: Any, name: str) -> int | None:
    """Read a positive-integer pagination header, tolerating mocks/absences."""
    if headers is None:
        return None
    try:
        raw = headers.get(name)
    except Exception:
        return None
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _page_meta(headers: Any) -> dict[str, Any]:
    """Expose GitLab's `X-Next-Page`/`X-Total` pagination so callers can page."""
    meta: dict[str, Any] = {}
    next_page = _header_int(headers, "X-Next-Page")
    total = _header_int(headers, "X-Total")
    total_pages = _header_int(headers, "X-Total-Pages")
    if next_page is not None:
        meta["next_page"] = next_page
    if total is not None:
        meta["total"] = total
    if total_pages is not None:
        meta["total_pages"] = total_pages
    return meta


def _bound(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = json.dumps(payload, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Use a smaller per_page or narrow the request.",
    }


# --------------------------------------------------------------------------
# Result summarizers (bounded, JSON-serializable, secret-free)
# --------------------------------------------------------------------------


def _username(value: Any) -> str | None:
    if isinstance(value, dict):
        username = value.get("username")
        return username if isinstance(username, str) else None
    return None


def _usernames(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [name for item in value if (name := _username(item)) is not None]


def _summarize_user(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "username": data.get("username"),
        "name": data.get("name"),
        "state": data.get("state"),
        "email": data.get("email"),
        "web_url": data.get("web_url"),
        "is_admin": data.get("is_admin"),
        "bot": data.get("bot"),
        "created_at": data.get("created_at"),
    }


def _summarize_namespace(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {
        "id": value.get("id"),
        "name": value.get("name"),
        "path": value.get("path"),
        "full_path": value.get("full_path"),
        "kind": value.get("kind"),
    }


def _summarize_project(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "name": data.get("name"),
        "path": data.get("path"),
        "path_with_namespace": data.get("path_with_namespace"),
        "name_with_namespace": data.get("name_with_namespace"),
        "namespace": _summarize_namespace(data.get("namespace")),
        "description": data.get("description"),
        "visibility": data.get("visibility"),
        "default_branch": data.get("default_branch"),
        "web_url": data.get("web_url"),
        "ssh_url_to_repo": data.get("ssh_url_to_repo"),
        "http_url_to_repo": data.get("http_url_to_repo"),
        "star_count": data.get("star_count"),
        "forks_count": data.get("forks_count"),
        "open_issues_count": data.get("open_issues_count"),
        "archived": data.get("archived"),
        "last_activity_at": data.get("last_activity_at"),
    }


def _summarize_member(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "username": data.get("username"),
        "name": data.get("name"),
        "state": data.get("state"),
        "access_level": data.get("access_level"),
        "web_url": data.get("web_url"),
        "expires_at": data.get("expires_at"),
    }


def _summarize_issue(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    milestone = data.get("milestone")
    return {
        "id": data.get("id"),
        "iid": data.get("iid"),
        "project_id": data.get("project_id"),
        "title": data.get("title"),
        "description": data.get("description"),
        "state": data.get("state"),
        "labels": data.get("labels") if isinstance(data.get("labels"), list) else [],
        "author": _username(data.get("author")),
        "assignees": _usernames(data.get("assignees")),
        "milestone": _summarize_milestone(milestone),
        "due_date": data.get("due_date"),
        "confidential": data.get("confidential"),
        "user_notes_count": data.get("user_notes_count"),
        "upvotes": data.get("upvotes"),
        "downvotes": data.get("downvotes"),
        "web_url": data.get("web_url"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "closed_at": data.get("closed_at"),
    }


def _summarize_milestone(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {
        "id": value.get("id"),
        "iid": value.get("iid"),
        "title": value.get("title"),
        "state": value.get("state"),
        "due_date": value.get("due_date"),
    }





def _summarize_merge_request(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "iid": data.get("iid"),
        "project_id": data.get("project_id"),
        "title": data.get("title"),
        "description": data.get("description"),
        "state": data.get("state"),
        "source_branch": data.get("source_branch"),
        "target_branch": data.get("target_branch"),
        "author": _username(data.get("author")),
        "assignees": _usernames(data.get("assignees")),
        "labels": data.get("labels") if isinstance(data.get("labels"), list) else [],
        "draft": data.get("draft"),
        "work_in_progress": data.get("work_in_progress"),
        "merge_status": data.get("merge_status"),
        "detailed_merge_status": data.get("detailed_merge_status"),
        "has_conflicts": data.get("has_conflicts"),
        "sha": data.get("sha"),
        "merge_commit_sha": data.get("merge_commit_sha"),
        "squash_commit_sha": data.get("squash_commit_sha"),
        "user_notes_count": data.get("user_notes_count"),
        "upvotes": data.get("upvotes"),
        "downvotes": data.get("downvotes"),
        "source_project_id": data.get("source_project_id"),
        "target_project_id": data.get("target_project_id"),
        "web_url": data.get("web_url"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "merged_at": data.get("merged_at"),
        "closed_at": data.get("closed_at"),
    }


def _summarize_branch(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    commit = data.get("commit")
    commit = commit if isinstance(commit, dict) else {}
    return {
        "name": data.get("name"),
        "merged": data.get("merged"),
        "protected": data.get("protected"),
        "default": data.get("default"),
        "developers_can_push": data.get("developers_can_push"),
        "developers_can_merge": data.get("developers_can_merge"),
        "web_url": data.get("web_url"),
        "commit": {
            "id": commit.get("id"),
            "short_id": commit.get("short_id"),
            "title": commit.get("title"),
            "created_at": commit.get("created_at"),
            "author_name": commit.get("author_name"),
        },
    }


def _summarize_pipeline(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "iid": data.get("iid"),
        "project_id": data.get("project_id"),
        "status": data.get("status"),
        "ref": data.get("ref"),
        "sha": data.get("sha"),
        "source": data.get("source"),
        "web_url": data.get("web_url"),
        "user": _username(data.get("user")),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "duration": data.get("duration"),
        "queued_duration": data.get("queued_duration"),
    }


def _summarize_job(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    pipeline = data.get("pipeline")
    return {
        "id": data.get("id"),
        "name": data.get("name"),
        "stage": data.get("stage"),
        "status": data.get("status"),
        "ref": data.get("ref"),
        "allow_failure": data.get("allow_failure"),
        "tag_list": data.get("tag_list") if isinstance(data.get("tag_list"), list) else [],
        "web_url": data.get("web_url"),
        "user": _username(data.get("user")),
        "pipeline": {"id": pipeline.get("id")} if isinstance(pipeline, dict) else None,
        "created_at": data.get("created_at"),
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "duration": data.get("duration"),
    }


def _decode_file_content(content: Any, encoding: Any) -> str | None:
    """Decode GitLab's base64 file payload into text, or ``None``."""
    if not isinstance(content, str):
        return None
    if isinstance(encoding, str) and encoding.lower() not in ("base64", ""):
        return None
    try:
        raw = base64.b64decode(content)
    except (binascii.Error, ValueError):
        return None
    return raw.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------
# JSON-Schema helpers (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _i(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": desc, **extra}


def _b(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "boolean", "description": desc, **extra}


def _e(desc: str, values: tuple[str, ...], **extra: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc, **extra}


def _project_prop() -> dict[str, Any]:
    return _s(
        "Project numeric id or namespaced path, e.g. '123' or 'group/project'.",
        minLength=1,
        maxLength=255,
    )


def _iid_prop(what: str) -> dict[str, Any]:
    return _i(f"{what} internal id (iid), as shown in the project. Not the global id.", minimum=1)


def _page_props(default_per_page: int = DEFAULT_PER_PAGE) -> dict[str, Any]:
    return {
        "page": _i("Page number (1-based).", minimum=1, default=1),
        "per_page": _i(
            f"Items per page (1-{PAGE_MAX}, default {default_per_page}); clamped to {PAGE_MAX}.",
            minimum=1,
            maximum=PAGE_MAX,
            default=default_per_page,
        ),
    }


def _sort_props(default: str = "desc") -> dict[str, Any]:
    return {"sort": _e(f"Sort direction (default {default}).", _SORT)}


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Return the GitLab user that owns the stored access token (id, username, "
        "name, state, email, web_url). Never returns the token.",
        dict,
    ),
    _Tool(
        "list_projects",
        "List GitLab projects visible to the token. Filter with membership (projects "
        "the user is a member of), owned (projects the user owns), simple (lighter "
        "payload) and a name search; order_by/sort control ordering.",
        lambda: {
            "membership": _b("Only projects the user is a member of."),
            "owned": _b("Only projects owned by the user."),
            "simple": _b("Return a lighter payload (id, path, default_branch, ...)."),
            "search": _s("Filter by project name (substring).", maxLength=255),
            "order_by": _e("Ordering key.", _PROJECT_ORDER),
            **_sort_props(),
            **_page_props(),
        },
    ),
    _Tool(
        "get_project",
        "Get one project's metadata (default branch, visibility, namespace, stars, "
        "fork/open-issue counts, URLs, timestamps).",
        lambda: {"project": _project_prop()},
        ("project",),
    ),
    _Tool(
        "list_project_members",
        "List a project's members (username, name, access_level, state, expiry). "
        "Optionally filter by a username or name substring.",
        lambda: {
            "project": _project_prop(),
            "query": _s("Filter members by username or name (substring).", maxLength=255),
            **_page_props(),
        },
        ("project",),
    ),
    _Tool(
        "list_issues",
        "List a project's issues (state opened/closed/all), filterable by labels, "
        "milestone, assignee and a search term; order by created/updated/priority.",
        lambda: {
            "project": _project_prop(),
            "state": _e("Issue state filter (default opened).", _ISSUE_STATES),
            "labels": _s("Comma-separated label names, e.g. 'bug,frontend'.", maxLength=500),
            "milestone": _s("Milestone title to filter by.", maxLength=255),
            "assignee_username": _s("Filter by assignee username.", maxLength=255),
            "search": _s("Search issue title and description.", maxLength=255),
            "order_by": _e("Ordering key.", _ISSUE_ORDER),
            **_sort_props(),
            **_page_props(),
        },
        ("project",),
    ),
    _Tool(
        "get_issue",
        "Get one issue by iid (title, description, state, labels, author, assignees, "
        "milestone, due date, counts).",
        lambda: {
            "project": _project_prop(),
            "issue_iid": _iid_prop("Issue"),
        },
        ("project", "issue_iid"),
    ),
    _Tool(
        "create_issue",
        "Create a project issue. 'title' is required; optionally set a description, "
        "comma-separated labels, assignee ids, milestone id, due date and "
        "confidentiality. This writes to GitLab.",
        lambda: {
            "project": _project_prop(),
            "title": _s("Issue title.", minLength=1, maxLength=255),
            "description": _s("Issue description in Markdown.", maxLength=65536),
            "labels": _s("Comma-separated label names.", maxLength=500),
            "assignee_ids": {
                "type": "array",
                "items": {"type": "integer"},
                "maxItems": 50,
                "description": "User ids to assign.",
            },
            "milestone_id": _i("Milestone id.", minimum=1),
            "due_date": _s("Due date as YYYY-MM-DD.", maxLength=10),
            "confidential": _b("Mark the issue confidential."),
        },
        ("project", "title"),
    ),
    _Tool(
        "update_issue",
        "Update an issue's title, description, labels, assignees, milestone, due date, "
        "confidentiality or state (close/reopen). Provide at least one field. Writes "
        "to GitLab.",
        lambda: {
            "project": _project_prop(),
            "issue_iid": _iid_prop("Issue"),
            "title": _s("New title.", minLength=1, maxLength=255),
            "description": _s("New description in Markdown.", maxLength=65536),
            "labels": _s("Replacement comma-separated label names.", maxLength=500),
            "assignee_ids": {
                "type": "array",
                "items": {"type": "integer"},
                "maxItems": 50,
                "description": "Replacement assignee user ids.",
            },
            "milestone_id": _i("New milestone id.", minimum=1),
            "due_date": _s("New due date as YYYY-MM-DD.", maxLength=10),
            "confidential": _b("Set confidentiality."),
            "state_event": _e("Close or reopen the issue.", _ISSUE_EVENTS),
        },
        ("project", "issue_iid"),
    ),
    _Tool(
        "close_issue",
        "Close a project issue. This changes the issue state (reversible with "
        "update_issue and state_event=reopen).",
        lambda: {
            "project": _project_prop(),
            "issue_iid": _iid_prop("Issue"),
        },
        ("project", "issue_iid"),
    ),
    _Tool(
        "list_merge_requests",
        "List a project's merge requests (state opened/closed/locked/merged/all), "
        "filterable by source/target branch and labels; order by created/updated/title.",
        lambda: {
            "project": _project_prop(),
            "state": _e("Merge request state filter (default opened).", _MR_STATES),
            "source_branch": _s("Filter by source branch.", maxLength=255),
            "target_branch": _s("Filter by target branch.", maxLength=255),
            "labels": _s("Comma-separated label names.", maxLength=500),
            "order_by": _e("Ordering key.", _MR_ORDER),
            **_sort_props(),
            **_page_props(),
        },
        ("project",),
    ),
    _Tool(
        "get_merge_request",
        "Get one merge request by iid (state, branches, merge status, draft flag, "
        "conflicts, commits, labels, assignees, timestamps).",
        lambda: {
            "project": _project_prop(),
            "merge_request_iid": _iid_prop("Merge request"),
        },
        ("project", "merge_request_iid"),
    ),
    _Tool(
        "create_merge_request",
        "Open a merge request from source_branch into target_branch. Title and both "
        "branches are required; optionally set a description, labels, assignee, "
        "milestone and squash/remove-source-branch behaviour.",
        lambda: {
            "project": _project_prop(),
            "source_branch": _s("Source branch name.", minLength=1, maxLength=255),
            "target_branch": _s("Target branch name.", minLength=1, maxLength=255),
            "title": _s("Merge request title.", minLength=1, maxLength=255),
            "description": _s("Merge request description in Markdown.", maxLength=65536),
            "labels": _s("Comma-separated label names.", maxLength=500),
            "assignee_id": _i("Assignee user id.", minimum=1),
            "milestone_id": _i("Milestone id.", minimum=1),
            "remove_source_branch": _b("Remove the source branch when merged."),
            "squash": _b("Squash commits when merging."),
        },
        ("project", "source_branch", "target_branch", "title"),
    ),
    _Tool(
        "update_merge_request",
        "Update a merge request's title, description, target branch, labels, assignee "
        "or state (close/reopen). Provide at least one field. Writes to GitLab.",
        lambda: {
            "project": _project_prop(),
            "merge_request_iid": _iid_prop("Merge request"),
            "title": _s("New title.", minLength=1, maxLength=255),
            "description": _s("New description in Markdown.", maxLength=65536),
            "target_branch": _s("New target branch.", minLength=1, maxLength=255),
            "labels": _s("Replacement comma-separated label names.", maxLength=500),
            "assignee_id": _i("New assignee user id.", minimum=1),
            "state_event": _e("Close or reopen the merge request.", _MR_EVENTS),
            "remove_source_branch": _b("Remove the source branch when merged."),
            "squash": _b("Squash commits when merging."),
        },
        ("project", "merge_request_iid"),
    ),
    _Tool(
        "merge_merge_request",
        "DESTRUCTIVE: merge a merge request immediately. Optionally pin the head "
        "commit with sha, set the merge/squash commit message, squash, or remove the "
        "source branch. This cannot be undone.",
        lambda: {
            "project": _project_prop(),
            "merge_request_iid": _iid_prop("Merge request"),
            "merge_commit_message": _s("Message for the merge commit.", maxLength=2000),
            "squash_commit_message": _s("Message for the squashed commit.", maxLength=2000),
            "squash": _b("Squash the commits before merging."),
            "should_remove_source_branch": _b("Remove the source branch after merging."),
            "sha": _s("Head commit sha that must match before merging.", maxLength=100),
        },
        ("project", "merge_request_iid"),
    ),
    _Tool(
        "list_branches",
        "List a project's repository branches with their head commit and protection "
        "status. Optionally filter by a branch name substring.",
        lambda: {
            "project": _project_prop(),
            "search": _s("Filter by branch name (substring).", maxLength=255),
            **_page_props(),
        },
        ("project",),
    ),
    _Tool(
        "create_branch",
        "Create a branch from an existing ref (branch name, tag or commit sha).",
        lambda: {
            "project": _project_prop(),
            "branch": _s("New branch name, e.g. 'feature/x'.", minLength=1, maxLength=255),
            "ref": _s("Source branch, tag or commit sha.", minLength=1, maxLength=255),
        },
        ("project", "branch", "ref"),
    ),
    _Tool(
        "list_pipelines",
        "List a project's pipelines, filterable by ref and status; order by "
        "id/status/ref/updated_at. Newest first by default.",
        lambda: {
            "project": _project_prop(),
            "ref": _s("Branch or tag name to filter by.", maxLength=255),
            "status": _e("Pipeline status filter.", _PIPELINE_STATUSES),
            "order_by": _e("Ordering key.", _PIPELINE_ORDER),
            **_sort_props(),
            **_page_props(),
        },
        ("project",),
    ),
    _Tool(
        "get_pipeline",
        "Get one pipeline by id (status, ref, sha, source, duration, user, URLs).",
        lambda: {
            "project": _project_prop(),
            "pipeline_id": _i("Pipeline id.", minimum=1),
        },
        ("project", "pipeline_id"),
    ),
    _Tool(
        "list_pipeline_jobs",
        "List the jobs of a pipeline, optionally filtered by job status.",
        lambda: {
            "project": _project_prop(),
            "pipeline_id": _i("Pipeline id.", minimum=1),
            "scope": _e("Only return jobs in this state.", _JOB_STATUSES),
            **_page_props(),
        },
        ("project", "pipeline_id"),
    ),
    _Tool(
        "retry_pipeline_job",
        "Retry a failed or canceled pipeline job. This starts a real job run; it is a "
        "side effect but is not destructive.",
        lambda: {
            "project": _project_prop(),
            "job_id": _i("Job id.", minimum=1),
        },
        ("project", "job_id"),
    ),
    _Tool(
        "get_file",
        "Get a repository file's decoded UTF-8 contents at a ref (branch, tag or "
        "commit). Content is capped and flagged when truncated.",
        lambda: {
            "project": _project_prop(),
            "file_path": _s("File path, e.g. 'src/app.py'.", minLength=1, maxLength=1024),
            "ref": _s("Branch, tag or commit sha to read.", minLength=1, maxLength=255),
        },
        ("project", "file_path", "ref"),
    ),
    _Tool(
        "create_or_update_file",
        "Create (update=false) or update (update=true) a repository file with a "
        "commit. Content is plain UTF-8. Updating an existing file requires "
        "update=true. This writes a commit to GitLab.",
        lambda: {
            "project": _project_prop(),
            "file_path": _s("File path, e.g. 'docs/readme.md'.", minLength=1, maxLength=1024),
            "branch": _s("Branch to commit to.", minLength=1, maxLength=255),
            "content": _s("New UTF-8 file content.", maxLength=1_000_000),
            "commit_message": _s("Commit message.", minLength=1, maxLength=500),
            "update": _b("Update an existing file instead of creating a new one."),
        },
        ("project", "file_path", "branch", "content", "commit_message"),
    ),
    _Tool(
        "delete_file",
        "DESTRUCTIVE: delete a repository file by committing its removal. Cannot be "
        "undone without restoring the commit.",
        lambda: {
            "project": _project_prop(),
            "file_path": _s("File path to delete.", minLength=1, maxLength=1024),
            "branch": _s("Branch to commit the deletion to.", minLength=1, maxLength=255),
            "commit_message": _s("Commit message.", minLength=1, maxLength=500),
        },
        ("project", "file_path", "branch", "commit_message"),
    ),
    _Tool(
        "search",
        "Search GitLab for projects, issues, merge requests or blob (code) content. "
        "Set 'project' to scope blobs (and other scopes) to one project.",
        lambda: {
            "scope": _e("Search scope.", _SEARCH_SCOPES),
            "search": _s("Search term.", minLength=1, maxLength=500),
            "project": _project_prop(),
            **_page_props(),
        },
        ("scope", "search"),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class GitLabPlugin(MCPPlugin):
    """GitLab REST connector backed by one stored access token."""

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
            return ConnectResult(status=Status.NOT_CONNECTED, message="No access token.")
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored GitLab access token.",
            Status.AUTH_EXPIRED: "GitLab rejected the stored access token.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "GitLab is unavailable.")
        )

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
        handler = getattr(self, f"_tool_{name}")
        try:
            result = handler(args)
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)
        return ToolResult.success(_bound(result))

    # --- credential / connection helpers -----------------------------

    def _token(self) -> str | None:
        value = self.ctx.secrets.get(CORE_API_KEY)
        if not isinstance(value, str) or not value:
            return None
        if "\r" in value or "\n" in value:
            return None
        return value

    def _require_token(self) -> str:
        token = self._token()
        if token is None:
            raise _Fail(_AUTH_EXPIRED, "No GitLab access token is stored. Connect the plugin.")
        return token

    def _probe(self) -> Status:
        token = self._token()
        if token is None:
            return Status.NOT_CONNECTED
        try:
            response = _request(
                "GET",
                f"{_base_url()}/user",
                headers=_auth_headers(token),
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

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        allow_empty: bool = False,
        with_headers: bool = False,
    ) -> Any:
        token = self._require_token()
        try:
            response = _request(
                method,
                f"{_base_url()}{path}",
                params=params,
                json=json_body,
                headers=_auth_headers(token),
                timeout=HTTP_TIMEOUT,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "The GitLab API is unavailable.", True) from exc
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code, payload)
        if payload is None:
            if allow_empty:
                payload = {}
            else:
                raise _Fail(
                    _UPSTREAM_UNAVAILABLE,
                    "GitLab returned an invalid response.",
                    True,
                )
        if with_headers:
            return payload, getattr(response, "headers", None)
        return payload

    # --- user / projects ---------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"user": _summarize_user(_as_dict(self._call("GET", "/user")))}

    def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {}
        for key in ("membership", "owned", "simple"):
            value = _bool_text(args, key)
            if value is not None:
                params[key] = value
        search = _opt_str(args, "search", max_len=255)
        if search is not None:
            params["search"] = search
        order_by = _opt_enum(args, "order_by", _PROJECT_ORDER)
        if order_by is not None:
            params["order_by"] = order_by
        sort = _opt_enum(args, "sort", _SORT)
        if sort is not None:
            params["sort"] = sort
        params.update(_page_params(args))
        data, headers = self._call(
            "GET", "/projects", params=params, with_headers=True
        )
        result = {
            "items": [_summarize_project(item) for item in _as_list(data)],
            "count": len(_as_list(data)),
        }
        meta = _page_meta(headers)
        if meta:
            result["pagination"] = meta
        return result

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        data = _as_dict(self._call("GET", f"/projects/{_project(args)}"))
        return {"project": _summarize_project(data)}

    def _tool_list_project_members(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = _page_params(args)
        query = _opt_str(args, "query", max_len=255)
        if query is not None:
            params["query"] = query
        data, headers = self._call(
            "GET", _project_path(args, "/members"), params=params, with_headers=True
        )
        result = {
            "items": [_summarize_member(item) for item in _as_list(data)],
            "count": len(_as_list(data)),
        }
        meta = _page_meta(headers)
        if meta:
            result["pagination"] = meta
        return result

    # --- issues -------------------------------------------------------

    def _issue_params(self, args: dict[str, Any], *, default_state: str) -> dict[str, Any]:
        params: dict[str, Any] = {
            "state": _enum_arg(args, "state", _ISSUE_STATES, default_state),
            **_page_params(args),
        }
        for key in ("labels", "milestone", "assignee_username", "search"):
            value = _opt_str(args, key, max_len=500)
            if value is not None:
                params[key] = value
        order_by = _opt_enum(args, "order_by", _ISSUE_ORDER)
        if order_by is not None:
            params["order_by"] = order_by
        sort = _opt_enum(args, "sort", _SORT)
        if sort is not None:
            params["sort"] = sort
        return params

    def _tool_list_issues(self, args: dict[str, Any]) -> dict[str, Any]:
        params = self._issue_params(args, default_state="opened")
        data, headers = self._call(
            "GET", _project_path(args, "/issues"), params=params, with_headers=True
        )
        result = {
            "items": [_summarize_issue(item) for item in _as_list(data)],
            "count": len(_as_list(data)),
        }
        meta = _page_meta(headers)
        if meta:
            result["pagination"] = meta
        return result

    def _tool_get_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        iid = _int_arg(args, "issue_iid", None, lo=1)
        data = _as_dict(self._call("GET", _project_path(args, f"/issues/{iid}")))
        return {"issue": _summarize_issue(data)}

    def _tool_create_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"title": _req_str(args, "title", max_len=255)}
        description = _opt_str(args, "description", max_len=65536)
        if description is not None:
            body["description"] = description
        labels = _opt_str(args, "labels", max_len=500)
        if labels is not None:
            body["labels"] = labels
        assignees = _int_list_arg(args, "assignee_ids")
        if assignees is not None:
            body["assignee_ids"] = assignees
        milestone = _opt_int(args, "milestone_id", lo=1)
        if milestone is not None:
            body["milestone_id"] = milestone
        due = _opt_str(args, "due_date", max_len=10)
        if due is not None:
            body["due_date"] = due
        if args.get("confidential") is not None:
            body["confidential"] = _bool_arg(args, "confidential", False)
        data = _as_dict(self._call("POST", _project_path(args, "/issues"), json_body=body))
        return {"issue": _summarize_issue(data)}

    def _tool_update_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        iid = _int_arg(args, "issue_iid", None, lo=1)
        body: dict[str, Any] = {}
        title = _opt_str(args, "title", max_len=255)
        if title is not None:
            body["title"] = title
        description = _opt_str(args, "description", max_len=65536)
        if description is not None:
            body["description"] = description
        labels = _opt_str(args, "labels", max_len=500)
        if labels is not None:
            body["labels"] = labels
        assignees = _int_list_arg(args, "assignee_ids")
        if assignees is not None:
            body["assignee_ids"] = assignees
        milestone = _opt_int(args, "milestone_id", lo=1)
        if milestone is not None:
            body["milestone_id"] = milestone
        due = _opt_str(args, "due_date", max_len=10)
        if due is not None:
            body["due_date"] = due
        if args.get("confidential") is not None:
            body["confidential"] = _bool_arg(args, "confidential", False)
        state_event = _opt_enum(args, "state_event", _ISSUE_EVENTS)
        if state_event is not None:
            body["state_event"] = state_event
        if not body:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one field to update.")
        data = _as_dict(self._call("PUT", _project_path(args, f"/issues/{iid}"), json_body=body))
        return {"issue": _summarize_issue(data)}

    def _tool_close_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        iid = _int_arg(args, "issue_iid", None, lo=1)
        data = _as_dict(
            self._call(
                "PUT",
                _project_path(args, f"/issues/{iid}"),
                json_body={"state_event": "close"},
            )
        )
        return {"issue": _summarize_issue(data)}

    # --- merge requests -----------------------------------------------

    def _tool_list_merge_requests(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {
            "state": _enum_arg(args, "state", _MR_STATES, "opened"),
            **_page_params(args),
        }
        for key in ("source_branch", "target_branch", "labels"):
            value = _opt_str(args, key, max_len=500)
            if value is not None:
                params[key] = value
        order_by = _opt_enum(args, "order_by", _MR_ORDER)
        if order_by is not None:
            params["order_by"] = order_by
        sort = _opt_enum(args, "sort", _SORT)
        if sort is not None:
            params["sort"] = sort
        data, headers = self._call(
            "GET",
            _project_path(args, "/merge_requests"),
            params=params,
            with_headers=True,
        )
        result = {
            "items": [_summarize_merge_request(item) for item in _as_list(data)],
            "count": len(_as_list(data)),
        }
        meta = _page_meta(headers)
        if meta:
            result["pagination"] = meta
        return result

    def _tool_get_merge_request(self, args: dict[str, Any]) -> dict[str, Any]:
        iid = _int_arg(args, "merge_request_iid", None, lo=1)
        data = _as_dict(self._call("GET", _project_path(args, f"/merge_requests/{iid}")))
        return {"merge_request": _summarize_merge_request(data)}

    def _tool_create_merge_request(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "source_branch": _req_str(args, "source_branch", max_len=255),
            "target_branch": _req_str(args, "target_branch", max_len=255),
            "title": _req_str(args, "title", max_len=255),
        }
        description = _opt_str(args, "description", max_len=65536)
        if description is not None:
            body["description"] = description
        labels = _opt_str(args, "labels", max_len=500)
        if labels is not None:
            body["labels"] = labels
        assignee = _opt_int(args, "assignee_id", lo=1)
        if assignee is not None:
            body["assignee_id"] = assignee
        milestone = _opt_int(args, "milestone_id", lo=1)
        if milestone is not None:
            body["milestone_id"] = milestone
        for key in ("remove_source_branch", "squash"):
            if args.get(key) is not None:
                body[key] = _bool_arg(args, key, False)
        data = _as_dict(
            self._call("POST", _project_path(args, "/merge_requests"), json_body=body)
        )
        return {"merge_request": _summarize_merge_request(data)}

    def _tool_update_merge_request(self, args: dict[str, Any]) -> dict[str, Any]:
        iid = _int_arg(args, "merge_request_iid", None, lo=1)
        body: dict[str, Any] = {}
        for key in ("title", "description", "target_branch", "labels"):
            value = _opt_str(args, key, max_len=65536)
            if value is not None:
                body[key] = value
        assignee = _opt_int(args, "assignee_id", lo=1)
        if assignee is not None:
            body["assignee_id"] = assignee
        state_event = _opt_enum(args, "state_event", _MR_EVENTS)
        if state_event is not None:
            body["state_event"] = state_event
        for key in ("remove_source_branch", "squash"):
            if args.get(key) is not None:
                body[key] = _bool_arg(args, key, False)
        if not body:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one field to update.")
        data = _as_dict(
            self._call("PUT", _project_path(args, f"/merge_requests/{iid}"), json_body=body)
        )
        return {"merge_request": _summarize_merge_request(data)}

    def _tool_merge_merge_request(self, args: dict[str, Any]) -> dict[str, Any]:
        iid = _int_arg(args, "merge_request_iid", None, lo=1)
        body: dict[str, Any] = {}
        for key in ("merge_commit_message", "squash_commit_message", "sha"):
            value = _opt_str(args, key, max_len=2000)
            if value is not None:
                body[key] = value
        for key in ("squash", "should_remove_source_branch"):
            if args.get(key) is not None:
                body[key] = _bool_arg(args, key, False)
        data = _as_dict(
            self._call(
                "PUT", _project_path(args, f"/merge_requests/{iid}/merge"), json_body=body
            )
        )
        return {
            "state": data.get("state"),
            "merge_commit_sha": data.get("merge_commit_sha"),
            "squash_commit_sha": data.get("squash_commit_sha"),
            "sha": data.get("sha"),
        }

    # --- branches -----------------------------------------------------

    def _tool_list_branches(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = _page_params(args)
        search = _opt_str(args, "search", max_len=255)
        if search is not None:
            params["search"] = search
        data, headers = self._call(
            "GET",
            _project_path(args, "/repository/branches"),
            params=params,
            with_headers=True,
        )
        result = {
            "items": [_summarize_branch(item) for item in _as_list(data)],
            "count": len(_as_list(data)),
        }
        meta = _page_meta(headers)
        if meta:
            result["pagination"] = meta
        return result

    def _tool_create_branch(self, args: dict[str, Any]) -> dict[str, Any]:
        body = {
            "branch": _req_str(args, "branch", max_len=255),
            "ref": _req_str(args, "ref", max_len=255),
        }
        data = _as_dict(
            self._call("POST", _project_path(args, "/repository/branches"), json_body=body)
        )
        return {"branch": _summarize_branch(data)}

    # --- pipelines ----------------------------------------------------

    def _tool_list_pipelines(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = _page_params(args)
        ref = _opt_str(args, "ref", max_len=255)
        if ref is not None:
            params["ref"] = ref
        status = _opt_enum(args, "status", _PIPELINE_STATUSES)
        if status is not None:
            params["status"] = status
        order_by = _opt_enum(args, "order_by", _PIPELINE_ORDER)
        if order_by is not None:
            params["order_by"] = order_by
        sort = _opt_enum(args, "sort", _SORT)
        if sort is not None:
            params["sort"] = sort
        data, headers = self._call(
            "GET", _project_path(args, "/pipelines"), params=params, with_headers=True
        )
        result = {
            "items": [_summarize_pipeline(item) for item in _as_list(data)],
            "count": len(_as_list(data)),
        }
        meta = _page_meta(headers)
        if meta:
            result["pagination"] = meta
        return result

    def _tool_get_pipeline(self, args: dict[str, Any]) -> dict[str, Any]:
        pipeline_id = _int_arg(args, "pipeline_id", None, lo=1)
        data = _as_dict(self._call("GET", _project_path(args, f"/pipelines/{pipeline_id}")))
        return {"pipeline": _summarize_pipeline(data)}

    def _tool_list_pipeline_jobs(self, args: dict[str, Any]) -> dict[str, Any]:
        pipeline_id = _int_arg(args, "pipeline_id", None, lo=1)
        params: dict[str, Any] = _page_params(args)
        scope = _opt_enum(args, "scope", _JOB_STATUSES)
        if scope is not None:
            params["scope[]"] = scope
        data, headers = self._call(
            "GET",
            _project_path(args, f"/pipelines/{pipeline_id}/jobs"),
            params=params,
            with_headers=True,
        )
        result = {
            "items": [_summarize_job(item) for item in _as_list(data)],
            "count": len(_as_list(data)),
        }
        meta = _page_meta(headers)
        if meta:
            result["pagination"] = meta
        return result

    def _tool_retry_pipeline_job(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = _int_arg(args, "job_id", None, lo=1)
        data = _as_dict(self._call("POST", _project_path(args, f"/jobs/{job_id}/retry")))
        return {"job": _summarize_job(data)}

    # --- repository files ---------------------------------------------

    def _tool_get_file(self, args: dict[str, Any]) -> dict[str, Any]:
        path = _segment(_req_str(args, "file_path", max_len=1024), "file_path")
        ref = _req_str(args, "ref", max_len=255)
        data = _as_dict(
            self._call(
                "GET",
                _project_path(args, f"/repository/files/{path}"),
                params={"ref": ref},
            )
        )
        size = data.get("size")
        oversized = (
            isinstance(size, int)
            and not isinstance(size, bool)
            and size > MAX_FILE_CHARS
        )
        # Do not base64-decode a file we already know is too large: that would
        # allocate the whole payload only to throw it away.
        decoded = (
            None
            if oversized
            else _decode_file_content(data.get("content"), data.get("encoding"))
        )
        result: dict[str, Any] = {
            "file_name": data.get("file_name"),
            "file_path": data.get("file_path"),
            "ref": data.get("ref"),
            "size": size,
            "encoding": data.get("encoding"),
            "content_sha256": data.get("content_sha256"),
            "blob_id": data.get("blob_id"),
            "last_commit_id": data.get("last_commit_id"),
            "content": decoded,
        }
        if oversized:
            result["truncated"] = True
            result["content_omitted"] = True
            result["hint"] = "File exceeds the inline content cap; fetch it via Git."
        elif decoded is not None and len(decoded) > MAX_FILE_CHARS:
            result["content"] = decoded[:MAX_FILE_CHARS]
            result["truncated"] = True
        return result

    def _tool_create_or_update_file(self, args: dict[str, Any]) -> dict[str, Any]:
        path = _segment(_req_str(args, "file_path", max_len=1024), "file_path")
        body: dict[str, Any] = {
            "branch": _req_str(args, "branch", max_len=255),
            "content": _req_str(args, "content", max_len=1_000_000),
            "commit_message": _req_str(args, "commit_message", max_len=500),
        }
        update = _bool_arg(args, "update", False)
        method = "PUT" if update else "POST"
        data = _as_dict(
            self._call(method, _project_path(args, f"/repository/files/{path}"), json_body=body)
        )
        return {
            "file_path": data.get("file_path") or data.get("path"),
            "branch": data.get("branch") or body["branch"],
            "action": "updated" if update else "created",
        }

    def _tool_delete_file(self, args: dict[str, Any]) -> dict[str, Any]:
        path = _segment(_req_str(args, "file_path", max_len=1024), "file_path")
        params = {
            "branch": _req_str(args, "branch", max_len=255),
            "commit_message": _req_str(args, "commit_message", max_len=500),
        }
        self._call(
            "DELETE",
            _project_path(args, f"/repository/files/{path}"),
            params=params,
            allow_empty=True,
        )
        return {"deleted": True, "file_path": path, "branch": params["branch"]}

    # --- search -------------------------------------------------------

    def _tool_search(self, args: dict[str, Any]) -> dict[str, Any]:
        scope = _enum_arg(args, "scope", _SEARCH_SCOPES)
        search = _req_str(args, "search", max_len=500)
        project = _opt_str(args, "project", max_len=255)
        if project is not None and scope == "projects":
            raise _Fail(
                _INVALID_ARGUMENTS,
                "scope 'projects' is only available on the global search endpoint; "
                "omit 'project' for a project search.",
            )
        params: dict[str, Any] = {"scope": scope, "search": search, **_page_params(args)}
        path = _project_path(args, "/search") if project is not None else "/search"
        data, headers = self._call("GET", path, params=params, with_headers=True)
        result = {
            "scope": scope,
            "items": _as_list(data),
            "count": len(_as_list(data)),
        }
        meta = _page_meta(headers)
        if meta:
            result["pagination"] = meta
        return result


__all__ = ["BASE_URL_ENV", "CORE_API_KEY", "GitLabPlugin"]
