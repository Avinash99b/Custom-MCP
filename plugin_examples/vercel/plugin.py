"""Vercel connector plugin (access token auth).

The host loads this module as the isolated package ``mcp_plugin_vercel`` and
resolves ``VercelPlugin`` from the manifest entry ``plugin:VercelPlugin``. It
advertises only ``api_key`` auth: the owner supplies one Vercel **access token**,
the core stores it at ``core.api_key`` and this plugin sends it as

* ``Authorization: Bearer <token>`` and
* ``Accept: application/json``

to the Vercel REST API (``https://api.vercel.com``). The base URL can be
overridden with ``CUSTOM_MCP_VERCEL_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through :func:`_request` so tests can
  monkeypatch exactly one symbol, and every call has a finite timeout.
* Many endpoints accept ``teamId`` (or a team slug) to scope the request to a
  team; the relevant tools take an optional ``team_id`` argument and append it
  as the ``teamId`` query parameter. The access token is never placed in a query
  string.
* User supplied values used in a URL path are validated against a strict regex
  and quoted with ``urllib.parse.quote(value, safe="")``.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool` turns
  them into ``ToolResult.failure``. No access token is ever put in a result, log
  line, description, schema or storage value.
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
"""

from __future__ import annotations

import json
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
BASE_URL_ENV = "CUSTOM_MCP_VERCEL_BASE_URL"
DEFAULT_BASE_URL = "https://api.vercel.com"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
#: Deployment creation is a heavier, side-effecting call, but still below the
#: host's 30 s tool budget so the worker is not abandoned mid-request.
CREATE_DEPLOYMENT_TIMEOUT = 25.0
PROBE_TIMEOUT = 5.0

#: Vercel list pagination bounds (the API caps most lists at 100).
DEFAULT_LIMIT = 20
MAX_LIMIT = 100

#: Keep one tool result bounded so it cannot flood the caller.
MAX_OUTPUT_CHARS = 150_000

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"

#: Vercel identifiers. Team ids/slugs are ``team_...`` or a slug.
_SLUG_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
#: Project ids/names (``prj_...`` or the project name).
_PROJECT_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
#: Deployment ids (``dpl_...``) or a deployment URL hostname.
_DEPLOY_RE = re.compile(r"[A-Za-z0-9._-]{1,200}")
#: Environment variable ids.
_ENV_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
#: Environment variable names.
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,255}")
#: Domain names.
_DOMAIN_RE = re.compile(r"[A-Za-z0-9.-]{1,253}")

_ENV_TYPES = ("system", "secret", "encrypted", "plain", "sensitive")
_ENV_TARGETS = ("production", "preview", "development")
_DEPLOY_STATES = ("BUILDING", "ERROR", "INITIALIZING", "QUEUED", "READY", "CANCELED")
_DEPLOY_TARGETS = ("production", "preview")
_EVENT_DIRECTIONS = ("forward", "backward")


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
    """Return the Vercel API base URL without a trailing slash."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


def _url(path: str) -> str:
    """Join the current base URL with an API path."""
    return f"{_base_url()}{path}"


def _headers(token: str) -> dict[str, str]:
    """Return the upstream headers carrying the bearer credential."""
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }


def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    json: Any = None,
    timeout: float = HTTP_TIMEOUT,
) -> requests.Response:
    """Perform one upstream HTTP call.

    Every network call in this plugin funnels through this single helper so a
    test can monkeypatch it without touching ``requests`` itself. Path segments
    are quoted, and query parameters are handed to ``requests`` for encoding.
    """
    return requests.request(
        method,
        url,
        params=params,
        json=json,
        headers=headers,
        timeout=timeout,
    )


def _decode_payload(response: Any) -> Any:
    """Return the JSON body, or ``None`` when it is missing/malformed."""
    try:
        return response.json()
    except ValueError:
        return None


def _raise_for_status(code: int) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Vercel rejected the access token, or it cannot access this resource.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Vercel resource was not found.")
    if code == 409:
        raise _Fail(_CONFLICT, "Vercel reported a conflict for this resource.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Vercel API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Vercel API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"Vercel returned an unexpected status ({code}).")


def _quote(value: str) -> str:
    """Quote one URL path segment so it cannot reshape the request."""
    return quote(value, safe="")


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------


def _reject_control(value: str, key: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must not contain control characters.")


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 200) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    _reject_control(value, key)
    return value


def _opt_str(args: dict[str, Any], key: str, *, max_len: int = 200) -> str | None:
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


def _raw_str(args: dict[str, Any], key: str, *, max_len: int = 65536) -> str | None:
    """Return a string argument unchanged (empty strings allowed)."""
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    _reject_control(value, key)
    return value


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


def _int_arg(
    args: dict[str, Any],
    key: str,
    default: int | None = None,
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


def _limit_arg(args: dict[str, Any], *, default: int = DEFAULT_LIMIT, cap: int = MAX_LIMIT) -> int:
    value = args.get("limit", default)
    if value is None:
        value = default
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be an integer.")
    if value < 1:
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be at least 1.")
    return min(value, cap)


def _ts_arg(args: dict[str, Any], key: str) -> str | int | None:
    """Return a Vercel ``from``/``until``/``since`` cursor (ms epoch or string)."""
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a timestamp string or integer.")
    if isinstance(value, str):
        if len(value) > 40:
            raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most 40 characters.")
        _reject_control(value, key)
    return value


def _team_arg(args: dict[str, Any], *, required: bool = False) -> str | None:
    value = (
        _req_str(args, "team_id", max_len=100)
        if required
        else _opt_str(args, "team_id", max_len=100)
    )
    if value is None:
        return None
    if _SLUG_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, "'team_id' must be a Vercel team id or slug.")
    return value


def _with_team(params: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    team = _team_arg(args)
    if team is not None:
        params["teamId"] = team
    return params


def _team_params(args: dict[str, Any]) -> dict[str, Any] | None:
    team = _team_arg(args)
    return {"teamId": team} if team is not None else None


def _obj_arg(args: dict[str, Any], key: str, *, required: bool = False) -> dict[str, Any] | None:
    value = args.get(key)
    if value is None:
        if required:
            raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a JSON object.")
        return None
    if not isinstance(value, dict):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a JSON object.")
    if required and not value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty JSON object.")
    return value


def _str_map_arg(args: dict[str, Any], key: str) -> dict[str, str] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a JSON object of string values.")
    out: dict[str, str] = {}
    for name, item in value.items():
        if not isinstance(name, str) or not name or not isinstance(item, str):
            raise _Fail(
                _INVALID_ARGUMENTS, f"'{key}' must map non-empty strings to strings."
            )
        _reject_control(name, key)
        _reject_control(item, key)
        out[name] = item
    return out or None


def _str_array_arg(
    args: dict[str, Any],
    key: str,
    *,
    allowed: tuple[str, ...] | None = None,
    max_items: int = 50,
) -> list[str] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty array of strings.")
    if len(value) > max_items:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must hold at most {max_items} items.")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an array of non-empty strings.")
        if allowed is not None and item not in allowed:
            raise _Fail(
                _INVALID_ARGUMENTS, f"'{key}' values must be one of: {', '.join(allowed)}."
            )
        out.append(item)
    return out


def _project_arg(args: dict[str, Any], key: str = "project_id") -> str:
    value = _req_str(args, key, max_len=100)
    if _PROJECT_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Vercel project id or name.",
        )
    return value


def _opt_project_arg(args: dict[str, Any], key: str = "project_id") -> str | None:
    value = _opt_str(args, key, max_len=100)
    if value is None:
        return None
    if _PROJECT_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a Vercel project id or name.")
    return value


def _deployment_arg(args: dict[str, Any], key: str = "deployment_id") -> str:
    value = _req_str(args, key, max_len=200)
    if _DEPLOY_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Vercel deployment id or URL.",
        )
    return value


def _env_id_arg(args: dict[str, Any], key: str = "env_id") -> str:
    value = _req_str(args, key, max_len=100)
    if _ENV_ID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a Vercel environment variable id.")
    return value


def _env_key_arg(args: dict[str, Any], key: str = "key") -> str:
    value = _req_str(args, key, max_len=256)
    if _ENV_KEY_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a valid environment variable name.")
    return value


def _domain_arg(args: dict[str, Any], key: str = "domain") -> str:
    value = _req_str(args, key, max_len=253)
    if (
        _DOMAIN_RE.fullmatch(value) is None
        or value.startswith(".")
        or value.endswith(".")
        or ".." in value
    ):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a domain name.")
    return value


def _files_arg(args: dict[str, Any]) -> list[dict[str, str]] | None:
    value = args.get("files")
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise _Fail(_INVALID_ARGUMENTS, "'files' must be a non-empty array.")
    if len(value) > 100:
        raise _Fail(_INVALID_ARGUMENTS, "'files' must hold at most 100 items.")
    out: list[dict[str, str]] = []
    for item in value:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("file"), str)
            or not isinstance(item.get("data"), str)
        ):
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Each 'files' item must be an object with string 'file' and 'data'.",
            )
        out.append({"file": item["file"], "data": item["data"]})
    return out


# --------------------------------------------------------------------------
# Response shaping helpers
# --------------------------------------------------------------------------


def _extract(payload: Any, wrapper_key: str) -> dict[str, Any]:
    """Return a single resource object from a direct or wrapped body."""
    if isinstance(payload, dict):
        inner = payload.get(wrapper_key)
        if isinstance(inner, dict):
            return inner
        return payload
    raise _Fail(
        _UPSTREAM_UNAVAILABLE, "Vercel returned an unexpected response shape.", True
    )


def _list_result(payload: Any, wrapper_key: str, output_key: str, limit: int) -> dict[str, Any]:
    """Shape a Vercel list body into ``{output_key, count, pagination?}``."""
    pagination: Any = None
    if isinstance(payload, dict):
        raw = payload.get(wrapper_key)
        if not isinstance(raw, list):
            raw = payload.get("items")
        items = list(raw) if isinstance(raw, list) else []
        pagination = payload.get("pagination")
    elif isinstance(payload, list):
        items = list(payload)
    else:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "Vercel returned an unexpected list shape.", True)
    shown = items[:limit]
    result: dict[str, Any] = {output_key: shown, "count": len(shown)}
    if len(items) > len(shown):
        result["truncated"] = True
    if isinstance(pagination, dict):
        result["pagination"] = pagination
    return result


def _bound(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = json.dumps(payload, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Use a smaller limit or narrow the request.",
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


def _e(desc: str, values: tuple[str, ...], **extra: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc, **extra}


def _team_prop() -> dict[str, Any]:
    return _s(
        "Optional Vercel team id or slug to scope the request to a team "
        "(sent as the teamId query parameter).",
        maxLength=100,
    )


def _limit_prop() -> dict[str, Any]:
    return _i(
        f"Maximum items to return (default {DEFAULT_LIMIT}, max {MAX_LIMIT}).",
        minimum=1,
        maximum=MAX_LIMIT,
        default=DEFAULT_LIMIT,
    )


def _ts_prop(desc: str) -> dict[str, Any]:
    return {
        "type": ["string", "integer"],
        "description": desc,
        "maxLength": 40,
    }


def _project_id_prop(desc: str = "Vercel project id or name.") -> dict[str, Any]:
    return _s(desc, minLength=1, maxLength=100)


def _deployment_id_prop() -> dict[str, Any]:
    return _s(
        "Vercel deployment id (e.g. 'dpl_abc123') or deployment URL.",
        minLength=1,
        maxLength=200,
    )


def _env_id_prop() -> dict[str, Any]:
    return _s(
        "Vercel environment variable id (from list_env_vars).",
        minLength=1,
        maxLength=100,
    )


def _domain_prop(desc: str = "Domain name, e.g. 'www.example.com'.") -> dict[str, Any]:
    return _s(desc, minLength=1, maxLength=253)


def _target_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "enum": list(_ENV_TARGETS)},
        "minItems": 1,
        "maxItems": 3,
        "description": "Deployment targets the variable applies to.",
    }


def _project_fields() -> dict[str, Any]:
    return {
        "framework": _s("Framework preset, e.g. 'nextjs'.", maxLength=100),
        "build_command": _s("Build command override.", maxLength=500),
        "install_command": _s("Install command override.", maxLength=500),
        "output_directory": _s("Output directory override.", maxLength=500),
        "root_directory": _s("Root directory override.", maxLength=500),
        "git_repository": _o(
            "Git repository to link, e.g. {\"type\":\"github\",\"repo\":\"org/name\"}."
        ),
        "environment_variables": _o(
            "Environment variables as a JSON object of name -> value strings."
        ),
    }


def _apply_project_body(body: dict[str, Any], args: dict[str, Any]) -> None:
    for arg, field in (
        ("framework", "framework"),
        ("build_command", "buildCommand"),
        ("install_command", "installCommand"),
        ("output_directory", "outputDirectory"),
        ("root_directory", "rootDirectory"),
    ):
        value = _opt_str(args, arg, max_len=500)
        if value is not None:
            body[field] = value
    repo = _obj_arg(args, "git_repository")
    if repo is not None:
        body["gitRepository"] = repo
    env = _str_map_arg(args, "environment_variables")
    if env is not None:
        # Vercel requires a `target` per environment variable.
        body["environmentVariables"] = [
            {"key": name, "value": value, "target": list(_ENV_TARGETS)}
            for name, value in env.items()
        ]


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_ToolSpec, ...] = (
    _ToolSpec(
        "whoami",
        "Report the auth mode, whether a Vercel access token is stored, and the "
        "last known connection state. Never returns any part of the token.",
        dict,
    ),
    _ToolSpec(
        "list_teams",
        "List the Vercel teams visible to the access token. Paginate with limit "
        f"(max {MAX_LIMIT}).",
        lambda: {"limit": _limit_prop(), "team_id": _team_prop()},
    ),
    _ToolSpec(
        "get_team",
        "Get one Vercel team by id or slug: name, slug, member count and plan.",
        lambda: {"team_id": _team_prop()},
        ("team_id",),
    ),
    _ToolSpec(
        "list_projects",
        "List Vercel projects. Filter by name substring with search; paginate "
        "with limit (max 100) and the from/until cursor parameters.",
        lambda: {
            "limit": _limit_prop(),
            "from": _ts_prop("Pagination cursor (ms epoch or ISO timestamp)."),
            "until": _ts_prop("Only return projects up to this time (ms epoch)."),
            "search": _s("Optional project name substring filter.", maxLength=200),
            "team_id": _team_prop(),
        },
    ),
    _ToolSpec(
        "get_project",
        "Get one Vercel project by id or name: framework, build settings, git "
        "link and latest deployment info.",
        lambda: {"project_id": _project_id_prop(), "team_id": _team_prop()},
        ("project_id",),
    ),
    _ToolSpec(
        "create_project",
        "Create a Vercel project. 'name' is required; optionally set the "
        "framework, build/install/output/root settings, a linked git repository "
        "and initial environment variables.",
        lambda: {
            "name": _s("Project name.", maxLength=100),
            **_project_fields(),
            "team_id": _team_prop(),
        },
        ("name",),
    ),
    _ToolSpec(
        "update_project",
        "Update a Vercel project's settings (name, framework, build/install/"
        "output/root, git link, environment variables). Provide at least one "
        "field.",
        lambda: {"project_id": _project_id_prop(), **_project_fields(), "team_id": _team_prop()},
        ("project_id",),
    ),
    _ToolSpec(
        "delete_project",
        "DESTRUCTIVE: permanently delete a Vercel project and all of its "
        "deployments, domains and environment variables. This cannot be undone.",
        lambda: {"project_id": _project_id_prop(), "team_id": _team_prop()},
        ("project_id",),
    ),
    _ToolSpec(
        "list_deployments",
        "List Vercel deployments, newest first. Filter by project, state and "
        "target; paginate with limit (max 100) and the until/since cursors.",
        lambda: {
            "project_id": _project_id_prop("Optional project id or name to filter by."),
            "state": _e("Optional deployment state filter.", _DEPLOY_STATES),
            "target": _e("Optional deployment target filter.", _DEPLOY_TARGETS),
            "limit": _limit_prop(),
            "until": _ts_prop("Only return deployments before this time (ms epoch)."),
            "since": _ts_prop("Only return deployments after this time (ms epoch)."),
            "team_id": _team_prop(),
        },
    ),
    _ToolSpec(
        "get_deployment",
        "Get one Vercel deployment by id or URL: state, target, url, git "
        "metadata and build info.",
        lambda: {"deployment_id": _deployment_id_prop(), "team_id": _team_prop()},
        ("deployment_id",),
    ),
    _ToolSpec(
        "create_deployment",
        "DESTRUCTIVE: create and start a real Vercel deployment from a git "
        "source or inline files. This triggers a build and consumes build "
        "minutes; it cannot be undone (cancel_deployment stops it).",
        lambda: {
            "project": _s("Project id or name the deployment belongs to.", maxLength=100),
            "name": _s("Deployment/project name (defaults to project).", maxLength=100),
            "target": _e("Deployment target (default preview).", _DEPLOY_TARGETS),
            "git_source": _o(
                "Git source object, e.g. {\"type\":\"github\",\"repo\":\"org/name\","
                "\"ref\":\"main\"}."
            ),
            "files": {
                "type": "array",
                "minItems": 1,
                "maxItems": 100,
                "description": "Inline files as {\"file\": path, \"data\": content}.",
                "items": {
                    "type": "object",
                    "properties": {
                        "file": {"type": "string"},
                        "data": {"type": "string"},
                    },
                    "required": ["file", "data"],
                    "additionalProperties": False,
                },
            },
            "env": _o("Environment variables as a JSON object of name -> value."),
            "meta": _o("Build metadata as a JSON object."),
            "build_command": _s("Build command override.", maxLength=500),
            "install_command": _s("Install command override.", maxLength=500),
            "output_directory": _s("Output directory override.", maxLength=500),
            "root_directory": _s("Root directory override.", maxLength=500),
            "team_id": _team_prop(),
        },
        ("project",),
    ),
    _ToolSpec(
        "cancel_deployment",
        "Cancel an in-progress or queued Vercel deployment. This stops the build "
        "and may leave the project on an older version.",
        lambda: {"deployment_id": _deployment_id_prop(), "team_id": _team_prop()},
        ("deployment_id",),
    ),
    _ToolSpec(
        "delete_deployment",
        "DESTRUCTIVE: permanently delete a Vercel deployment and its associated "
        "build artifacts. This cannot be undone.",
        lambda: {"deployment_id": _deployment_id_prop(), "team_id": _team_prop()},
        ("deployment_id",),
    ),
    _ToolSpec(
        "get_deployment_events",
        "List the build/runtime events of a deployment (stdout/stderr lines). "
        "Paginate with limit (max 100) and direction (forward/backward).",
        lambda: {
            "deployment_id": _deployment_id_prop(),
            "limit": _limit_prop(),
            "direction": _e("Log direction (default forward).", _EVENT_DIRECTIONS),
            "since": _ts_prop("Only return events after this time (ms epoch)."),
            "until": _ts_prop("Only return events before this time (ms epoch)."),
            "team_id": _team_prop(),
        },
        ("deployment_id",),
    ),
    _ToolSpec(
        "list_env_vars",
        "List a project's environment variables (name, target, type and value). "
        "Returns up to 1000 (a project may hold more than the default 100).",
        lambda: {
            "project_id": _project_id_prop(),
            "limit": _i(
                "Maximum items to return (default 100, max 1000).",
                minimum=1,
                maximum=1000,
                default=100,
            ),
            "team_id": _team_prop(),
        },
        ("project_id",),
    ),
    _ToolSpec(
        "create_env_var",
        "Create a project environment variable. Provide key and value; optionally "
        "set the type (default encrypted), targets, git branch and comment.",
        lambda: {
            "project_id": _project_id_prop(),
            "key": _s("Environment variable name.", maxLength=256),
            "value": _s("Environment variable value.", maxLength=65536),
            "type": _e("Variable type (default encrypted).", _ENV_TYPES),
            "target": _target_prop(),
            "git_branch": _s("Only apply on this git branch.", maxLength=200),
            "comment": _s("Optional comment.", maxLength=500),
            "team_id": _team_prop(),
        },
        ("project_id", "key", "value"),
    ),
    _ToolSpec(
        "update_env_var",
        "Update a project environment variable by id. Provide at least one of "
        "key, value, target, git_branch or comment.",
        lambda: {
            "project_id": _project_id_prop(),
            "env_id": _env_id_prop(),
            "key": _s("New environment variable name.", maxLength=256),
            "value": _s("New value.", maxLength=65536),
            "target": _target_prop(),
            "git_branch": _s("Only apply on this git branch.", maxLength=200),
            "comment": _s("Optional comment.", maxLength=500),
            "team_id": _team_prop(),
        },
        ("project_id", "env_id"),
    ),
    _ToolSpec(
        "delete_env_var",
        "DESTRUCTIVE: permanently delete a project environment variable by id. "
        "This cannot be undone.",
        lambda: {
            "project_id": _project_id_prop(),
            "env_id": _env_id_prop(),
            "team_id": _team_prop(),
        },
        ("project_id", "env_id"),
    ),
    _ToolSpec(
        "list_domains",
        "List Vercel domains (team-level). Paginate with limit (max 100) and the "
        "since/until cursors.",
        lambda: {
            "limit": _limit_prop(),
            "since": _ts_prop("Only return domains after this time (ms epoch)."),
            "until": _ts_prop("Only return domains before this time (ms epoch)."),
            "team_id": _team_prop(),
        },
    ),
    _ToolSpec(
        "get_domain",
        "Get one Vercel domain by name: verification status, DNS records and "
        "configuration.",
        lambda: {"domain": _domain_prop(), "team_id": _team_prop()},
        ("domain",),
    ),
    _ToolSpec(
        "list_project_domains",
        "List the domains attached to a project with verification status and "
        "redirect settings.",
        lambda: {
            "project_id": _project_id_prop(),
            "limit": _limit_prop(),
            "team_id": _team_prop(),
        },
        ("project_id",),
    ),
    _ToolSpec(
        "add_project_domain",
        "Attach a domain to a project. DNS must then be pointed at Vercel before "
        "the domain verifies.",
        lambda: {
            "project_id": _project_id_prop(),
            "name": _domain_prop(),
            "git_branch": _s("Only serve this domain for a git branch.", maxLength=200),
            "redirect": _b("Redirect to another domain instead of serving."),
            "redirect_status_code": _i(
                "Redirect status code (301, 302, 307 or 308).",
                minimum=301,
                maximum=308,
            ),
            "team_id": _team_prop(),
        },
        ("project_id", "name"),
    ),
    _ToolSpec(
        "list_aliases",
        "List Vercel aliases (assigned domains for deployments). Filter by "
        "project; paginate with limit (max 100) and the from cursor.",
        lambda: {
            "limit": _limit_prop(),
            "from": _ts_prop("Pagination cursor (ms epoch)."),
            "project_id": _project_id_prop("Optional project id or name to filter by."),
            "team_id": _team_prop(),
        },
    ),
)

_TOOL_NAMES = {spec.name for spec in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class VercelPlugin(MCPPlugin):
    """Vercel connector backed by one stored Vercel access token."""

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
            return ConnectResult(status=Status.NOT_CONNECTED, message="No access token.")
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored Vercel access token.",
            Status.AUTH_EXPIRED: "Vercel rejected the access token.",
            Status.ERROR: "The Vercel API is unavailable.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "The Vercel API is unavailable.")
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
        try:
            handler = getattr(self, f"_tool_{name}")
            result = handler(args)
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)
        return ToolResult.success(_bound(result))

    # --- credential helpers ------------------------------------------

    def _api_key(self) -> str | None:
        key = self.ctx.secrets.get(CORE_API_KEY)
        return key if isinstance(key, str) and key else None

    def _require_key(self) -> str:
        key = self._api_key()
        if key is None:
            raise _Fail(_AUTH_EXPIRED, "No Vercel access token is stored. Connect the plugin.")
        if "\r" in key or "\n" in key:
            raise _Fail(_AUTH_EXPIRED, "The stored Vercel access token is invalid.")
        return key

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        key = self._api_key()
        if key is None:
            return Status.NOT_CONNECTED
        try:
            response = _request(
                "GET",
                _url("/v2/user"),
                headers=_headers(key),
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
        timeout: float = HTTP_TIMEOUT,
    ) -> Any:
        key = self._require_key()
        try:
            response = _request(
                method,
                _url(path),
                headers=_headers(key),
                params=params,
                json=json_body,
                timeout=timeout,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "The Vercel API is unavailable.", True
            ) from exc
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code)
        if payload is None:
            if allow_empty:
                return {}
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Vercel returned an invalid response.", True
            )
        return payload

    # --- tools -------------------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        key = self._api_key()
        return {
            "mode": AuthMode.API_KEY.value,
            "connected": key is not None and self._statuses.get(
                self.ctx.account_id, Status.NOT_CONNECTED
            ) is Status.CONNECTED,
            "credential_present": key is not None,
            "base_url": _base_url(),
        }

    def _tool_list_teams(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _limit_arg(args)
        params = _with_team({"limit": limit}, args)
        payload = self._call("GET", "/v2/teams", params=params)
        return _list_result(payload, "teams", "teams", limit)

    def _tool_get_team(self, args: dict[str, Any]) -> dict[str, Any]:
        team = _team_arg(args, required=True)
        payload = self._call("GET", f"/v2/teams/{_quote(team or '')}")
        return {"team": _extract(payload, "team")}

    def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _limit_arg(args)
        params: dict[str, Any] = {"limit": limit}
        for key in ("from", "until"):
            value = _ts_arg(args, key)
            if value is not None:
                params[key] = value
        search = _opt_str(args, "search", max_len=200)
        if search is not None:
            params["search"] = search
        _with_team(params, args)
        payload = self._call("GET", "/v10/projects", params=params)
        return _list_result(payload, "projects", "projects", limit)

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_arg(args)
        payload = self._call(
            "GET", f"/v9/projects/{_quote(project)}", params=_team_params(args)
        )
        return {"project": _extract(payload, "project")}

    def _tool_create_project(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"name": _req_str(args, "name", max_len=100)}
        _apply_project_body(body, args)
        payload = self._call(
            "POST", "/v11/projects", params=_team_params(args), json_body=body
        )
        return {"project": _extract(payload, "project")}

    def _tool_update_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_arg(args)
        body: dict[str, Any] = {}
        name = _opt_str(args, "name", max_len=100)
        if name is not None:
            body["name"] = name
        _apply_project_body(body, args)
        if not body:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one project field to update.")
        payload = self._call(
            "PATCH", f"/v9/projects/{_quote(project)}", params=_team_params(args), json_body=body
        )
        return {"project": _extract(payload, "project")}

    def _tool_delete_project(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_arg(args)
        self._call(
            "DELETE", f"/v9/projects/{_quote(project)}", params=_team_params(args), allow_empty=True
        )
        return {"deleted": True, "project_id": project}

    def _tool_list_deployments(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _limit_arg(args)
        params: dict[str, Any] = {"limit": limit}
        project = _opt_project_arg(args)
        if project is not None:
            params["projectId"] = project
        if args.get("state") is not None:
            params["state"] = _enum_arg(args, "state", _DEPLOY_STATES)
        if args.get("target") is not None:
            params["target"] = _enum_arg(args, "target", _DEPLOY_TARGETS)
        for key in ("until", "since"):
            value = _ts_arg(args, key)
            if value is not None:
                params[key] = value
        _with_team(params, args)
        payload = self._call("GET", "/v6/deployments", params=params)
        return _list_result(payload, "deployments", "deployments", limit)

    def _tool_get_deployment(self, args: dict[str, Any]) -> dict[str, Any]:
        deployment = _deployment_arg(args)
        payload = self._call(
            "GET", f"/v13/deployments/{_quote(deployment)}", params=_team_params(args)
        )
        return {"deployment": _extract(payload, "deployment")}

    def _tool_create_deployment(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _req_str(args, "project", max_len=100)
        body: dict[str, Any] = {"project": project, "name": project}
        name = _opt_str(args, "name", max_len=100)
        if name is not None:
            body["name"] = name
        if args.get("target") is not None:
            body["target"] = _enum_arg(args, "target", _DEPLOY_TARGETS)
        git_source = _obj_arg(args, "git_source")
        if git_source is not None:
            body["gitSource"] = git_source
        files = _files_arg(args)
        if files is not None:
            body["files"] = files
        env = _str_map_arg(args, "env")
        if env is not None:
            body["env"] = env
        meta = _obj_arg(args, "meta")
        if meta is not None:
            body["meta"] = meta
        for arg, field in (
            ("build_command", "buildCommand"),
            ("install_command", "installCommand"),
            ("output_directory", "outputDirectory"),
            ("root_directory", "rootDirectory"),
        ):
            value = _opt_str(args, arg, max_len=500)
            if value is not None:
                body[field] = value
        payload = self._call(
            "POST",
            "/v13/deployments",
            params=_team_params(args),
            json_body=body,
            timeout=CREATE_DEPLOYMENT_TIMEOUT,
        )
        return {"deployment": _extract(payload, "deployment")}

    def _tool_cancel_deployment(self, args: dict[str, Any]) -> dict[str, Any]:
        deployment = _deployment_arg(args)
        payload = self._call(
            "PATCH",
            f"/v12/deployments/{_quote(deployment)}/cancel",
            params=_team_params(args),
            allow_empty=True,
        )
        result: dict[str, Any] = {"canceled": True, "deployment_id": deployment}
        if isinstance(payload, dict) and payload:
            result["deployment"] = _extract(payload, "deployment")
        return result

    def _tool_delete_deployment(self, args: dict[str, Any]) -> dict[str, Any]:
        deployment = _deployment_arg(args)
        self._call(
            "DELETE",
            f"/v13/deployments/{_quote(deployment)}",
            params=_team_params(args),
            allow_empty=True,
        )
        return {"deleted": True, "deployment_id": deployment}

    def _tool_get_deployment_events(self, args: dict[str, Any]) -> dict[str, Any]:
        deployment = _deployment_arg(args)
        limit = _limit_arg(args)
        params: dict[str, Any] = {"limit": limit}
        if args.get("direction") is not None:
            params["direction"] = _enum_arg(args, "direction", _EVENT_DIRECTIONS)
        for key in ("since", "until"):
            value = _ts_arg(args, key)
            if value is not None:
                params[key] = value
        _with_team(params, args)
        payload = self._call(
            "GET", f"/v3/deployments/{_quote(deployment)}/events", params=params
        )
        return _list_result(payload, "events", "events", limit)

    def _tool_list_env_vars(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_arg(args)
        limit = _limit_arg(args, default=100, cap=1000)
        payload = self._call(
            "GET", f"/v10/projects/{_quote(project)}/env", params=_team_params(args)
        )
        return _list_result(payload, "envs", "env_vars", limit)

    def _tool_create_env_var(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_arg(args)
        body: dict[str, Any] = {
            "key": _env_key_arg(args),
            "value": _req_str(args, "value", max_len=65536),
            # Vercel requires both `type` and `target`; default them so the
            # documented minimal call works.
            "type": _enum_arg(args, "type", _ENV_TYPES, "encrypted"),
            "target": _str_array_arg(args, "target", allowed=_ENV_TARGETS, max_items=3)
            or list(_ENV_TARGETS),
        }
        git_branch = _opt_str(args, "git_branch", max_len=200)
        if git_branch is not None:
            body["gitBranch"] = git_branch
        comment = _opt_str(args, "comment", max_len=500)
        if comment is not None:
            body["comment"] = comment
        payload = self._call(
            "POST",
            f"/v10/projects/{_quote(project)}/env",
            params=_team_params(args),
            json_body=body,
        )
        return {"env": _extract(payload, "env")}

    def _tool_update_env_var(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_arg(args)
        env_id = _env_id_arg(args)
        body: dict[str, Any] = {}
        if _raw_str(args, "key", max_len=256) is not None:
            body["key"] = _env_key_arg(args, "key")
        value = _raw_str(args, "value", max_len=65536)
        if value is not None:
            body["value"] = value
        target = _str_array_arg(args, "target", allowed=_ENV_TARGETS, max_items=3)
        if target is not None:
            body["target"] = target
        git_branch = _opt_str(args, "git_branch", max_len=200)
        if git_branch is not None:
            body["gitBranch"] = git_branch
        comment = _opt_str(args, "comment", max_len=500)
        if comment is not None:
            body["comment"] = comment
        if not body:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide at least one of 'key', 'value', 'target', 'git_branch' or 'comment'.",
            )
        payload = self._call(
            "PATCH",
            f"/v9/projects/{_quote(project)}/env/{_quote(env_id)}",
            params=_team_params(args),
            json_body=body,
        )
        return {"env": _extract(payload, "env")}

    def _tool_delete_env_var(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_arg(args)
        env_id = _env_id_arg(args)
        self._call(
            "DELETE",
            f"/v9/projects/{_quote(project)}/env/{_quote(env_id)}",
            params=_team_params(args),
            allow_empty=True,
        )
        return {"deleted": True, "project_id": project, "env_id": env_id}

    def _tool_list_domains(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _limit_arg(args)
        params: dict[str, Any] = {"limit": limit}
        for key in ("since", "until"):
            value = _ts_arg(args, key)
            if value is not None:
                params[key] = value
        _with_team(params, args)
        payload = self._call("GET", "/v5/domains", params=params)
        return _list_result(payload, "domains", "domains", limit)

    def _tool_get_domain(self, args: dict[str, Any]) -> dict[str, Any]:
        domain = _domain_arg(args)
        payload = self._call(
            "GET", f"/v5/domains/{_quote(domain)}", params=_team_params(args)
        )
        return {"domain": _extract(payload, "domain")}

    def _tool_list_project_domains(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_arg(args)
        limit = _limit_arg(args)
        params: dict[str, Any] = {"limit": limit}
        _with_team(params, args)
        payload = self._call(
            "GET", f"/v10/projects/{_quote(project)}/domains", params=params
        )
        return _list_result(payload, "domains", "domains", limit)

    def _tool_add_project_domain(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _project_arg(args)
        body: dict[str, Any] = {"name": _domain_arg(args, "name")}
        git_branch = _opt_str(args, "git_branch", max_len=200)
        if git_branch is not None:
            body["gitBranch"] = git_branch
        if args.get("redirect") is not None:
            body["redirect"] = _bool_arg(args, "redirect", False)
        code = _opt_int(args, "redirect_status_code", lo=301, hi=308)
        if code is not None:
            body["redirectStatusCode"] = code
        payload = self._call(
            "POST",
            f"/v10/projects/{_quote(project)}/domains",
            params=_team_params(args),
            json_body=body,
        )
        return {"domain": _extract(payload, "domain")}

    def _tool_list_aliases(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _limit_arg(args)
        params: dict[str, Any] = {"limit": limit}
        from_value = _ts_arg(args, "from")
        if from_value is not None:
            params["from"] = from_value
        project = _opt_project_arg(args)
        if project is not None:
            params["projectId"] = project
        _with_team(params, args)
        payload = self._call("GET", "/v4/aliases", params=params)
        return _list_result(payload, "aliases", "aliases", limit)
