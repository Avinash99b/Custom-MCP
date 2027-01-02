"""Jira Cloud connector plugin (site + email + API token via ``api_key``).

The host loads this module as the isolated package ``mcp_plugin_jira`` and
resolves ``JiraPlugin`` from the manifest entry ``plugin:JiraPlugin``. It
advertises only ``api_key`` auth: the owner supplies one combined credential at
``core.api_key`` in the form::

    https://your-site.atlassian.net|email@example.com|api_token

The plugin parses the three parts, validates them, derives the site base URL
from the first part, and sends HTTP Basic authentication using the email and
API token::

    Authorization: Basic base64(email:api_token)
    Accept: application/json

All requests target the Jira Cloud REST API v3 (``/rest/api/3/...``) or the
Jira Software Agile API (``/rest/agile/1.0/...``) on the site encoded in the
credential. There is no default site URL.

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout (20 s API, 5 s probe).
* Issue/project/board path segments are validated and always percent-encoded
  with ``urllib.parse.quote(value, safe="")``; raw input is never interpolated.
* Jira Cloud API v3 uses Atlassian Document Format (ADF) for rich text. Plain
  text inputs are converted with :func:`_text_to_adf`; ADF text is flattened
  back to plain text for results with :func:`_adf_to_text`.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool`
  turns them into ``ToolResult.failure``. No credential part, email, token, or
  Authorization header is ever returned, logged, or stored in data.
* The plugin keeps no mutable state on ``self`` or module globals, so
  concurrent calls across accounts cannot observe each other's credentials.
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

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

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
MAX_OUTPUT_CHARS = 150_000

MAX_BASE_URL_CHARS = 2048
MAX_EMAIL_CHARS = 320
MAX_TOKEN_CHARS = 4096
MAX_SUMMARY_CHARS = 255
MAX_DESCRIPTION_CHARS = 32767
MAX_COMMENT_CHARS = 10000
MAX_TEXT_FIELD_CHARS = 255
MAX_LABELS = 50
MAX_FIELDS_CHARS = 1000
MAX_JQL_CHARS = 2000
MAX_QUERY_CHARS = 200
MAX_ACCOUNT_ID_CHARS = 128

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"

_INVALID_CREDENTIAL_MESSAGE = (
    "The stored Jira credential is missing or invalid. Expected "
    "'https://your-site.atlassian.net|email@example.com|api_token'."
)

_ISSUE_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]{0,31}-[0-9]{1,12}")
_NUMERIC_ID_RE = re.compile(r"[0-9]{1,20}")
_PROJECT_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]{0,31}")
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
)
_FIELDS_RE = re.compile(r"[A-Za-z0-9_.*-]+(?:,[A-Za-z0-9_.*-]+)*")

_SPRINT_STATES = ("active", "future", "closed")


class _Fail(Exception):
    """An expected, structured tool failure."""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(frozen=True)
class _Credential:
    """Validated Jira credential parts (never returned or logged)."""

    base_url: str
    email: str
    token: str


# --------------------------------------------------------------------------
# Credential parsing and headers
# --------------------------------------------------------------------------


def _has_control(value: str) -> bool:
    """Return True when a string contains ASCII control characters."""
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def _parse_credential(raw: str) -> _Credential:
    """Parse and validate ``site_url|email|api_token``.

    Raises :class:`_Fail` with ``auth_expired`` on any malformed credential.
    The error message never includes any part of the supplied value.
    """
    if _has_control(raw):
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE)
    parts = raw.split("|")
    if len(parts) != 3:
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE)
    base_url, email, token = (part.strip() for part in parts)
    if not base_url or not email or not token:
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE)
    if (
        len(base_url) > MAX_BASE_URL_CHARS
        or len(email) > MAX_EMAIL_CHARS
        or len(token) > MAX_TOKEN_CHARS
    ):
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE)
    if _has_control(base_url) or _has_control(email) or _has_control(token):
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE)
    if any(char.isspace() for char in base_url):
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE)
    try:
        parsed = urlsplit(base_url)
    except ValueError as exc:
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE) from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE)
    if _EMAIL_RE.fullmatch(email) is None:
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE)
    stripped_base = base_url.rstrip("/")
    if not stripped_base:
        raise _Fail(_AUTH_EXPIRED, _INVALID_CREDENTIAL_MESSAGE)
    return _Credential(base_url=stripped_base, email=email, token=token)


def _auth_headers(credential: _Credential) -> dict[str, str]:
    """Build HTTP Basic headers for one validated credential."""
    raw = f"{credential.email}:{credential.token}".encode()
    encoded = base64.b64encode(raw).decode("ascii")
    return {
        "Authorization": f"Basic {encoded}",
        "Accept": "application/json",
    }


# --------------------------------------------------------------------------
# HTTP plumbing
# --------------------------------------------------------------------------


def _url(credential: _Credential, path: str) -> str:
    """Join the credential's site base URL with an API path."""
    return f"{credential.base_url}{path}"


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
            "Jira rejected the credential or it cannot access this resource. "
            "Check the email, API token and Jira permissions.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Jira resource was not found.")
    if code == 409:
        raise _Fail(_CONFLICT, "Jira reported a conflict for this request.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Jira API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Jira API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"Jira returned status {code}.")


# --------------------------------------------------------------------------
# ADF conversion
# --------------------------------------------------------------------------


def _text_to_adf(text: str) -> dict[str, Any]:
    """Convert plain text into a minimal valid Atlassian Document Format doc."""
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": text}],
            }
        ],
    }


def _adf_to_text(value: Any, *, max_chars: int = 20000) -> str:
    """Flatten an ADF document (or plain string) into bounded plain text."""
    parts: list[str] = []

    def walk(node: Any) -> None:
        if sum(len(part) for part in parts) >= max_chars:
            return
        if isinstance(node, dict):
            node_type = node.get("type")
            if node_type == "text":
                text = node.get("text")
                if isinstance(text, str):
                    parts.append(text)
                return
            if node_type == "hardBreak":
                parts.append("\n")
                return
            content = node.get("content")
            if isinstance(content, list):
                for child in content:
                    walk(child)
            if node_type in ("paragraph", "heading", "listItem", "codeBlock", "blockquote"):
                parts.append("\n")
            return
        if isinstance(node, list):
            for child in node:
                walk(child)

    if isinstance(value, str):
        return value[:max_chars]
    walk(value)
    return "".join(parts).strip()[:max_chars]


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _first_present(args: dict[str, Any], keys: tuple[str, ...]) -> tuple[str, Any]:
    for key in keys:
        if key in args and args[key] is not None:
            return key, args[key]
    return keys[0], None


def _req_str(args: dict[str, Any], *keys: str, max_len: int = 1000) -> str:
    key, value = _first_present(args, keys)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _opt_str(args: dict[str, Any], *keys: str, max_len: int = 1000) -> str | None:
    key, value = _first_present(args, keys)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if not value.strip():
        return None
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _opt_text_arg(args: dict[str, Any], *keys: str, max_len: int) -> str | None:
    """Return an optional non-empty text value, preserving internal whitespace."""
    key, value = _first_present(args, keys)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if not value.strip():
        return None
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    return value


def _issue_arg(args: dict[str, Any], *keys: str) -> str:
    key, value = _first_present(args, keys)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a Jira issue key or numeric id.")
    value = value.strip()
    if len(value) > 45 or (
        _ISSUE_KEY_RE.fullmatch(value) is None and _NUMERIC_ID_RE.fullmatch(value) is None
    ):
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Jira issue key like 'PROJ-123' or a numeric id.",
        )
    return value


def _project_key_arg(args: dict[str, Any], *keys: str) -> str:
    key, value = _first_present(args, keys)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty project key.")
    value = value.strip()
    if len(value) > 32 or _PROJECT_KEY_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Jira project key (uppercase letters, digits, underscores).",
        )
    return value


def _project_ref_arg(args: dict[str, Any], *keys: str) -> str:
    key, value = _first_present(args, keys)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a project key or numeric id.")
    value = value.strip()
    if len(value) > 32 or (
        _PROJECT_KEY_RE.fullmatch(value) is None and _NUMERIC_ID_RE.fullmatch(value) is None
    ):
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Jira project key or numeric id.",
        )
    return value


def _numeric_id_arg(args: dict[str, Any], *keys: str, positive: bool = False) -> str:
    key, value = _first_present(args, keys)
    if isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a numeric id.")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a numeric id.")
    value = value.strip()
    if _NUMERIC_ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a numeric id.")
    if positive and int(value) < 1:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a positive numeric id.")
    return value


def _start_at_arg(args: dict[str, Any]) -> int:
    key, value = _first_present(args, ("startAt", "start_at"))
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer.")
    if value < 0:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at least 0.")
    return value


def _max_results_arg(args: dict[str, Any]) -> int:
    key, value = _first_present(args, ("maxResults", "max_results"))
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer.")
    if value < 1:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at least 1.")
    return min(value, MAX_LIMIT)


def _bool_arg(args: dict[str, Any], *keys: str, default: bool = False) -> tuple[bool, bool]:
    """Return ``(value, was_provided)`` for an optional boolean argument."""
    key, value = _first_present(args, keys)
    if value is None:
        return default, False
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value, True


def _enum_arg(
    args: dict[str, Any], *keys: str, allowed: tuple[str, ...], default: str | None = None
) -> str | None:
    key, value = _first_present(args, keys)
    if value is None:
        return default
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _labels_arg(args: dict[str, Any], *keys: str) -> list[str] | None:
    key, value = _first_present(args, keys)
    if value is None:
        return None
    if not isinstance(value, list):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an array of strings.")
    if len(value) > MAX_LABELS:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must contain at most {MAX_LABELS} labels.")
    labels: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_TEXT_FIELD_CHARS:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"Each value in '{key}' must be a non-empty string of at most "
                f"{MAX_TEXT_FIELD_CHARS} characters.",
            )
        if _has_control(item):
            raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
        labels.append(item)
    return labels


def _fields_arg(args: dict[str, Any]) -> str | None:
    value = _opt_str(args, "fields", max_len=MAX_FIELDS_CHARS)
    if value is None:
        return None
    if _FIELDS_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            "'fields' must be a comma-separated list of Jira field names.",
        )
    return value


def _assignee_arg(args: dict[str, Any], *keys: str) -> str | None:
    key, value = _first_present(args, keys)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty Atlassian account id.")
    value = value.strip()
    if len(value) > MAX_ACCOUNT_ID_CHARS or _has_control(value) or any(
        char.isspace() for char in value
    ):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a valid Atlassian account id.")
    return value


def _bounded_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = json.dumps(payload, ensure_ascii=False)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Narrow the request or paginate with startAt/maxResults.",
    }


# --------------------------------------------------------------------------
# Curated response helpers
# --------------------------------------------------------------------------


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _name_of(value: Any) -> str | None:
    if isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str):
            return name
        return None
    if isinstance(value, str):
        return value
    return None


def _person(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    account_id = value.get("accountId")
    display_name = value.get("displayName")
    return {
        "accountId": account_id if isinstance(account_id, str) else None,
        "displayName": display_name if isinstance(display_name, str) else None,
    }


def _curate_issue(item: Any) -> dict[str, Any]:
    issue = item if isinstance(item, dict) else {}
    fields = issue.get("fields")
    field_map = fields if isinstance(fields, dict) else {}
    return {
        "key": _str_or_none(issue.get("key")),
        "id": _str_or_none(issue.get("id")),
        "summary": _str_or_none(field_map.get("summary")),
        "status": _name_of(field_map.get("status")),
        "priority": _name_of(field_map.get("priority")),
        "assignee": _person(field_map.get("assignee")),
        "issueType": _name_of(field_map.get("issuetype")),
        "created": _str_or_none(field_map.get("created")),
        "updated": _str_or_none(field_map.get("updated")),
    }


def _curate_issue_detail(item: dict[str, Any]) -> dict[str, Any]:
    curated = _curate_issue(item)
    fields = item.get("fields")
    field_map = fields if isinstance(fields, dict) else {}
    curated["description"] = _adf_to_text(field_map.get("description"))
    return curated


def _curate_project(item: Any) -> dict[str, Any]:
    project = item if isinstance(item, dict) else {}
    return {
        "id": _str_or_none(project.get("id")),
        "key": _str_or_none(project.get("key")),
        "name": _str_or_none(project.get("name")),
        "projectTypeKey": _str_or_none(project.get("projectTypeKey")),
        "simplified": project.get("simplified")
        if isinstance(project.get("simplified"), bool)
        else None,
        "archived": project.get("archived") if isinstance(project.get("archived"), bool) else None,
    }


def _curate_comment(item: Any) -> dict[str, Any]:
    comment = item if isinstance(item, dict) else {}
    return {
        "id": _str_or_none(comment.get("id")),
        "author": _person(comment.get("author")),
        "created": _str_or_none(comment.get("created")),
        "updated": _str_or_none(comment.get("updated")),
        "body": _adf_to_text(comment.get("body")),
    }


def _page_info(
    body: dict[str, Any], *, start_at: int, max_results: int
) -> dict[str, Any]:
    start = body.get("startAt")
    max_r = body.get("maxResults")
    total = body.get("total")
    info: dict[str, Any] = {
        "startAt": start if isinstance(start, int) and not isinstance(start, bool) else start_at,
        "maxResults": max_r
        if isinstance(max_r, int) and not isinstance(max_r, bool)
        else max_results,
        "total": total if isinstance(total, int) and not isinstance(total, bool) else None,
    }
    is_last = body.get("isLast")
    if isinstance(is_last, bool):
        info["isLast"] = is_last
    return info


# --------------------------------------------------------------------------
# JSON-Schema fragments (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _b(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _issue_prop() -> dict[str, Any]:
    return _s(
        "Jira issue key (e.g. 'PROJ-123') or numeric issue id.",
        minLength=1,
        maxLength=45,
        pattern="^(?:[A-Z][A-Z0-9_]{0,31}-[0-9]{1,12}|[0-9]{1,20})$",
    )


def _project_key_prop() -> dict[str, Any]:
    return _s(
        "Jira project key (uppercase letters, digits, underscores; e.g. 'PROJ').",
        minLength=1,
        maxLength=32,
        pattern="^[A-Z][A-Z0-9_]{0,31}$",
    )


def _project_ref_prop() -> dict[str, Any]:
    return _s(
        "Jira project key (e.g. 'PROJ') or numeric project id.",
        minLength=1,
        maxLength=32,
        pattern="^(?:[A-Z][A-Z0-9_]{0,31}|[0-9]{1,20})$",
    )


def _numeric_id_prop(desc: str) -> dict[str, Any]:
    return {
        "type": ["string", "integer"],
        "minLength": 1,
        "maxLength": 20,
        "pattern": "^[0-9]{1,20}$",
        "minimum": 1,
        "description": desc,
    }


def _start_at_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 0,
        "default": 0,
        "description": "Zero-based index of the first item to return.",
    }


def _max_results_prop() -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_LIMIT,
        "default": DEFAULT_LIMIT,
        "description": f"Maximum items to return (1-{MAX_LIMIT}, default {DEFAULT_LIMIT}).",
    }


def _fields_prop() -> dict[str, Any]:
    return _s(
        "Optional comma-separated list of Jira field names to include "
        "(e.g. 'summary,status,assignee').",
        maxLength=MAX_FIELDS_CHARS,
        pattern="^[A-Za-z0-9_.*-]+(?:,[A-Za-z0-9_.*-]+)*$",
    )


def _labels_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT_FIELD_CHARS},
        "maxItems": MAX_LABELS,
        "description": f"Optional labels (at most {MAX_LABELS}).",
    }


def _optional_fields() -> dict[str, Any]:
    return {"fields": _fields_prop()}


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Return the authenticated Jira user's accountId, displayName, emailAddress, "
        "active flag and timeZone. Never returns the credential or token.",
        dict,
    ),
    _Tool(
        "search_issues",
        "Search Jira issues with an optional JQL query. Side-effect free. "
        "Paginate with startAt and maxResults (1-100, default 50).",
        lambda: {
            "jql": _s(
                "Optional Jira Query Language (JQL) expression.",
                maxLength=MAX_JQL_CHARS,
            ),
            "startAt": _start_at_prop(),
            "maxResults": _max_results_prop(),
            **_optional_fields(),
        },
    ),
    _Tool(
        "get_issue",
        "Get one Jira issue by issue key or numeric id, including a curated summary, "
        "status, priority, assignee, issue type, timestamps and description text.",
        lambda: {"issue_key": _issue_prop(), **_optional_fields()},
        ("issue_key",),
    ),
    _Tool(
        "create_issue",
        "Side effect: create a new Jira issue. Requires project_key, issue_type and "
        "summary; description is plain text converted to Jira ADF. Optionally set "
        "priority, labels and assignee_account_id.",
        lambda: {
            "project_key": _project_key_prop(),
            "issue_type": _s(
                "Issue type name, e.g. 'Task', 'Bug' or 'Story'.",
                minLength=1,
                maxLength=MAX_TEXT_FIELD_CHARS,
            ),
            "summary": _s(
                "Issue summary/title (1-255 characters).",
                minLength=1,
                maxLength=MAX_SUMMARY_CHARS,
            ),
            "description": _s(
                "Optional plain-text description (converted to Jira ADF).",
                maxLength=MAX_DESCRIPTION_CHARS,
            ),
            "priority": _s(
                "Optional priority name, e.g. 'High'.",
                minLength=1,
                maxLength=MAX_TEXT_FIELD_CHARS,
            ),
            "labels": _labels_prop(),
            "assignee_account_id": _s(
                "Optional Atlassian accountId to assign the issue to.",
                minLength=1,
                maxLength=MAX_ACCOUNT_ID_CHARS,
            ),
        },
        ("project_key", "issue_type", "summary"),
    ),
    _Tool(
        "update_issue",
        "Side effect: update a Jira issue. Provide at least one of summary, description "
        "(plain text converted to Jira ADF), priority, labels or assignee_account_id.",
        lambda: {
            "issue_key": _issue_prop(),
            "summary": _s(
                "New issue summary/title (1-255 characters).",
                minLength=1,
                maxLength=MAX_SUMMARY_CHARS,
            ),
            "description": _s(
                "New plain-text description (converted to Jira ADF).",
                maxLength=MAX_DESCRIPTION_CHARS,
            ),
            "priority": _s(
                "New priority name.",
                minLength=1,
                maxLength=MAX_TEXT_FIELD_CHARS,
            ),
            "labels": _labels_prop(),
            "assignee_account_id": _s(
                "Atlassian accountId to assign the issue to.",
                minLength=1,
                maxLength=MAX_ACCOUNT_ID_CHARS,
            ),
        },
        ("issue_key",),
    ),
    _Tool(
        "delete_issue",
        "DESTRUCTIVE: permanently delete a Jira issue by issue key or numeric id. "
        "Cannot be undone. Optionally delete its subtasks as well.",
        lambda: {
            "issue_key": _issue_prop(),
            "deleteSubtasks": _b("Also delete subtasks when true (default false)."),
        },
        ("issue_key",),
    ),
    _Tool(
        "add_comment",
        "Side effect: add a plain-text comment to a Jira issue (converted to Jira ADF). "
        "Returns the new comment id, creation timestamp and author.",
        lambda: {
            "issue_key": _issue_prop(),
            "body": _s(
                "Comment text (1-10000 characters).",
                minLength=1,
                maxLength=MAX_COMMENT_CHARS,
            ),
        },
        ("issue_key", "body"),
    ),
    _Tool(
        "list_comments",
        "List comments on a Jira issue, oldest first, with body text flattened from ADF. "
        "Paginate with startAt and maxResults (1-100, default 50).",
        lambda: {
            "issue_key": _issue_prop(),
            "startAt": _start_at_prop(),
            "maxResults": _max_results_prop(),
        },
        ("issue_key",),
    ),
    _Tool(
        "list_projects",
        "List Jira projects, optionally filtered by a name/key query. "
        "Paginate with startAt and maxResults (1-100, default 50).",
        lambda: {
            "query": _s(
                "Optional project name or key filter (1-200 characters).",
                maxLength=MAX_QUERY_CHARS,
            ),
            "startAt": _start_at_prop(),
            "maxResults": _max_results_prop(),
        },
    ),
    _Tool(
        "get_project",
        "Get one Jira project by project key or numeric project id.",
        lambda: {"project_key": _project_ref_prop()},
        ("project_key",),
    ),
    _Tool(
        "list_transitions",
        "List the workflow transitions currently available for a Jira issue.",
        lambda: {"issue_key": _issue_prop()},
        ("issue_key",),
    ),
    _Tool(
        "transition_issue",
        "Side effect: move a Jira issue through a workflow transition. Requires "
        "transition_id from list_transitions; optionally add a plain-text comment.",
        lambda: {
            "issue_key": _issue_prop(),
            "transition_id": _s(
                "Workflow transition id from list_transitions (numeric string).",
                minLength=1,
                maxLength=20,
                pattern="^[0-9]{1,20}$",
            ),
            "comment": _s(
                "Optional plain-text comment to add with the transition.",
                maxLength=MAX_COMMENT_CHARS,
            ),
        },
        ("issue_key", "transition_id"),
    ),
    _Tool(
        "list_boards",
        "List Jira Software Agile boards, optionally filtered by project key/id or name. "
        "Paginate with startAt and maxResults (1-100, default 50).",
        lambda: {
            "startAt": _start_at_prop(),
            "maxResults": _max_results_prop(),
            "project_key": _project_ref_prop(),
            "name": _s(
                "Optional board name filter (1-255 characters).",
                maxLength=MAX_TEXT_FIELD_CHARS,
            ),
        },
    ),
    _Tool(
        "list_sprints",
        "List sprints of a Jira Software Agile board, optionally filtered by state. "
        "Paginate with startAt and maxResults (1-100, default 50).",
        lambda: {
            "board_id": _numeric_id_prop("Numeric Jira Agile board id."),
            "startAt": _start_at_prop(),
            "maxResults": _max_results_prop(),
            "state": {
                "type": "string",
                "enum": list(_SPRINT_STATES),
                "description": "Optional sprint state filter.",
            },
        },
        ("board_id",),
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class JiraPlugin(MCPPlugin):
    """Jira Cloud connector backed by one combined site/email/token credential."""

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
        raw = self._raw_key()
        if raw is None:
            return ConnectResult(status=Status.NOT_CONNECTED, message="No Jira credential.")
        try:
            credential = _parse_credential(raw)
        except _Fail:
            return ConnectResult(
                status=Status.AUTH_EXPIRED,
                message="The stored Jira credential is invalid.",
            )
        status = self._probe(credential)
        messages = {
            Status.CONNECTED: "Connected with the stored Jira credential.",
            Status.AUTH_EXPIRED: "Jira rejected the stored Jira credential.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "Jira is unavailable.")
        )

    def ping(self) -> Status:
        raw = self._raw_key()
        if raw is None:
            return Status.NOT_CONNECTED
        try:
            credential = _parse_credential(raw)
        except _Fail:
            return Status.AUTH_EXPIRED
        return self._probe(credential)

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
        return ToolResult.success(_bounded_output(result))

    # --- credential helpers ------------------------------------------

    def _raw_key(self) -> str | None:
        value = self.ctx.secrets.get(CORE_API_KEY)
        return value if isinstance(value, str) and value else None

    def _require_credential(self) -> _Credential:
        raw = self._raw_key()
        if raw is None:
            raise _Fail(_AUTH_EXPIRED, "No Jira credential is stored. Connect the plugin.")
        return _parse_credential(raw)

    # --- connection probe --------------------------------------------

    def _probe(self, credential: _Credential) -> Status:
        try:
            response = _request(
                "GET",
                _url(credential, "/rest/api/3/myself"),
                headers=_auth_headers(credential),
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
        credential: _Credential,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        try:
            response: Any = _request(
                method,
                _url(credential, path),
                params=params,
                json=json_body,
                headers=_auth_headers(credential),
                timeout=HTTP_TIMEOUT,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Jira is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(code)
        return response

    def _read_dict(
        self,
        credential: _Credential,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = self._send(credential, "GET", path, params=params)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Jira returned an invalid response.", True)
        return body

    def _write_json(
        self,
        credential: _Credential,
        method: str,
        path: str,
        *,
        json_body: Any,
    ) -> dict[str, Any]:
        response = self._send(credential, method, path, json_body=json_body)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Jira returned an invalid response.", True)
        return body

    def _write_no_content(
        self,
        credential: _Credential,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> None:
        self._send(credential, method, path, params=params, json_body=json_body)

    # --- handlers: account / issues ----------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        credential = self._require_credential()
        body = self._read_dict(credential, "/rest/api/3/myself")
        return {
            "accountId": _str_or_none(body.get("accountId")),
            "displayName": _str_or_none(body.get("displayName")),
            "emailAddress": _str_or_none(body.get("emailAddress")),
            "active": body.get("active") if isinstance(body.get("active"), bool) else None,
            "timeZone": _str_or_none(body.get("timeZone")),
        }

    def _tool_search_issues(self, args: dict[str, Any]) -> dict[str, Any]:
        jql = _opt_str(args, "jql", max_len=MAX_JQL_CHARS)
        start_at = _start_at_arg(args)
        max_results = _max_results_arg(args)
        fields = _fields_arg(args)
        params: dict[str, Any] = {"startAt": start_at, "maxResults": max_results}
        if jql is not None:
            params["jql"] = jql
        if fields is not None:
            params["fields"] = fields
        credential = self._require_credential()
        body = self._read_dict(credential, "/rest/api/3/search", params)
        raw_issues = body.get("issues")
        if not isinstance(raw_issues, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Jira returned an invalid response.", True)
        issues = [_curate_issue(item) for item in raw_issues]
        return {
            "issues": issues,
            "count": len(issues),
            **_page_info(body, start_at=start_at, max_results=max_results),
        }

    def _tool_get_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        issue = _issue_arg(args, "issue_key", "issueKeyOrId", "issueKey", "issue_id", "key")
        fields = _fields_arg(args)
        params: dict[str, Any] | None = None
        if fields is not None:
            params = {"fields": fields}
        credential = self._require_credential()
        body = self._read_dict(credential, f"/rest/api/3/issue/{_seg(issue)}", params)
        return {"issue": _curate_issue_detail(body)}

    def _tool_create_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_key_arg(args, "project_key", "projectKey", "project")
        issue_type = _req_str(
            args, "issue_type", "issueType", max_len=MAX_TEXT_FIELD_CHARS
        )
        summary = _req_str(args, "summary", max_len=MAX_SUMMARY_CHARS)
        description = _opt_text_arg(args, "description", max_len=MAX_DESCRIPTION_CHARS)
        priority = _opt_str(args, "priority", max_len=MAX_TEXT_FIELD_CHARS)
        labels = _labels_arg(args, "labels")
        assignee = _assignee_arg(args, "assignee_account_id", "assigneeAccountId")
        fields: dict[str, Any] = {
            "project": {"key": project},
            "issuetype": {"name": issue_type},
            "summary": summary,
        }
        if description is not None:
            fields["description"] = _text_to_adf(description)
        if priority is not None:
            fields["priority"] = {"name": priority}
        if labels is not None:
            fields["labels"] = labels
        if assignee is not None:
            fields["assignee"] = {"accountId": assignee}
        credential = self._require_credential()
        body = self._write_json(
            credential, "POST", "/rest/api/3/issue", json_body={"fields": fields}
        )
        return {
            "id": _str_or_none(body.get("id")),
            "key": _str_or_none(body.get("key")),
            "self": _str_or_none(body.get("self")),
        }

    def _tool_update_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        issue = _issue_arg(args, "issue_key", "issueKeyOrId", "issueKey", "issue_id", "key")
        fields: dict[str, Any] = {}
        summary_present = any(
            key in args and args[key] is not None for key in ("summary",)
        )
        if summary_present:
            fields["summary"] = _req_str(args, "summary", max_len=MAX_SUMMARY_CHARS)
        description_present = any(
            key in args and args[key] is not None for key in ("description",)
        )
        if description_present:
            description = _req_str(args, "description", max_len=MAX_DESCRIPTION_CHARS)
            fields["description"] = _text_to_adf(description)
        priority_present = any(
            key in args and args[key] is not None for key in ("priority",)
        )
        if priority_present:
            priority = _req_str(args, "priority", max_len=MAX_TEXT_FIELD_CHARS)
            fields["priority"] = {"name": priority}
        labels_present = any(key in args and args[key] is not None for key in ("labels",))
        if labels_present:
            labels = _labels_arg(args, "labels")
            fields["labels"] = labels if labels is not None else []
        assignee = _assignee_arg(args, "assignee_account_id", "assigneeAccountId")
        if assignee is not None:
            fields["assignee"] = {"accountId": assignee}
        if not fields:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide at least one of: summary, description, priority, labels, "
                "assignee_account_id.",
            )
        credential = self._require_credential()
        self._write_no_content(
            credential,
            "PUT",
            f"/rest/api/3/issue/{_seg(issue)}",
            json_body={"fields": fields},
        )
        return {
            "key": issue,
            "updated": True,
            "updated_fields": sorted(fields.keys()),
        }

    def _tool_delete_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        issue = _issue_arg(args, "issue_key", "issueKeyOrId", "issueKey", "issue_id", "key")
        delete_subtasks, provided = _bool_arg(
            args, "deleteSubtasks", "delete_subtasks", default=False
        )
        params: dict[str, Any] | None = None
        if provided:
            params = {"deleteSubtasks": "true" if delete_subtasks else "false"}
        credential = self._require_credential()
        self._write_no_content(
            credential,
            "DELETE",
            f"/rest/api/3/issue/{_seg(issue)}",
            params=params,
        )
        return {"deleted": True, "key": issue, "deleteSubtasks": delete_subtasks}

    # --- handlers: comments ------------------------------------------

    def _tool_add_comment(self, args: dict[str, Any]) -> dict[str, Any]:
        issue = _issue_arg(args, "issue_key", "issueKeyOrId", "issueKey", "issue_id", "key")
        body_text = _req_str(args, "body", max_len=MAX_COMMENT_CHARS)
        credential = self._require_credential()
        body = self._write_json(
            credential,
            "POST",
            f"/rest/api/3/issue/{_seg(issue)}/comment",
            json_body={"body": _text_to_adf(body_text)},
        )
        return {
            "id": _str_or_none(body.get("id")),
            "created": _str_or_none(body.get("created")),
            "author": _person(body.get("author")),
        }

    def _tool_list_comments(self, args: dict[str, Any]) -> dict[str, Any]:
        issue = _issue_arg(args, "issue_key", "issueKeyOrId", "issueKey", "issue_id", "key")
        start_at = _start_at_arg(args)
        max_results = _max_results_arg(args)
        params = {"startAt": start_at, "maxResults": max_results}
        credential = self._require_credential()
        body = self._read_dict(
            credential, f"/rest/api/3/issue/{_seg(issue)}/comment", params
        )
        raw_comments = body.get("comments")
        if not isinstance(raw_comments, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Jira returned an invalid response.", True)
        comments = [_curate_comment(item) for item in raw_comments]
        return {
            "comments": comments,
            "count": len(comments),
            **_page_info(body, start_at=start_at, max_results=max_results),
        }

    # --- handlers: projects ------------------------------------------

    def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        query = _opt_str(args, "query", max_len=MAX_QUERY_CHARS)
        start_at = _start_at_arg(args)
        max_results = _max_results_arg(args)
        params: dict[str, Any] = {"startAt": start_at, "maxResults": max_results}
        if query is not None:
            params["query"] = query
        credential = self._require_credential()
        body = self._read_dict(credential, "/rest/api/3/project/search", params)
        raw_projects = body.get("values")
        if not isinstance(raw_projects, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Jira returned an invalid response.", True)
        projects = [_curate_project(item) for item in raw_projects]
        return {
            "projects": projects,
            "count": len(projects),
            **_page_info(body, start_at=start_at, max_results=max_results),
        }

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_ref_arg(
            args, "project_key", "projectKeyOrId", "projectKey", "project"
        )
        credential = self._require_credential()
        body = self._read_dict(credential, f"/rest/api/3/project/{_seg(project)}")
        curated = _curate_project(body)
        description = body.get("description")
        curated["description"] = description if isinstance(description, str) else None
        curated["lead"] = _person(body.get("lead"))
        return {"project": curated}

    # --- handlers: transitions ---------------------------------------

    def _tool_list_transitions(self, args: dict[str, Any]) -> dict[str, Any]:
        issue = _issue_arg(args, "issue_key", "issueKeyOrId", "issueKey", "issue_id", "key")
        credential = self._require_credential()
        body = self._read_dict(
            credential, f"/rest/api/3/issue/{_seg(issue)}/transitions"
        )
        raw_transitions = body.get("transitions")
        if not isinstance(raw_transitions, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Jira returned an invalid response.", True)
        transitions: list[dict[str, Any]] = []
        for item in raw_transitions:
            entry = item if isinstance(item, dict) else {}
            to_value = entry.get("to")
            transitions.append(
                {
                    "id": _str_or_none(entry.get("id")),
                    "name": _str_or_none(entry.get("name")),
                    "to": _name_of(to_value),
                    "hasScreen": entry.get("hasScreen")
                    if isinstance(entry.get("hasScreen"), bool)
                    else None,
                }
            )
        return {"transitions": transitions, "count": len(transitions)}

    def _tool_transition_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        issue = _issue_arg(args, "issue_key", "issueKeyOrId", "issueKey", "issue_id", "key")
        transition_id = _numeric_id_arg(args, "transition_id", "transitionId", positive=True)
        comment = _opt_text_arg(args, "comment", max_len=MAX_COMMENT_CHARS)
        body: dict[str, Any] = {"transition": {"id": transition_id}}
        if comment is not None:
            body["update"] = {"comment": [{"add": {"body": _text_to_adf(comment)}}]}
        credential = self._require_credential()
        self._write_no_content(
            credential,
            "POST",
            f"/rest/api/3/issue/{_seg(issue)}/transitions",
            json_body=body,
        )
        return {
            "transitioned": True,
            "issue_key": issue,
            "transition_id": transition_id,
        }

    # --- handlers: Agile boards / sprints ----------------------------

    def _tool_list_boards(self, args: dict[str, Any]) -> dict[str, Any]:
        start_at = _start_at_arg(args)
        max_results = _max_results_arg(args)
        params: dict[str, Any] = {"startAt": start_at, "maxResults": max_results}
        project = None
        if any(
            key in args and args[key] is not None
            for key in ("project_key", "projectKeyOrId", "projectKey")
        ):
            project = _project_ref_arg(
                args, "project_key", "projectKeyOrId", "projectKey"
            )
        if project is not None:
            params["projectKeyOrId"] = project
        name = _opt_str(args, "name", max_len=MAX_TEXT_FIELD_CHARS)
        if name is not None:
            params["name"] = name
        credential = self._require_credential()
        body = self._read_dict(credential, "/rest/agile/1.0/board", params)
        raw_boards = body.get("values")
        if not isinstance(raw_boards, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Jira returned an invalid response.", True)
        boards: list[dict[str, Any]] = []
        for item in raw_boards:
            board = item if isinstance(item, dict) else {}
            boards.append(
                {
                    "id": board.get("id")
                    if isinstance(board.get("id"), int)
                    and not isinstance(board.get("id"), bool)
                    else _str_or_none(board.get("id")),
                    "name": _str_or_none(board.get("name")),
                    "type": _str_or_none(board.get("type")),
                }
            )
        return {
            "boards": boards,
            "count": len(boards),
            **_page_info(body, start_at=start_at, max_results=max_results),
        }

    def _tool_list_sprints(self, args: dict[str, Any]) -> dict[str, Any]:
        board_id = _numeric_id_arg(args, "board_id", "boardId", positive=True)
        start_at = _start_at_arg(args)
        max_results = _max_results_arg(args)
        state = _enum_arg(args, "state", allowed=_SPRINT_STATES)
        params: dict[str, Any] = {"startAt": start_at, "maxResults": max_results}
        if state is not None:
            params["state"] = state
        credential = self._require_credential()
        body = self._read_dict(
            credential,
            f"/rest/agile/1.0/board/{_seg(board_id)}/sprint",
            params,
        )
        raw_sprints = body.get("values")
        if not isinstance(raw_sprints, list):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Jira returned an invalid response.", True)
        sprints: list[dict[str, Any]] = []
        for item in raw_sprints:
            sprint = item if isinstance(item, dict) else {}
            sprint_id = sprint.get("id")
            sprints.append(
                {
                    "id": sprint_id
                    if isinstance(sprint_id, int) and not isinstance(sprint_id, bool)
                    else _str_or_none(sprint_id),
                    "name": _str_or_none(sprint.get("name")),
                    "state": _str_or_none(sprint.get("state")),
                    "startDate": _str_or_none(sprint.get("startDate")),
                    "endDate": _str_or_none(sprint.get("endDate")),
                    "completeDate": _str_or_none(sprint.get("completeDate")),
                }
            )
        return {
            "sprints": sprints,
            "count": len(sprints),
            **_page_info(body, start_at=start_at, max_results=max_results),
        }
