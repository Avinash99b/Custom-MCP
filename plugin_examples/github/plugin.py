"""GitHub connector plugin (personal access token auth).

The host loads this module as the isolated package ``mcp_plugin_github`` and
resolves ``GitHubPlugin`` from the manifest entry ``plugin:GitHubPlugin``. It
advertises only ``api_key`` auth: the owner supplies a GitHub personal access
token or fine-grained token, the core stores it at ``core.api_key`` and this
plugin sends it as ``Authorization: Bearer <token>`` to the GitHub REST API
(``https://api.github.com`` by default).

Design notes
------------
* Every upstream HTTP call funnels through :func:`_request` so tests can
  monkeypatch exactly one symbol, and every call has a finite timeout.
* Path segments (owner, repo, refs, numbers, file paths) are validated and
  quoted with :func:`urllib.parse.quote` so an argument cannot reshape the URL.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool` turns
  them into ``ToolResult.failure``. No credential is ever put in a result, log
  line, description, schema or storage value.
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

#: Environment override for the API root (read at call time; used by tests).
BASE_URL_ENV = "CUSTOM_MCP_GITHUB_BASE_URL"
DEFAULT_BASE_URL = "https://api.github.com"

#: Required GitHub REST API headers.
API_VERSION = "2022-11-28"
ACCEPT = "application/vnd.github+json"
USER_AGENT = "custom-mcp-github-plugin/1.0"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: Output bounds.
MAX_ERROR_CHARS = 300
MAX_OUTPUT_CHARS = 150_000
MAX_CONTENT_CHARS = 200_000
MAX_COMMIT_FILES = 300

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

_PAGE_MAX = 100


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
    """Return the GitHub API root without a trailing slash (env overridable)."""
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


def _auth_headers(token: str) -> dict[str, str]:
    """Build the authenticated GitHub request headers."""
    if "\r" in token or "\n" in token:
        raise _Fail(_AUTH_EXPIRED, "The stored GitHub token is invalid.")
    return {
        "Authorization": f"Bearer {token}",
        "Accept": ACCEPT,
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }


def _decode_payload(response: Any) -> Any:
    """Return a decoded JSON body, or ``None`` when missing/malformed."""
    try:
        return response.json()
    except ValueError:
        return None


def _clip(text: str, limit: int = MAX_ERROR_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _upstream_message(payload: Any) -> str:
    """Pull a short, safe human message out of a GitHub error body."""
    if not isinstance(payload, dict):
        return ""
    message = payload.get("message")
    if isinstance(message, str) and message:
        return _clip(message)
    return ""


def _is_rate_limited(code: int, headers: Any, payload: Any) -> bool:
    """Whether a 403/429 is GitHub throttling rather than an auth failure."""
    if code == 429:
        return True
    if code != 403:
        return False
    if headers is not None:
        try:
            remaining = headers.get("x-ratelimit-remaining")
            retry_after = headers.get("Retry-After") or headers.get("retry-after")
        except Exception:
            remaining = retry_after = None
        if remaining == "0" or retry_after:
            return True
    message = _upstream_message(payload).lower()
    return "rate limit" in message or "secondary rate" in message


def _raise_for_status(code: int, payload: Any, headers: Any = None) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if _is_rate_limited(code, headers, payload):
        raise _Fail(_RATE_LIMITED, "The GitHub API rate limit was hit.", True)
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "GitHub rejected the token, or the token lacks the required scope.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested GitHub resource was not found.")
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The GitHub API is unavailable.", True)
    detail = _upstream_message(payload)
    suffix = f": {detail}" if detail else ""
    raise _Fail(_UPSTREAM_ERROR, f"GitHub returned status {code}{suffix}")


def _bound(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep one tool result bounded so list endpoints cannot flood the caller."""
    text = json.dumps(payload, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Narrow the request or use a smaller per_page.",
    }


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 1000) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    if "\r" in value or "\n" in value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must not contain line breaks.")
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
    if "\r" in value or "\n" in value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must not contain line breaks.")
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


def _opt_int(
    args: dict[str, Any], key: str, *, lo: int = 1, hi: int = 1_000_000_000
) -> int | None:
    if args.get(key) is None:
        return None
    return _int_arg(args, key, None, lo=lo, hi=hi)


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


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


def _str_list(args: dict[str, Any], key: str, *, max_items: int = 50) -> list[str] | None:
    value = args.get(key)
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or not value
        or len(value) > max_items
        or not all(isinstance(item, str) and item for item in value)
    ):
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a non-empty list of up to {max_items} strings.",
        )
    return list(value)


def _obj_arg(args: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a JSON object.")
    return value


def _segment(value: str, what: str) -> str:
    """Quote one URL path segment and reject header-breaking characters."""
    if "\r" in value or "\n" in value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{what}' must not contain line breaks.")
    return quote(value, safe="")


def _owner_repo(args: dict[str, Any]) -> tuple[str, str]:
    owner = _segment(_req_str(args, "owner", max_len=100), "owner")
    repo = _segment(_req_str(args, "repo", max_len=100), "repo")
    return owner, repo


def _repo_path(args: dict[str, Any]) -> str:
    owner, repo = _owner_repo(args)
    return f"/repos/{owner}/{repo}"


def _number_arg(args: dict[str, Any], key: str) -> int:
    return _int_arg(args, key, None, lo=1)


def _file_path(args: dict[str, Any]) -> str:
    """Quote each segment of a repository file path, preserving ``/``."""
    path = _req_str(args, "path", max_len=1024)
    segments = [segment for segment in path.strip("/").split("/") if segment]
    if not segments:
        raise _Fail(_INVALID_ARGUMENTS, "'path' must name a file or directory.")
    return "/".join(_segment(segment, "path") for segment in segments)


def _page_params(args: dict[str, Any], default_per_page: int = 30) -> dict[str, Any]:
    return {
        "page": _int_arg(args, "page", 1, lo=1, hi=1_000_000),
        "per_page": _int_arg(args, "per_page", default_per_page, lo=1, hi=_PAGE_MAX),
    }


def _as_dict(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _Fail(_UPSTREAM_UNAVAILABLE, "GitHub returned an unexpected response.", True)
    return data


# --------------------------------------------------------------------------
# Result summarizers (bounded, JSON-serializable, secret-free)
# --------------------------------------------------------------------------


def _login(value: Any) -> str | None:
    if isinstance(value, dict):
        login = value.get("login")
        return login if isinstance(login, str) else None
    return None


def _summarize_user(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "login": data.get("login"),
        "id": data.get("id"),
        "name": data.get("name"),
        "email": data.get("email"),
        "type": data.get("type"),
        "company": data.get("company"),
        "location": data.get("location"),
        "public_repos": data.get("public_repos"),
        "followers": data.get("followers"),
        "following": data.get("following"),
        "html_url": data.get("html_url"),
        "created_at": data.get("created_at"),
    }


def _summarize_repo(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    owner = data.get("owner")
    topics = data.get("topics")
    return {
        "id": data.get("id"),
        "name": data.get("name"),
        "full_name": data.get("full_name"),
        "owner": _login(owner),
        "private": data.get("private"),
        "description": data.get("description"),
        "html_url": data.get("html_url"),
        "fork": data.get("fork"),
        "default_branch": data.get("default_branch"),
        "language": data.get("language"),
        "stargazers_count": data.get("stargazers_count"),
        "forks_count": data.get("forks_count"),
        "open_issues_count": data.get("open_issues_count"),
        "topics": topics if isinstance(topics, list) else [],
        "visibility": data.get("visibility"),
        "archived": data.get("archived"),
        "pushed_at": data.get("pushed_at"),
        "updated_at": data.get("updated_at"),
    }


def _label_names(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        item["name"]
        for item in value
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    ]


def _assignee_logins(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [login for item in value if (login := _login(item)) is not None]


def _summarize_issue(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "number": data.get("number"),
        "state": data.get("state"),
        "title": data.get("title"),
        "body": data.get("body"),
        "user": _login(data.get("user")),
        "labels": _label_names(data.get("labels")),
        "assignees": _assignee_logins(data.get("assignees")),
        "comments": data.get("comments"),
        "html_url": data.get("html_url"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "closed_at": data.get("closed_at"),
        "is_pull_request": isinstance(data.get("pull_request"), dict),
    }


def _summarize_comment(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "body": data.get("body"),
        "user": _login(data.get("user")),
        "html_url": data.get("html_url"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
    }


def _ref_summary(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"ref": None, "sha": None}
    return {"ref": value.get("ref"), "sha": value.get("sha")}


def _summarize_pull(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "number": data.get("number"),
        "state": data.get("state"),
        "title": data.get("title"),
        "body": data.get("body"),
        "user": _login(data.get("user")),
        "head": _ref_summary(data.get("head")),
        "base": _ref_summary(data.get("base")),
        "draft": data.get("draft"),
        "merged": data.get("merged"),
        "mergeable": data.get("mergeable"),
        "merged_at": data.get("merged_at"),
        "html_url": data.get("html_url"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
    }


def _summarize_branch(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    commit = data.get("commit")
    return {
        "name": data.get("name"),
        "protected": data.get("protected"),
        "commit": {
            "sha": commit.get("sha") if isinstance(commit, dict) else None,
            "url": commit.get("url") if isinstance(commit, dict) else None,
        },
    }


def _summarize_commit_item(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    commit = data.get("commit")
    commit = commit if isinstance(commit, dict) else {}
    author = commit.get("author")
    author = author if isinstance(author, dict) else {}
    return {
        "sha": data.get("sha"),
        "message": commit.get("message"),
        "author_name": author.get("name"),
        "author_date": author.get("date"),
        "author_login": _login(data.get("author")),
        "html_url": data.get("html_url"),
    }


def _summarize_commit_detail(data: Any) -> dict[str, Any]:
    summary = _summarize_commit_item(data)
    if not isinstance(data, dict):
        return summary
    stats = data.get("stats")
    summary["stats"] = stats if isinstance(stats, dict) else None
    files = data.get("files")
    if isinstance(files, list):
        summary["files"] = [
            {
                "filename": item.get("filename"),
                "status": item.get("status"),
                "additions": item.get("additions"),
                "deletions": item.get("deletions"),
                "changes": item.get("changes"),
            }
            for item in files[:MAX_COMMIT_FILES]
            if isinstance(item, dict)
        ]
        summary["files_truncated"] = len(files) > MAX_COMMIT_FILES
    else:
        summary["files"] = []
        summary["files_truncated"] = False
    return summary


def _summarize_code_item(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    repo = data.get("repository")
    return {
        "name": data.get("name"),
        "path": data.get("path"),
        "sha": data.get("sha"),
        "html_url": data.get("html_url"),
        "repository": repo.get("full_name") if isinstance(repo, dict) else None,
    }


def _summarize_workflow_run(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "name": data.get("name"),
        "workflow_id": data.get("workflow_id"),
        "run_number": data.get("run_number"),
        "event": data.get("event"),
        "status": data.get("status"),
        "conclusion": data.get("conclusion"),
        "head_branch": data.get("head_branch"),
        "head_sha": data.get("head_sha"),
        "html_url": data.get("html_url"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
    }


def _summarize_release(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id"),
        "tag_name": data.get("tag_name"),
        "name": data.get("name"),
        "body": data.get("body"),
        "draft": data.get("draft"),
        "prerelease": data.get("prerelease"),
        "target_commitish": data.get("target_commitish"),
        "html_url": data.get("html_url"),
        "published_at": data.get("published_at"),
        "created_at": data.get("created_at"),
    }


def _summarize_notification(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    subject = data.get("subject")
    subject = subject if isinstance(subject, dict) else {}
    repo = data.get("repository")
    return {
        "id": data.get("id"),
        "unread": data.get("unread"),
        "reason": data.get("reason"),
        "updated_at": data.get("updated_at"),
        "subject": {
            "title": subject.get("title"),
            "type": subject.get("type"),
            "url": subject.get("url"),
        },
        "repository": repo.get("full_name") if isinstance(repo, dict) else None,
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


def _e(desc: str, values: tuple[str, ...], **extra: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc, **extra}


def _owner_prop() -> dict[str, Any]:
    return _s("Repository owner (user or organization login).", minLength=1, maxLength=100)


def _repo_prop() -> dict[str, Any]:
    return _s("Repository name.", minLength=1, maxLength=100)


def _number_prop(desc: str) -> dict[str, Any]:
    return _i(desc, minimum=1)


def _page_props(default_per_page: int = 30) -> dict[str, Any]:
    return {
        "page": _i("Page number (1-based).", minimum=1, default=1),
        "per_page": _i(
            f"Items per page (1-{_PAGE_MAX}, default {default_per_page}).",
            minimum=1,
            maximum=_PAGE_MAX,
            default=default_per_page,
        ),
    }


def _repo_props() -> dict[str, Any]:
    return {"owner": _owner_prop(), "repo": _repo_prop()}


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "get_authenticated_user",
        "Return the GitHub user that owns the stored token (login, id, name, email, "
        "profile and repo/follower counts). Never returns the token.",
        dict,
    ),
    _Tool(
        "list_repositories",
        "List repositories the authenticated user can access. Filter by visibility "
        "(all/public/private) and type (all/owner/member); newest activity first.",
        lambda: {
            "visibility": _e("Repository visibility filter.", ("all", "public", "private")),
            "type": _e("Relationship to the user.", ("all", "owner", "member")),
            "sort": _e(
                "Sort key.", ("updated", "pushed", "full_name", "created")
            ),
            "direction": _e("Sort direction.", ("asc", "desc")),
            **_page_props(),
        },
    ),
    _Tool(
        "get_repository",
        "Get one repository's metadata (default branch, language, stars, forks, open "
        "issue count, topics, visibility, timestamps).",
        _repo_props,
        ("owner", "repo"),
    ),
    _Tool(
        "list_issues",
        "List issues in a repository (open/closed/all). Includes pull requests unless "
        "filtered; filter by comma-separated labels and sort by created/updated/comments.",
        lambda: {
            **_repo_props(),
            "state": _e("Issue state filter.", ("open", "closed", "all")),
            "labels": _s("Comma-separated label names, e.g. 'bug,help wanted'."),
            "sort": _e("Sort key.", ("created", "updated", "comments")),
            "direction": _e("Sort direction.", ("asc", "desc")),
            **_page_props(),
        },
        ("owner", "repo"),
    ),
    _Tool(
        "get_issue",
        "Get one issue by number (title, body, state, author, labels, assignees, counts).",
        lambda: {
            **_repo_props(),
            "issue_number": _number_prop("Issue number (not the database id)."),
        },
        ("owner", "repo", "issue_number"),
    ),
    _Tool(
        "create_issue",
        "Create a new issue. Provide a title; optionally a body, labels, assignees and a "
        "milestone number. This writes to GitHub.",
        lambda: {
            **_repo_props(),
            "title": _s("Issue title.", minLength=1, maxLength=500),
            "body": _s("Issue body in GitHub-flavored Markdown."),
            "labels": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 50,
                "description": "Label names to apply.",
            },
            "assignees": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 10,
                "description": "GitHub logins to assign.",
            },
            "milestone": _i("Milestone number.", minimum=1),
        },
        ("owner", "repo", "title"),
    ),
    _Tool(
        "update_issue",
        "Update an issue's state (open/closed), title, body, labels or assignees. Only "
        "the fields you supply change.",
        lambda: {
            **_repo_props(),
            "issue_number": _number_prop("Issue number (not the database id)."),
            "state": _e("New state.", ("open", "closed")),
            "title": _s("New title.", minLength=1, maxLength=500),
            "body": _s("New body in GitHub-flavored Markdown."),
            "labels": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 50,
                "description": "Replacement label names.",
            },
            "assignees": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 10,
                "description": "Replacement assignee logins.",
            },
        },
        ("owner", "repo", "issue_number"),
    ),
    _Tool(
        "add_issue_comment",
        "Add a comment to an issue or pull request. The body is GitHub-flavored Markdown.",
        lambda: {
            **_repo_props(),
            "issue_number": _number_prop("Issue or pull request number."),
            "body": _s("Comment body.", minLength=1, maxLength=65536),
        },
        ("owner", "repo", "issue_number", "body"),
    ),
    _Tool(
        "list_issue_comments",
        "List comments on an issue or pull request, oldest first.",
        lambda: {
            **_repo_props(),
            "issue_number": _number_prop("Issue or pull request number."),
            **_page_props(),
        },
        ("owner", "repo", "issue_number"),
    ),
    _Tool(
        "list_pull_requests",
        "List pull requests in a repository. Filter by state, head, base and sort key; "
        "returns branch names, merge state and links.",
        lambda: {
            **_repo_props(),
            "state": _e("Pull request state filter.", ("open", "closed", "all")),
            "head": _s("Filter by head as 'user:branch'."),
            "base": _s("Filter by base branch name."),
            "sort": _e(
                "Sort key.", ("created", "updated", "popularity", "long-running")
            ),
            "direction": _e("Sort direction.", ("asc", "desc")),
            **_page_props(),
        },
        ("owner", "repo"),
    ),
    _Tool(
        "get_pull_request",
        "Get one pull request by number (state, branches, mergeability, draft flag, "
        "body and timestamps).",
        lambda: {
            **_repo_props(),
            "pull_number": _number_prop("Pull request number."),
        },
        ("owner", "repo", "pull_number"),
    ),
    _Tool(
        "create_pull_request",
        "Open a pull request from head into base. Title, head and base are required; "
        "optionally supply a body and open it as a draft.",
        lambda: {
            **_repo_props(),
            "title": _s("Pull request title.", minLength=1, maxLength=500),
            "head": _s("Source branch or 'user:branch'.", minLength=1),
            "base": _s("Target branch name.", minLength=1),
            "body": _s("Pull request body in GitHub-flavored Markdown."),
            "draft": _b("Open as a draft."),
            "maintainer_can_modify": _b("Allow maintainers to push to the head branch."),
        },
        ("owner", "repo", "title", "head", "base"),
    ),
    _Tool(
        "merge_pull_request",
        "DESTRUCTIVE: merge a pull request into its base branch immediately. Choose "
        "merge/squash/rebase; optionally pin the head commit with sha. Cannot be undone.",
        lambda: {
            **_repo_props(),
            "pull_number": _number_prop("Pull request number."),
            "commit_title": _s("Title for the merge commit."),
            "commit_message": _s("Message for the merge commit."),
            "sha": _s("Head commit sha that must match before merging."),
            "merge_method": _e(
                "Merge strategy (default merge).", ("merge", "squash", "rebase")
            ),
        },
        ("owner", "repo", "pull_number"),
    ),
    _Tool(
        "list_branches",
        "List repository branches with their head commit sha and protection status.",
        lambda: {
            **_repo_props(),
            "protected": _b("Only return protected (true) or unprotected (false) branches."),
            **_page_props(),
        },
        ("owner", "repo"),
    ),
    _Tool(
        "get_file_contents",
        "Get a file's decoded UTF-8 contents plus its blob sha, or list a directory's "
        "entries. Supply ref (branch, tag or commit) to read another revision.",
        lambda: {
            **_repo_props(),
            "path": _s("File or directory path, e.g. 'src/app.py'.", minLength=1),
            "ref": _s("Branch, tag or commit sha (default: the default branch)."),
        },
        ("owner", "repo", "path"),
    ),
    _Tool(
        "create_or_update_file",
        "Create or update a file. Content is base64-encoded automatically. To update an "
        "existing file you must pass its current sha (from get_file_contents); omit sha "
        "to create a new file. This writes a commit to GitHub.",
        lambda: {
            **_repo_props(),
            "path": _s("File path, e.g. 'docs/readme.md'.", minLength=1),
            "message": _s("Commit message.", minLength=1, maxLength=500),
            "content": _s("New UTF-8 file content.", maxLength=1_000_000),
            "sha": _s("Current blob sha; required when updating an existing file."),
            "branch": _s("Branch to commit to (default: the default branch)."),
        },
        ("owner", "repo", "path", "message", "content"),
    ),
    _Tool(
        "delete_file",
        "DESTRUCTIVE: delete a file by committing its removal. Requires the current blob "
        "sha (from get_file_contents). Cannot be undone without restoring the commit.",
        lambda: {
            **_repo_props(),
            "path": _s("File path to delete.", minLength=1),
            "message": _s("Commit message.", minLength=1, maxLength=500),
            "sha": _s("Current blob sha of the file.", minLength=1),
            "branch": _s("Branch to commit to (default: the default branch)."),
        },
        ("owner", "repo", "path", "message", "sha"),
    ),
    _Tool(
        "list_commits",
        "List commits on a branch/ref, optionally for a path, author, and a since/until "
        "window. Returns sha, message, author and link.",
        lambda: {
            **_repo_props(),
            "sha": _s("Branch name or commit sha to start from (default: default branch)."),
            "path": _s("Only commits touching this file/directory."),
            "author": _s("GitHub login or email to filter by."),
            "since": _s("ISO 8601 timestamp; only commits after it."),
            "until": _s("ISO 8601 timestamp; only commits before it."),
            **_page_props(),
        },
        ("owner", "repo"),
    ),
    _Tool(
        "get_commit",
        "Get one commit by sha or ref: message, author, stats and changed files (capped "
        f"at {MAX_COMMIT_FILES}).",
        lambda: {
            **_repo_props(),
            "ref": _s("Commit sha or branch/tag name.", minLength=1),
        },
        ("owner", "repo", "ref"),
    ),
    _Tool(
        "search_repositories",
        "Search GitHub repositories by query (e.g. 'language:python stars:>1000'). Sort "
        "by stars/forks/updated or best match.",
        lambda: {
            "q": _s("GitHub repository search query.", minLength=1, maxLength=1000),
            "sort": _e(
                "Sort key.", ("stars", "forks", "help-wanted-issues", "updated")
            ),
            "order": _e("Sort order.", ("asc", "desc")),
            **_page_props(),
        },
        ("q",),
    ),
    _Tool(
        "search_code",
        "Search code across GitHub. Use qualifiers such as 'repo:owner/name', "
        "'language:python' or 'path:src'. Returns matching files and shas.",
        lambda: {
            "q": _s("GitHub code search query.", minLength=1, maxLength=1000),
            "sort": _e("Sort key.", ("indexed",)),
            "order": _e("Sort order.", ("asc", "desc")),
            **_page_props(),
        },
        ("q",),
    ),
    _Tool(
        "search_issues",
        "Search issues and pull requests across GitHub (e.g. 'repo:owner/name is:open "
        "label:bug').",
        lambda: {
            "q": _s("GitHub issue search query.", minLength=1, maxLength=1000),
            "sort": _e(
                "Sort key.", ("comments", "reactions", "created", "updated")
            ),
            "order": _e("Sort order.", ("asc", "desc")),
            **_page_props(),
        },
        ("q",),
    ),
    _Tool(
        "list_workflow_runs",
        "List GitHub Actions workflow runs for a repository, optionally filtered by "
        "branch, status and event. Newest first.",
        lambda: {
            **_repo_props(),
            "branch": _s("Branch name to filter by."),
            "status": _e(
                "Run status filter.",
                (
                    "completed",
                    "action_required",
                    "cancelled",
                    "failure",
                    "neutral",
                    "skipped",
                    "stale",
                    "success",
                    "timed_out",
                    "in_progress",
                    "queued",
                    "requested",
                    "waiting",
                    "pending",
                ),
            ),
            "event": _s("Triggering event, e.g. 'push' or 'pull_request'."),
            **_page_props(),
        },
        ("owner", "repo"),
    ),
    _Tool(
        "dispatch_workflow",
        "Trigger a workflow_dispatch run for a workflow id or file name on a ref. "
        "Optionally pass workflow inputs. This starts a real Actions run.",
        lambda: {
            **_repo_props(),
            "workflow_id": _s(
                "Workflow numeric id or file name, e.g. 'ci.yml'.", minLength=1
            ),
            "ref": _s("Git ref (branch or tag) to run on.", minLength=1),
            "inputs": {
                "type": "object",
                "description": "Workflow input values keyed by input name.",
                "additionalProperties": {"type": "string"},
            },
        },
        ("owner", "repo", "workflow_id", "ref"),
    ),
    _Tool(
        "list_releases",
        "List repository releases (tag, name, draft/prerelease flags, publish time).",
        lambda: {
            **_repo_props(),
            **_page_props(),
        },
        ("owner", "repo"),
    ),
    _Tool(
        "create_release",
        "Create a release for a tag. tag_name is required; optionally name, body, draft, "
        "prerelease, target commitish and auto-generated notes.",
        lambda: {
            **_repo_props(),
            "tag_name": _s("Tag name for the release.", minLength=1),
            "name": _s("Release title."),
            "body": _s("Release notes in GitHub-flavored Markdown."),
            "draft": _b("Create as a draft release."),
            "prerelease": _b("Mark as a prerelease."),
            "target_commitish": _s("Branch or commit sha the tag should point at."),
            "generate_release_notes": _b("Auto-generate release notes."),
        },
        ("owner", "repo", "tag_name"),
    ),
    _Tool(
        "list_notifications",
        "List notifications for the authenticated user. Use all=true to include read "
        "notifications, or participating=true for mentions and assignments only.",
        lambda: {
            "all": _b("Include already-read notifications (default false)."),
            "participating": _b("Only notifications the user participates in."),
            **_page_props(default_per_page=50),
        },
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class GitHubPlugin(MCPPlugin):
    """GitHub REST connector backed by one stored personal access token."""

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
            return ConnectResult(status=Status.NOT_CONNECTED, message="No GitHub token.")
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored GitHub token.",
            Status.AUTH_EXPIRED: "GitHub rejected the stored token.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "GitHub is unavailable.")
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
            return ToolResult.success(_bound(handler(args)))
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)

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
            raise _Fail(_AUTH_EXPIRED, "No GitHub token is stored. Connect the plugin.")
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
        if code == 403 and _is_rate_limited(
            code, getattr(response, "headers", None), None
        ):
            # Throttled is transient, not a bad credential.
            return Status.ERROR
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
            raise _Fail(_UPSTREAM_UNAVAILABLE, "The GitHub API is unavailable.", True) from exc
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code, payload, getattr(response, "headers", None))
        if payload is None:
            if allow_empty:
                return {}
            raise _Fail(_UPSTREAM_UNAVAILABLE, "GitHub returned an invalid response.", True)
        return payload

    # --- user / repositories -----------------------------------------

    def _tool_get_authenticated_user(self, args: dict[str, Any]) -> dict[str, Any]:
        data = _as_dict(self._call("GET", "/user"))
        return {"user": _summarize_user(data)}

    def _tool_list_repositories(self, args: dict[str, Any]) -> dict[str, Any]:
        params = {
            "visibility": _enum_arg(args, "visibility", ("all", "public", "private"), "all"),
            "type": _enum_arg(args, "type", ("all", "owner", "member"), "all"),
            "sort": _enum_arg(
                args, "sort", ("updated", "pushed", "full_name", "created"), "updated"
            ),
            "direction": _enum_arg(args, "direction", ("asc", "desc"), "desc"),
            **_page_params(args),
        }
        data = self._call("GET", "/user/repos", params=params)
        items = data if isinstance(data, list) else []
        return {"items": [_summarize_repo(item) for item in items], "count": len(items)}

    def _tool_get_repository(self, args: dict[str, Any]) -> dict[str, Any]:
        data = _as_dict(self._call("GET", _repo_path(args)))
        return {"repository": _summarize_repo(data)}

    # --- issues -------------------------------------------------------

    def _tool_list_issues(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {
            "state": _enum_arg(args, "state", ("open", "closed", "all"), "open"),
            "sort": _enum_arg(args, "sort", ("created", "updated", "comments"), "created"),
            "direction": _enum_arg(args, "direction", ("asc", "desc"), "desc"),
            **_page_params(args),
        }
        labels = _opt_str(args, "labels", max_len=500)
        if labels is not None:
            params["labels"] = labels
        data = self._call("GET", f"{_repo_path(args)}/issues", params=params)
        items = data if isinstance(data, list) else []
        return {"items": [_summarize_issue(item) for item in items], "count": len(items)}

    def _tool_get_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        number = _number_arg(args, "issue_number")
        data = _as_dict(self._call("GET", f"{_repo_path(args)}/issues/{number}"))
        return {"issue": _summarize_issue(data)}

    def _tool_create_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"title": _req_str(args, "title", max_len=500)}
        for key in ("body",):
            value = _opt_str(args, key, max_len=65536)
            if value is not None:
                body[key] = value
        for key in ("labels", "assignees"):
            values = _str_list(args, key)
            if values is not None:
                body[key] = values
        milestone = _opt_int(args, "milestone", lo=1)
        if milestone is not None:
            body["milestone"] = milestone
        data = _as_dict(
            self._call("POST", f"{_repo_path(args)}/issues", json_body=body)
        )
        return {"issue": _summarize_issue(data)}

    def _tool_update_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        number = _number_arg(args, "issue_number")
        body: dict[str, Any] = {}
        state = _opt_enum(args, "state", ("open", "closed"))
        if state is not None:
            body["state"] = state
        title = _opt_str(args, "title", max_len=500)
        if title is not None:
            body["title"] = title
        text = _opt_str(args, "body", max_len=65536)
        if text is not None:
            body["body"] = text
        for key in ("labels", "assignees"):
            values = _str_list(args, key)
            if values is not None:
                body[key] = values
        if not body:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one field to update.")
        data = _as_dict(
            self._call("PATCH", f"{_repo_path(args)}/issues/{number}", json_body=body)
        )
        return {"issue": _summarize_issue(data)}

    def _tool_add_issue_comment(self, args: dict[str, Any]) -> dict[str, Any]:
        number = _number_arg(args, "issue_number")
        body = {"body": _req_str(args, "body", max_len=65536)}
        data = _as_dict(
            self._call(
                "POST", f"{_repo_path(args)}/issues/{number}/comments", json_body=body
            )
        )
        return {"comment": _summarize_comment(data)}

    def _tool_list_issue_comments(self, args: dict[str, Any]) -> dict[str, Any]:
        number = _number_arg(args, "issue_number")
        data = self._call(
            "GET",
            f"{_repo_path(args)}/issues/{number}/comments",
            params=_page_params(args),
        )
        items = data if isinstance(data, list) else []
        return {"items": [_summarize_comment(item) for item in items], "count": len(items)}

    # --- pull requests ------------------------------------------------

    def _tool_list_pull_requests(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {
            "state": _enum_arg(args, "state", ("open", "closed", "all"), "open"),
            "sort": _enum_arg(
                args,
                "sort",
                ("created", "updated", "popularity", "long-running"),
                "created",
            ),
            "direction": _enum_arg(args, "direction", ("asc", "desc"), "desc"),
            **_page_params(args),
        }
        for key in ("head", "base"):
            value = _opt_str(args, key, max_len=200)
            if value is not None:
                params[key] = value
        data = self._call("GET", f"{_repo_path(args)}/pulls", params=params)
        items = data if isinstance(data, list) else []
        return {"items": [_summarize_pull(item) for item in items], "count": len(items)}

    def _tool_get_pull_request(self, args: dict[str, Any]) -> dict[str, Any]:
        number = _number_arg(args, "pull_number")
        data = _as_dict(self._call("GET", f"{_repo_path(args)}/pulls/{number}"))
        return {"pull_request": _summarize_pull(data)}

    def _tool_create_pull_request(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "title": _req_str(args, "title", max_len=500),
            "head": _req_str(args, "head", max_len=300),
            "base": _req_str(args, "base", max_len=300),
        }
        text = _opt_str(args, "body", max_len=65536)
        if text is not None:
            body["body"] = text
        for key in ("draft", "maintainer_can_modify"):
            if args.get(key) is not None:
                body[key] = _bool_arg(args, key, False)
        data = _as_dict(
            self._call("POST", f"{_repo_path(args)}/pulls", json_body=body)
        )
        return {"pull_request": _summarize_pull(data)}

    def _tool_merge_pull_request(self, args: dict[str, Any]) -> dict[str, Any]:
        number = _number_arg(args, "pull_number")
        body: dict[str, Any] = {}
        for key in ("commit_title", "commit_message", "sha"):
            value = _opt_str(args, key, max_len=2000)
            if value is not None:
                body[key] = value
        method = _opt_enum(args, "merge_method", ("merge", "squash", "rebase"))
        if method is not None:
            body["merge_method"] = method
        data = _as_dict(
            self._call(
                "PUT", f"{_repo_path(args)}/pulls/{number}/merge", json_body=body
            )
        )
        return {
            "merged": data.get("merged"),
            "message": data.get("message"),
            "sha": data.get("sha"),
        }

    # --- branches / contents ------------------------------------------

    def _tool_list_branches(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = _page_params(args)
        if args.get("protected") is not None:
            params["protected"] = "true" if _bool_arg(args, "protected", False) else "false"
        data = self._call("GET", f"{_repo_path(args)}/branches", params=params)
        items = data if isinstance(data, list) else []
        return {"items": [_summarize_branch(item) for item in items], "count": len(items)}

    def _tool_get_file_contents(self, args: dict[str, Any]) -> dict[str, Any]:
        path = _file_path(args)
        params: dict[str, Any] = {}
        ref = _opt_str(args, "ref", max_len=300)
        if ref is not None:
            params["ref"] = ref
        data = self._call(
            "GET",
            f"{_repo_path(args)}/contents/{path}",
            params=params or None,
        )
        if isinstance(data, list):
            entries = [
                {
                    "name": item.get("name"),
                    "path": item.get("path"),
                    "type": item.get("type"),
                    "size": item.get("size"),
                    "sha": item.get("sha"),
                }
                for item in data
                if isinstance(item, dict)
            ]
            return {"type": "directory", "entries": entries, "count": len(entries)}
        item = _as_dict(data)
        decoded = _decode_file_content(item.get("content"), item.get("encoding"))
        result = {
            "type": "file",
            "name": item.get("name"),
            "path": item.get("path"),
            "sha": item.get("sha"),
            "size": item.get("size"),
            "encoding": item.get("encoding"),
            "html_url": item.get("html_url"),
            "content": decoded,
        }
        if decoded is not None and len(decoded) > MAX_CONTENT_CHARS:
            result["content"] = decoded[:MAX_CONTENT_CHARS]
            result["truncated"] = True
        return result

    def _tool_create_or_update_file(self, args: dict[str, Any]) -> dict[str, Any]:
        path = _file_path(args)
        content = _req_str(args, "content", max_len=1_000_000)
        body: dict[str, Any] = {
            "message": _req_str(args, "message", max_len=500),
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
        }
        sha = _opt_str(args, "sha", max_len=100)
        if sha is not None:
            body["sha"] = sha
        branch = _opt_str(args, "branch", max_len=300)
        if branch is not None:
            body["branch"] = branch
        data = _as_dict(
            self._call("PUT", f"{_repo_path(args)}/contents/{path}", json_body=body)
        )
        return _content_write_result(data, path)

    def _tool_delete_file(self, args: dict[str, Any]) -> dict[str, Any]:
        path = _file_path(args)
        body: dict[str, Any] = {
            "message": _req_str(args, "message", max_len=500),
            "sha": _req_str(args, "sha", max_len=100),
        }
        branch = _opt_str(args, "branch", max_len=300)
        if branch is not None:
            body["branch"] = branch
        data = _as_dict(
            self._call("DELETE", f"{_repo_path(args)}/contents/{path}", json_body=body)
        )
        return {"deleted": True, "commit": _commit_ref(data.get("commit")), "path": path}

    # --- commits ------------------------------------------------------

    def _tool_list_commits(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = _page_params(args)
        for key in ("sha", "path", "author", "since", "until"):
            value = _opt_str(args, key, max_len=300)
            if value is not None:
                params[key] = value
        data = self._call("GET", f"{_repo_path(args)}/commits", params=params)
        items = data if isinstance(data, list) else []
        return {
            "items": [_summarize_commit_item(item) for item in items],
            "count": len(items),
        }

    def _tool_get_commit(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _segment(_req_str(args, "ref", max_len=300), "ref")
        data = _as_dict(self._call("GET", f"{_repo_path(args)}/commits/{ref}"))
        return {"commit": _summarize_commit_detail(data)}

    # --- search -------------------------------------------------------

    def _tool_search_repositories(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {
            "q": _req_str(args, "q", max_len=1000),
            **_page_params(args),
        }
        sort = _opt_enum(args, "sort", ("stars", "forks", "help-wanted-issues", "updated"))
        if sort is not None:
            params["sort"] = sort
        order = _opt_enum(args, "order", ("asc", "desc"))
        if order is not None:
            params["order"] = order
        data = _as_dict(self._call("GET", "/search/repositories", params=params))
        items = data.get("items")
        items = items if isinstance(items, list) else []
        return {
            "total_count": data.get("total_count"),
            "incomplete_results": data.get("incomplete_results"),
            "items": [_summarize_repo(item) for item in items],
        }

    def _tool_search_code(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {
            "q": _req_str(args, "q", max_len=1000),
            **_page_params(args),
        }
        sort = _opt_enum(args, "sort", ("indexed",))
        if sort is not None:
            params["sort"] = sort
        order = _opt_enum(args, "order", ("asc", "desc"))
        if order is not None:
            params["order"] = order
        data = _as_dict(self._call("GET", "/search/code", params=params))
        items = data.get("items")
        items = items if isinstance(items, list) else []
        return {
            "total_count": data.get("total_count"),
            "incomplete_results": data.get("incomplete_results"),
            "items": [_summarize_code_item(item) for item in items],
        }

    def _tool_search_issues(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = {
            "q": _req_str(args, "q", max_len=1000),
            **_page_params(args),
        }
        sort = _opt_enum(args, "sort", ("comments", "reactions", "created", "updated"))
        if sort is not None:
            params["sort"] = sort
        order = _opt_enum(args, "order", ("asc", "desc"))
        if order is not None:
            params["order"] = order
        data = _as_dict(self._call("GET", "/search/issues", params=params))
        items = data.get("items")
        items = items if isinstance(items, list) else []
        return {
            "total_count": data.get("total_count"),
            "incomplete_results": data.get("incomplete_results"),
            "items": [_summarize_issue(item) for item in items],
        }

    # --- actions ------------------------------------------------------

    def _tool_list_workflow_runs(self, args: dict[str, Any]) -> dict[str, Any]:
        params: dict[str, Any] = _page_params(args)
        branch = _opt_str(args, "branch", max_len=300)
        if branch is not None:
            params["branch"] = branch
        status = _opt_enum(
            args,
            "status",
            (
                "completed",
                "action_required",
                "cancelled",
                "failure",
                "neutral",
                "skipped",
                "stale",
                "success",
                "timed_out",
                "in_progress",
                "queued",
                "requested",
                "waiting",
                "pending",
            ),
        )
        if status is not None:
            params["status"] = status
        event = _opt_str(args, "event", max_len=100)
        if event is not None:
            params["event"] = event
        data = _as_dict(self._call("GET", f"{_repo_path(args)}/actions/runs", params=params))
        runs = data.get("workflow_runs")
        runs = runs if isinstance(runs, list) else []
        return {
            "total_count": data.get("total_count"),
            "items": [_summarize_workflow_run(run) for run in runs],
        }

    def _tool_dispatch_workflow(self, args: dict[str, Any]) -> dict[str, Any]:
        workflow = _segment(_req_str(args, "workflow_id", max_len=200), "workflow_id")
        ref = _req_str(args, "ref", max_len=300)
        body: dict[str, Any] = {"ref": ref}
        inputs = _obj_arg(args, "inputs")
        if inputs is not None:
            body["inputs"] = inputs
        self._call(
            "POST",
            f"{_repo_path(args)}/actions/workflows/{workflow}/dispatches",
            json_body=body,
            allow_empty=True,
        )
        return {"dispatched": True, "workflow_id": workflow, "ref": ref}

    # --- releases / notifications -------------------------------------

    def _tool_list_releases(self, args: dict[str, Any]) -> dict[str, Any]:
        data = self._call("GET", f"{_repo_path(args)}/releases", params=_page_params(args))
        items = data if isinstance(data, list) else []
        return {"items": [_summarize_release(item) for item in items], "count": len(items)}

    def _tool_create_release(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"tag_name": _req_str(args, "tag_name", max_len=300)}
        for key in ("name", "body", "target_commitish"):
            value = _opt_str(args, key, max_len=65536)
            if value is not None:
                body[key] = value
        for key in ("draft", "prerelease", "generate_release_notes"):
            if args.get(key) is not None:
                body[key] = _bool_arg(args, key, False)
        data = _as_dict(
            self._call("POST", f"{_repo_path(args)}/releases", json_body=body)
        )
        return {"release": _summarize_release(data)}

    def _tool_list_notifications(self, args: dict[str, Any]) -> dict[str, Any]:
        # `requests` would serialize a Python bool as "True"/"False"; GitHub's
        # boolean parser treats anything except literal `false` as true, so a
        # default call would unexpectedly flip both filters.
        params: dict[str, Any] = {
            "all": "true" if _bool_arg(args, "all", False) else "false",
            "participating": (
                "true" if _bool_arg(args, "participating", False) else "false"
            ),
            **_page_params(args, default_per_page=50),
        }
        data = self._call("GET", "/notifications", params=params)
        items = data if isinstance(data, list) else []
        return {
            "items": [_summarize_notification(item) for item in items],
            "count": len(items),
        }


def _decode_file_content(content: Any, encoding: Any) -> str | None:
    """Decode GitHub's base64 file payload into text, or ``None``."""
    if not isinstance(content, str):
        return None
    if isinstance(encoding, str) and encoding.lower() != "base64":
        return None
    try:
        raw = base64.b64decode(content)
    except (binascii.Error, ValueError):
        return None
    return raw.decode("utf-8", errors="replace")


def _content_write_result(data: dict[str, Any], path: str) -> dict[str, Any]:
    """Shape the response of a contents create/update call."""
    content = data.get("content")
    content = content if isinstance(content, dict) else {}
    return {
        "path": content.get("path") or path,
        "sha": content.get("sha"),
        "html_url": content.get("html_url"),
        "commit": _commit_ref(data.get("commit")),
    }


def _commit_ref(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"sha": None, "message": None, "html_url": None}
    return {
        "sha": value.get("sha"),
        "message": value.get("message"),
        "html_url": value.get("html_url"),
    }
