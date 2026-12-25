"""Linear connector plugin (personal API key auth).

The host loads this module as the isolated package ``mcp_plugin_linear`` and
resolves ``LinearPlugin`` from the manifest entry ``plugin:LinearPlugin``. It
advertises only ``api_key`` auth: the owner supplies a Linear **personal API
key**, the core stores it at ``core.api_key`` and this plugin sends it on every
request as the ``Authorization`` header.

Design notes
------------
* Linear personal API keys are sent verbatim as ``Authorization: <key>`` (no
  ``Bearer`` prefix); Linear also accepts ``Authorization: Bearer <token>`` for
  OAuth access tokens, but this plugin only handles personal keys and sends the
  stored value unchanged.
* Every upstream call funnels through the single module-level :func:`_graphql`
  helper, so tests monkeypatch exactly one symbol, and every call has a finite
  timeout.
* Linear answers most failures with HTTP 200 plus a top-level ``errors`` array;
  that is detected and mapped to a structured failure (``not_found`` for
  entity-not-found patterns, otherwise ``upstream_error``).
* Every user value travels as a GraphQL variable, so ids are never interpolated
  into the query document; ids are still bounded and validated defensively.
* The tool set is table driven (``_TOOLS``) and does not depend on credentials,
  so ``list_tools()`` is fast and always works.
"""

from __future__ import annotations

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

#: Environment override for the GraphQL endpoint (read at call time).
GRAPHQL_URL_ENV = "CUSTOM_MCP_LINEAR_GRAPHQL_URL"

#: Linear GraphQL endpoint used when the override is unset.
DEFAULT_GRAPHQL_URL = "https://api.linear.app/graphql"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: Page bounds.
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100

#: Output bounds.
MAX_ERROR_CHARS = 300

#: Stable failure codes.
_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"

#: Linear ids are UUID-shaped (hex plus dashes); keep the value bounded and safe.
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

_ENTITY_NOT_FOUND_HINTS = ("not found", "could not find", "does not exist", "no such")
_RATE_LIMIT_CODES = {"RATELIMITED", "RATE_LIMITED", "TOO_MANY_REQUESTS"}
_AUTH_ERROR_CODES = {
    "AUTHENTICATION_ERROR",
    "UNAUTHENTICATED",
    "UNAUTHORIZED",
    "FORBIDDEN",
    "FEATURE_NOT_ACCESSIBLE",
    "INVALID_API_KEY",
}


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


def _graphql_url() -> str:
    """Return the GraphQL endpoint, honouring the environment override."""
    override = os.environ.get(GRAPHQL_URL_ENV)
    return override if override else DEFAULT_GRAPHQL_URL


def _auth_headers(api_key: str) -> dict[str, str]:
    """Build the Linear request headers for a personal API key.

    Personal keys are sent verbatim (``Authorization: <key>``); there is no
    ``Bearer`` prefix. Any line breaks are rejected to prevent header injection.
    """
    if "\r" in api_key or "\n" in api_key:
        raise _Fail(_AUTH_EXPIRED, "The stored Linear API key is invalid.")
    return {
        "Authorization": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _graphql(
    query: str,
    variables: dict[str, Any] | None = None,
    *,
    api_key: str,
    url: str | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> requests.Response:
    """Perform one Linear GraphQL call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself. Values are
    always sent in the ``variables`` object, never interpolated into ``query``.
    """
    endpoint = url or _graphql_url()
    body: dict[str, Any] = {"query": query}
    if variables:
        body["variables"] = variables
    return requests.post(
        endpoint, json=body, headers=_auth_headers(api_key), timeout=timeout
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
    """Return a short, safe human message from a Linear error body."""
    if not payload:
        return ""
    errors = payload.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, dict) and isinstance(item.get("message"), str):
                return _clip(item["message"])
    return ""


def _raise_for_status(code: int, payload: dict[str, Any] | None) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Linear rejected the API key, or the key cannot access this resource.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Linear resource was not found.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Linear API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Linear API is unavailable.", True)
    detail = _upstream_message(payload)
    suffix = f": {detail}" if detail else ""
    raise _Fail(_UPSTREAM_ERROR, f"Linear returned status {code}{suffix}")


def _graphql_error_failure(errors: list[Any]) -> _Fail:
    """Classify a Linear ``errors`` array (HTTP 200) into a structured failure."""
    messages: list[str] = []
    codes: set[str] = set()
    for item in errors:
        if not isinstance(item, dict):
            continue
        message = item.get("message")
        if isinstance(message, str) and message:
            messages.append(message)
        extensions = item.get("extensions")
        if isinstance(extensions, dict):
            for key in ("code", "errorClass", "type"):
                value = extensions.get(key)
                if isinstance(value, str) and value:
                    codes.add(value.upper())
    detail = _clip(messages[0]) if messages else "Linear returned an error."
    lowered = detail.lower()
    if codes & _RATE_LIMIT_CODES:
        return _Fail(_RATE_LIMITED, detail, True)
    if codes & _AUTH_ERROR_CODES:
        return _Fail(_AUTH_EXPIRED, detail)
    if codes & {"NOT_FOUND", "ENTITY_NOT_FOUND"} or any(
        hint in lowered for hint in _ENTITY_NOT_FOUND_HINTS
    ):
        return _Fail(_NOT_FOUND, detail)
    return _Fail(_UPSTREAM_ERROR, detail)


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


def _req_id(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=64)
    if _ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a Linear id.")
    return value


def _opt_id(args: dict[str, Any], key: str) -> str | None:
    value = _opt_str(args, key, max_len=64)
    if value is None:
        return None
    if _ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a Linear id.")
    return value


def _opt_date(args: dict[str, Any], key: str) -> str | None:
    value = _opt_str(args, key, max_len=10)
    if value is None:
        return None
    if _DATE_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a YYYY-MM-DD date.")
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
    args: dict[str, Any], key: str, *, lo: int = 0, hi: int = 1_000_000_000
) -> int | None:
    if args.get(key) is None:
        return None
    return _int_arg(args, key, None, lo=lo, hi=hi)


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _obj_arg(args: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a JSON object.")
    return value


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


def _pagination(args: dict[str, Any]) -> tuple[int, str | None]:
    first = _int_arg(args, "first", DEFAULT_PAGE_SIZE, lo=1, hi=MAX_PAGE_SIZE)
    after = _opt_str(args, "after", max_len=200)
    return first, after


def _dig(obj: Any, *path: str) -> Any:
    for part in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _connection_page(connection: Any) -> dict[str, Any]:
    """Shape a Linear ``Connection`` into a bounded, snake_case result."""
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    page = connection.get("pageInfo") if isinstance(connection, dict) else None
    page = page if isinstance(page, dict) else {}
    return {
        "items": nodes if isinstance(nodes, list) else [],
        "page_info": {
            "has_next_page": page.get("hasNextPage"),
            "end_cursor": page.get("endCursor"),
        },
    }


def _mutation_payload(payload: Any, name: str) -> dict[str, Any]:
    """Return a successful mutation payload, or raise a structured failure."""
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise _Fail(_UPSTREAM_ERROR, f"The {name} mutation did not succeed.")
    return payload


# --------------------------------------------------------------------------
# JSON-Schema helpers (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _i(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": desc, **extra}


def _b(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "boolean", "description": desc, **extra}


def _id_prop(desc: str) -> dict[str, Any]:
    return _s(desc, minLength=1, maxLength=64, pattern=r"^[A-Za-z0-9_-]{1,64}$")


def _first_prop() -> dict[str, Any]:
    return _i(
        f"Maximum items to return (1-{MAX_PAGE_SIZE}, default {DEFAULT_PAGE_SIZE}).",
        minimum=1,
        maximum=MAX_PAGE_SIZE,
        default=DEFAULT_PAGE_SIZE,
    )


def _after_prop() -> dict[str, Any]:
    return _s("Pagination cursor: 'page_info.end_cursor' from a previous call.")


def _pagination_props() -> dict[str, Any]:
    return {"first": _first_prop(), "after": _after_prop()}


def _filter_prop(what: str) -> dict[str, Any]:
    return {
        "type": "object",
        "description": f"Linear {what} object, passed through as GraphQL variables.",
    }


def _priority_prop() -> dict[str, Any]:
    return _i(
        "Priority: 0 none, 1 urgent, 2 high, 3 medium, 4 low.",
        minimum=0,
        maximum=4,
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
        "Return the Linear user that owns the stored personal API key (id, name, email, "
        "displayName, active, admin). Never returns the key.",
        dict,
    ),
    _Tool(
        "list_teams",
        "List the workspace's teams (id, key, name, description). Paginate with 'after' = "
        "page_info.end_cursor.",
        _pagination_props,
    ),
    _Tool(
        "get_team",
        "Get one team by id (id, key, name, description).",
        lambda: {"team_id": _id_prop("Team id.")},
        ("team_id",),
    ),
    _Tool(
        "list_users",
        "List workspace users (id, name, email, displayName, active, admin). Paginate with "
        "'after'.",
        _pagination_props,
    ),
    _Tool(
        "get_user",
        "Get one user by id (id, name, email, displayName, active, admin).",
        lambda: {"user_id": _id_prop("User id.")},
        ("user_id",),
    ),
    _Tool(
        "list_issues",
        "List issues, newest first, optionally filtered by a Linear IssueFilter object "
        '(e.g. {"team":{"id":{"eq":"<team id>"}}}). Archived issues are excluded unless '
        "include_archived is true. Max 100 per page; paginate with 'after'.",
        lambda: {
            **_pagination_props(),
            "filter": _filter_prop("IssueFilter"),
            "include_archived": _b("Include archived issues (default false)."),
        },
    ),
    _Tool(
        "get_issue",
        "Get one issue by id with its state, assignee, team, project, cycle and labels.",
        lambda: {"issue_id": _id_prop("Issue id.")},
        ("issue_id",),
    ),
    _Tool(
        "create_issue",
        "Create an issue. 'title' and 'team_id' are required; optionally set description, "
        "assignee, state, project, cycle, parent, priority (0-4), estimate, due_date and "
        "labels. Writes to Linear.",
        lambda: {
            "title": _s("Issue title.", minLength=1, maxLength=500),
            "team_id": _id_prop("Team the issue belongs to."),
            "description": _s("Issue body in Markdown.", maxLength=50_000),
            "assignee_id": _id_prop("User to assign."),
            "state_id": _id_prop("Workflow state id (see list_workflow_states)."),
            "project_id": _id_prop("Project id."),
            "cycle_id": _id_prop("Cycle id."),
            "parent_id": _id_prop("Parent issue id."),
            "priority": _priority_prop(),
            "estimate": _i("Story-point estimate.", minimum=0),
            "due_date": _s("Due date as YYYY-MM-DD."),
            "label_ids": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 50,
                "description": "Label ids to apply (see list_labels).",
            },
        },
        ("title", "team_id"),
    ),
    _Tool(
        "update_issue",
        "Update an issue's fields. Only supplied fields change; at least one is required. "
        "Writes to Linear.",
        lambda: {
            "issue_id": _id_prop("Issue id."),
            "title": _s("New title.", minLength=1, maxLength=500),
            "description": _s("New body in Markdown.", maxLength=50_000),
            "state_id": _id_prop("New workflow state id."),
            "assignee_id": _id_prop("New assignee user id."),
            "project_id": _id_prop("New project id."),
            "cycle_id": _id_prop("New cycle id."),
            "priority": _priority_prop(),
            "estimate": _i("Story-point estimate.", minimum=0),
            "due_date": _s("Due date as YYYY-MM-DD."),
        },
        ("issue_id",),
    ),
    _Tool(
        "archive_issue",
        "DESTRUCTIVE: archive an issue so it is hidden from normal views. Reversible only "
        "through Linear's UI or an unarchive call.",
        lambda: {"issue_id": _id_prop("Issue id to archive.")},
        ("issue_id",),
    ),
    _Tool(
        "create_comment",
        "Add a comment to an issue. 'issue_id' and 'body' are required; reply inside a "
        "thread with parent_id. Writes to Linear.",
        lambda: {
            "issue_id": _id_prop("Issue to comment on."),
            "body": _s("Comment body in Markdown.", minLength=1, maxLength=50_000),
            "parent_id": _id_prop("Parent comment id to reply to."),
        },
        ("issue_id", "body"),
    ),
    _Tool(
        "list_comments",
        "List the comments on an issue, oldest first. Paginate with 'after'.",
        lambda: {"issue_id": _id_prop("Issue id."), **_pagination_props()},
        ("issue_id",),
    ),
    _Tool(
        "list_projects",
        "List projects (id, name, description, progress, dates, url). Paginate with 'after'.",
        _pagination_props,
    ),
    _Tool(
        "get_project",
        "Get one project by id (id, name, description, progress, dates, url).",
        lambda: {"project_id": _id_prop("Project id.")},
        ("project_id",),
    ),
    _Tool(
        "create_project",
        "Create a project. 'name' and 'team_ids' are required; optionally set "
        "description, lead, start_date and target_date. Writes to Linear.",
        lambda: {
            "name": _s("Project name.", minLength=1, maxLength=255),
            "description": _s("Project description in Markdown.", maxLength=50_000),
            "team_ids": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 50,
                "description": "Team ids that own the project (at least one).",
            },
            "lead_id": _id_prop("User id of the project lead."),
            "start_date": _s("Start date as YYYY-MM-DD."),
            "target_date": _s("Target date as YYYY-MM-DD."),
        },
        ("name", "team_ids"),
    ),
    _Tool(
        "list_cycles",
        "List cycles (id, name, number, start/end, progress), optionally for one team. "
        "Paginate with 'after'.",
        lambda: {"team_id": _id_prop("Only cycles of this team."), **_pagination_props()},
    ),
    _Tool(
        "list_workflow_states",
        "List workflow states (id, name, type, color, position), optionally for one team. "
        "Use a state id in create_issue/update_issue. Paginate with 'after'.",
        lambda: {"team_id": _id_prop("Only states of this team."), **_pagination_props()},
    ),
    _Tool(
        "list_labels",
        "List issue labels (id, name, color, description), optionally for one team. "
        "Paginate with 'after'.",
        lambda: {"team_id": _id_prop("Only labels of this team."), **_pagination_props()},
    ),
    _Tool(
        "create_label",
        "Create an issue label. 'name' is required; optionally set color, description and "
        "a team. Writes to Linear.",
        lambda: {
            "name": _s("Label name.", minLength=1, maxLength=255),
            "color": _s("Hex color, e.g. '#ff0000'.", maxLength=32),
            "description": _s("Label description.", maxLength=500),
            "team_id": _id_prop("Restrict the label to this team."),
        },
        ("name",),
    ),
    _Tool(
        "add_issue_label",
        "Add one existing label to an issue. 'issue_id' and 'label_id' are required. "
        "Writes to Linear.",
        lambda: {
            "issue_id": _id_prop("Issue id."),
            "label_id": _id_prop("Label id to add (see list_labels)."),
        },
        ("issue_id", "label_id"),
    ),
    _Tool(
        "list_issue_relations",
        "List an issue's relations to other issues (type: blocks, duplicate, related, "
        "similar) with each related issue's id/identifier/title/state. Paginate with 'after'.",
        lambda: {"issue_id": _id_prop("Issue id."), **_pagination_props()},
        ("issue_id",),
    ),
    _Tool(
        "search_issues",
        "Search issues by a term matched against title and description (case-insensitive). "
        "Max 100 per page; paginate with 'after'.",
        lambda: {
            "term": _s("Search term.", minLength=1, maxLength=500),
            **_pagination_props(),
            "include_archived": _b("Include archived issues (default false)."),
        },
        ("term",),
    ),
)

_TOOL_NAMES = frozenset(tool.name for tool in _TOOLS)


# --------------------------------------------------------------------------
# GraphQL documents
# --------------------------------------------------------------------------

_Q_VIEWER = "query { viewer { id name email } }"
_Q_WHOAMI = "query { viewer { id name email displayName active admin } }"

_Q_TEAMS = (
    "query($first: Int!, $after: String) { teams(first: $first, after: $after) "
    "{ nodes { id key name description } pageInfo { hasNextPage endCursor } } }"
)
_Q_TEAM = "query($id: String!) { team(id: $id) { id key name description } }"

_Q_USERS = (
    "query($first: Int!, $after: String) { users(first: $first, after: $after) "
    "{ nodes { id name email displayName active admin } "
    "pageInfo { hasNextPage endCursor } } }"
)
_Q_USER = (
    "query($id: String!) { user(id: $id) "
    "{ id name email displayName active admin } }"
)

_ISSUE_FIELDS = (
    "id identifier title description priority estimate url createdAt updatedAt archivedAt "
    "dueDate state { id name type } assignee { id name email } team { id key name } "
    "project { id name } cycle { id name number } labels { nodes { id name color } }"
)

_Q_ISSUES = (
    "query($first: Int!, $after: String, $filter: IssueFilter, $includeArchived: Boolean) "
    "{ issues(first: $first, after: $after, filter: $filter, "
    "includeArchived: $includeArchived) { nodes { "
    + _ISSUE_FIELDS
    + " } pageInfo { hasNextPage endCursor } } }"
)
_Q_ISSUE = "query($id: String!) { issue(id: $id) { " + _ISSUE_FIELDS + " } }"
_Q_SEARCH_ISSUES = (
    "query($term: String!, $first: Int!, $after: String, $includeArchived: Boolean) "
    "{ issues(first: $first, after: $after, includeArchived: $includeArchived, "
    "filter: { or: [ { title: { containsIgnoreCase: $term } }, "
    "{ description: { containsIgnoreCase: $term } } ] }) { nodes { "
    + _ISSUE_FIELDS
    + " } pageInfo { hasNextPage endCursor } } }"
)

_M_ISSUE_CREATE = (
    "mutation($input: IssueCreateInput!) { issueCreate(input: $input) "
    "{ success issue { id identifier title url } } }"
)
_M_ISSUE_UPDATE = (
    "mutation($id: String!, $input: IssueUpdateInput!) { issueUpdate(id: $id, input: $input) "
    "{ success issue { id identifier title url archivedAt state { name } } } }"
)
_M_ISSUE_ARCHIVE = (
    "mutation($id: String!) { issueArchive(id: $id) "
    "{ success entity { id identifier title } } }"
)
_M_COMMENT_CREATE = (
    "mutation($input: CommentCreateInput!) { commentCreate(input: $input) "
    "{ success comment { id body createdAt updatedAt user { id name } } } }"
)
_Q_ISSUE_COMMENTS = (
    "query($id: String!, $first: Int!, $after: String) { issue(id: $id) { id "
    "comments(first: $first, after: $after) { nodes { id body createdAt updatedAt "
    "user { id name } parent { id } } pageInfo { hasNextPage endCursor } } } }"
)

_PROJECT_FIELDS = "id name description progress startDate targetDate url createdAt updatedAt"
_Q_PROJECTS = (
    "query($first: Int!, $after: String) { projects(first: $first, after: $after) "
    "{ nodes { " + _PROJECT_FIELDS + " } pageInfo { hasNextPage endCursor } } }"
)
_Q_PROJECT = "query($id: String!) { project(id: $id) { " + _PROJECT_FIELDS + " } }"
_M_PROJECT_CREATE = (
    "mutation($input: ProjectCreateInput!) { projectCreate(input: $input) "
    "{ success project { id name url } } }"
)

_Q_CYCLES = (
    "query($first: Int!, $after: String, $filter: CycleFilter) { "
    "cycles(first: $first, after: $after, filter: $filter) "
    "{ nodes { id name number startsAt endsAt progress completedAt team { id key name } } "
    "pageInfo { hasNextPage endCursor } } }"
)
_Q_WORKFLOW_STATES = (
    "query($first: Int!, $after: String, $filter: WorkflowStateFilter) { "
    "workflowStates(first: $first, after: $after, filter: $filter) "
    "{ nodes { id name type color position team { id key name } } "
    "pageInfo { hasNextPage endCursor } } }"
)
_Q_LABELS = (
    "query($first: Int!, $after: String, $filter: IssueLabelFilter) { "
    "issueLabels(first: $first, after: $after, filter: $filter) "
    "{ nodes { id name color description team { id key name } } "
    "pageInfo { hasNextPage endCursor } } }"
)
_M_LABEL_CREATE = (
    "mutation($input: IssueLabelCreateInput!) { issueLabelCreate(input: $input) "
    "{ success issueLabel { id name color } } }"
)
_M_ISSUE_ADD_LABEL = (
    "mutation($id: String!, $labelId: String!) { "
    "issueUpdate(id: $id, input: { addedLabelIds: [$labelId] }) "
    "{ success issue { id identifier labels { nodes { id name color } } } } }"
)
_Q_ISSUE_RELATIONS = (
    "query($id: String!, $first: Int!, $after: String) { issue(id: $id) { id "
    "relations(first: $first, after: $after) { nodes { id type createdAt "
    "relatedIssue { id identifier title state { name } } } "
    "pageInfo { hasNextPage endCursor } } } }"
)


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class LinearPlugin(MCPPlugin):
    """Linear connector backed by one stored personal API key."""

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
        if self._api_key() is None:
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return ConnectResult(status=Status.NOT_CONNECTED, message="No API key.")
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored Linear API key.",
            Status.AUTH_EXPIRED: "Linear rejected the API key.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "Linear is unavailable.")
        )

    def ping(self) -> Status:
        if self._api_key() is None:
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
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return ToolResult.failure(_NOT_FOUND, f"Unknown tool: {name}")
        try:
            return ToolResult.success(handler(args))
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)

    # --- credential / connection helpers ------------------------------

    def _api_key(self) -> str | None:
        value = self.ctx.secrets.get(CORE_API_KEY)
        if not isinstance(value, str) or not value:
            return None
        if "\r" in value or "\n" in value:
            return None
        return value

    def _require_key(self) -> str:
        key = self._api_key()
        if key is None:
            raise _Fail(_AUTH_EXPIRED, "No Linear API key is stored. Connect the plugin.")
        return key

    def _probe(self) -> Status:
        key = self._api_key()
        if key is None:
            return Status.NOT_CONNECTED
        try:
            response = _graphql(
                _Q_VIEWER, api_key=key, url=_graphql_url(), timeout=PROBE_TIMEOUT
            )
            code = int(response.status_code)
        except requests.RequestException:
            return Status.ERROR
        if code in (401, 403):
            return Status.AUTH_EXPIRED
        if not 200 <= code < 300:
            return Status.ERROR
        payload = _decode_payload(response)
        if payload is None or payload.get("errors") or not isinstance(payload.get("data"), dict):
            return Status.ERROR
        return Status.CONNECTED

    # --- upstream plumbing --------------------------------------------

    def _call(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        key = self._require_key()
        try:
            response = _graphql(
                query, variables, api_key=key, url=_graphql_url(), timeout=HTTP_TIMEOUT
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "The Linear API is unavailable.", True) from exc
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code, payload)
        if payload is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Linear returned an invalid response.", True)
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            raise _graphql_error_failure(errors)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "Linear returned no data.", True)
        return data

    # --- connection / user tools --------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        viewer = _dig(self._call(_Q_WHOAMI), "viewer")
        return {"user": viewer if isinstance(viewer, dict) else None}

    def _tool_list_teams(self, args: dict[str, Any]) -> dict[str, Any]:
        first, after = _pagination(args)
        data = self._call(_Q_TEAMS, {"first": first, "after": after})
        return _connection_page(data.get("teams"))

    def _tool_get_team(self, args: dict[str, Any]) -> dict[str, Any]:
        team_id = _req_id(args, "team_id")
        team = self._call(_Q_TEAM, {"id": team_id}).get("team")
        if not isinstance(team, dict):
            raise _Fail(_NOT_FOUND, "No Linear team with that id is visible to this key.")
        return {"team": team}

    def _tool_list_users(self, args: dict[str, Any]) -> dict[str, Any]:
        first, after = _pagination(args)
        data = self._call(_Q_USERS, {"first": first, "after": after})
        return _connection_page(data.get("users"))

    def _tool_get_user(self, args: dict[str, Any]) -> dict[str, Any]:
        user_id = _req_id(args, "user_id")
        user = self._call(_Q_USER, {"id": user_id}).get("user")
        if not isinstance(user, dict):
            raise _Fail(_NOT_FOUND, "No Linear user with that id is visible to this key.")
        return {"user": user}

    # --- issue tools --------------------------------------------------

    def _tool_list_issues(self, args: dict[str, Any]) -> dict[str, Any]:
        first, after = _pagination(args)
        variables: dict[str, Any] = {"first": first, "after": after}
        filter_obj = _obj_arg(args, "filter")
        if filter_obj is not None:
            variables["filter"] = filter_obj
        variables["includeArchived"] = _bool_arg(args, "include_archived", False)
        data = self._call(_Q_ISSUES, variables)
        return _connection_page(data.get("issues"))

    def _tool_get_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        issue_id = _req_id(args, "issue_id")
        issue = self._call(_Q_ISSUE, {"id": issue_id}).get("issue")
        if not isinstance(issue, dict):
            raise _Fail(_NOT_FOUND, "No Linear issue with that id is visible to this key.")
        return {"issue": issue}

    def _tool_create_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        issue: dict[str, Any] = {
            "title": _req_str(args, "title", max_len=500),
            "teamId": _req_id(args, "team_id"),
        }
        description = _opt_str(args, "description", max_len=50_000)
        if description is not None:
            issue["description"] = description
        for arg, field in (
            ("assignee_id", "assigneeId"),
            ("state_id", "stateId"),
            ("project_id", "projectId"),
            ("cycle_id", "cycleId"),
            ("parent_id", "parentId"),
        ):
            value = _opt_id(args, arg)
            if value is not None:
                issue[field] = value
        priority = _opt_int(args, "priority", lo=0, hi=4)
        if priority is not None:
            issue["priority"] = priority
        estimate = _opt_int(args, "estimate", lo=0, hi=1_000_000)
        if estimate is not None:
            issue["estimate"] = estimate
        due = _opt_date(args, "due_date")
        if due is not None:
            issue["dueDate"] = due
        labels = _str_list(args, "label_ids", max_items=50)
        if labels is not None:
            issue["labelIds"] = labels
        payload = _mutation_payload(
            self._call(_M_ISSUE_CREATE, {"input": issue}).get("issueCreate"),
            "issueCreate",
        )
        return {"issue": payload.get("issue")}

    def _tool_update_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        issue_id = _req_id(args, "issue_id")
        issue: dict[str, Any] = {}
        title = _opt_str(args, "title", max_len=500)
        if title is not None:
            issue["title"] = title
        description = _opt_str(args, "description", max_len=50_000)
        if description is not None:
            issue["description"] = description
        for arg, field in (
            ("state_id", "stateId"),
            ("assignee_id", "assigneeId"),
            ("project_id", "projectId"),
            ("cycle_id", "cycleId"),
        ):
            value = _opt_id(args, arg)
            if value is not None:
                issue[field] = value
        priority = _opt_int(args, "priority", lo=0, hi=4)
        if priority is not None:
            issue["priority"] = priority
        estimate = _opt_int(args, "estimate", lo=0, hi=1_000_000)
        if estimate is not None:
            issue["estimate"] = estimate
        due = _opt_date(args, "due_date")
        if due is not None:
            issue["dueDate"] = due
        if not issue:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one field to update.")
        payload = _mutation_payload(
            self._call(_M_ISSUE_UPDATE, {"id": issue_id, "input": issue}).get("issueUpdate"),
            "issueUpdate",
        )
        return {"issue": payload.get("issue")}

    def _tool_archive_issue(self, args: dict[str, Any]) -> dict[str, Any]:
        issue_id = _req_id(args, "issue_id")
        payload = _mutation_payload(
            self._call(_M_ISSUE_ARCHIVE, {"id": issue_id}).get("issueArchive"),
            "issueArchive",
        )
        return {"archived": True, "issue": payload.get("entity")}

    # --- comment tools ------------------------------------------------

    def _tool_create_comment(self, args: dict[str, Any]) -> dict[str, Any]:
        comment: dict[str, Any] = {
            "issueId": _req_id(args, "issue_id"),
            "body": _req_str(args, "body", max_len=50_000),
        }
        parent_id = _opt_id(args, "parent_id")
        if parent_id is not None:
            comment["parentId"] = parent_id
        payload = _mutation_payload(
            self._call(_M_COMMENT_CREATE, {"input": comment}).get("commentCreate"),
            "commentCreate",
        )
        return {"comment": payload.get("comment")}

    def _tool_list_comments(self, args: dict[str, Any]) -> dict[str, Any]:
        issue_id = _req_id(args, "issue_id")
        first, after = _pagination(args)
        data = self._call(_Q_ISSUE_COMMENTS, {"id": issue_id, "first": first, "after": after})
        issue = data.get("issue")
        if not isinstance(issue, dict):
            raise _Fail(_NOT_FOUND, "No Linear issue with that id is visible to this key.")
        return _connection_page(issue.get("comments"))

    # --- project tools ------------------------------------------------

    def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        first, after = _pagination(args)
        data = self._call(_Q_PROJECTS, {"first": first, "after": after})
        return _connection_page(data.get("projects"))

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project_id = _req_id(args, "project_id")
        project = self._call(_Q_PROJECT, {"id": project_id}).get("project")
        if not isinstance(project, dict):
            raise _Fail(_NOT_FOUND, "No Linear project with that id is visible to this key.")
        return {"project": project}

    def _tool_create_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project: dict[str, Any] = {"name": _req_str(args, "name", max_len=255)}
        description = _opt_str(args, "description", max_len=50_000)
        if description is not None:
            project["description"] = description
        start = _opt_date(args, "start_date")
        if start is not None:
            project["startDate"] = start
        target = _opt_date(args, "target_date")
        if target is not None:
            project["targetDate"] = target
        team_ids = _str_list(args, "team_ids", max_items=50)
        if team_ids is None:
            raise _Fail(_INVALID_ARGUMENTS, "'team_ids' is required.")
        project["teamIds"] = team_ids
        lead_id = _opt_id(args, "lead_id")
        if lead_id is not None:
            project["leadId"] = lead_id
        payload = _mutation_payload(
            self._call(_M_PROJECT_CREATE, {"input": project}).get("projectCreate"),
            "projectCreate",
        )
        return {"project": payload.get("project")}

    # --- cycles / states / labels -------------------------------------

    def _team_filter(self, args: dict[str, Any]) -> dict[str, Any] | None:
        team_id = _opt_id(args, "team_id")
        if team_id is None:
            return None
        return {"team": {"id": {"eq": team_id}}}

    def _tool_list_cycles(self, args: dict[str, Any]) -> dict[str, Any]:
        first, after = _pagination(args)
        variables: dict[str, Any] = {"first": first, "after": after}
        team_filter = self._team_filter(args)
        if team_filter is not None:
            variables["filter"] = team_filter
        data = self._call(_Q_CYCLES, variables)
        return _connection_page(data.get("cycles"))

    def _tool_list_workflow_states(self, args: dict[str, Any]) -> dict[str, Any]:
        first, after = _pagination(args)
        variables: dict[str, Any] = {"first": first, "after": after}
        team_filter = self._team_filter(args)
        if team_filter is not None:
            variables["filter"] = team_filter
        data = self._call(_Q_WORKFLOW_STATES, variables)
        return _connection_page(data.get("workflowStates"))

    def _tool_list_labels(self, args: dict[str, Any]) -> dict[str, Any]:
        first, after = _pagination(args)
        variables: dict[str, Any] = {"first": first, "after": after}
        team_filter = self._team_filter(args)
        if team_filter is not None:
            variables["filter"] = team_filter
        data = self._call(_Q_LABELS, variables)
        return _connection_page(data.get("issueLabels"))

    def _tool_create_label(self, args: dict[str, Any]) -> dict[str, Any]:
        label: dict[str, Any] = {"name": _req_str(args, "name", max_len=255)}
        color = _opt_str(args, "color", max_len=32)
        if color is not None:
            label["color"] = color
        description = _opt_str(args, "description", max_len=500)
        if description is not None:
            label["description"] = description
        team_id = _opt_id(args, "team_id")
        if team_id is not None:
            label["teamId"] = team_id
        payload = _mutation_payload(
            self._call(_M_LABEL_CREATE, {"input": label}).get("issueLabelCreate"),
            "issueLabelCreate",
        )
        return {"label": payload.get("issueLabel")}

    def _tool_add_issue_label(self, args: dict[str, Any]) -> dict[str, Any]:
        issue_id = _req_id(args, "issue_id")
        label_id = _req_id(args, "label_id")
        payload = _mutation_payload(
            self._call(_M_ISSUE_ADD_LABEL, {"id": issue_id, "labelId": label_id}).get(
                "issueUpdate"
            ),
            "issueUpdate",
        )
        return {"issue": payload.get("issue")}

    # --- relations / search -------------------------------------------

    def _tool_list_issue_relations(self, args: dict[str, Any]) -> dict[str, Any]:
        issue_id = _req_id(args, "issue_id")
        first, after = _pagination(args)
        data = self._call(_Q_ISSUE_RELATIONS, {"id": issue_id, "first": first, "after": after})
        issue = data.get("issue")
        if not isinstance(issue, dict):
            raise _Fail(_NOT_FOUND, "No Linear issue with that id is visible to this key.")
        return _connection_page(issue.get("relations"))

    def _tool_search_issues(self, args: dict[str, Any]) -> dict[str, Any]:
        term = _req_str(args, "term", max_len=500)
        first, after = _pagination(args)
        variables = {
            "term": term,
            "first": first,
            "after": after,
            "includeArchived": _bool_arg(args, "include_archived", False),
        }
        data = self._call(_Q_SEARCH_ISSUES, variables)
        return _connection_page(data.get("issues"))
