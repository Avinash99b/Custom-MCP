"""Northflank connector plugin (API token auth).

The host loads this module as the isolated package ``mcp_plugin_northflank`` and
resolves ``NorthflankPlugin`` from the manifest entry
``plugin:NorthflankPlugin``. It advertises only ``api_key`` auth: the owner
supplies one Northflank **API token**, the core stores it at ``core.api_key`` and
this plugin sends it as ``Authorization: Bearer <token>`` (plus
``Content-Type: application/json``) to the Northflank REST API
(``https://api.northflank.com/v1``). The base URL can be overridden with
``CUSTOM_MCP_NORTHFLANK_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through :func:`_request` so tests can
  monkeypatch exactly one symbol, and every call has a finite timeout.
* Northflank nests resources under ``/projects/{projectId}/...`` and
  ``/services/{serviceId}/...``. User supplied path segments are validated
  against a strict regex *and* quoted with ``urllib.parse.quote(value, safe="")``
  so they cannot reshape the request.
* Lists use ``per_page`` / ``page`` / ``cursor`` query parameters; ``per_page``
  is bounded to ``MAX_PER_PAGE``. Upstream ``pagination`` metadata is passed
  through unchanged.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool` turns
  them into ``ToolResult.failure``. No token is ever put in a result, log line,
  description, schema or storage value.
* Secret groups carry their plaintext ``secrets`` in the API response. The
  ``list_secrets`` / ``create_secret`` tools strip that field (and any ``files``
  / ``variables`` / ``data`` siblings) and return metadata only.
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
BASE_URL_ENV = "CUSTOM_MCP_NORTHFLANK_BASE_URL"
DEFAULT_BASE_URL = "https://api.northflank.com/v1"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: Northflank pagination bounds (the API caps ``per_page`` at 100).
DEFAULT_PER_PAGE = 50
MAX_PER_PAGE = 100

#: Keep one tool result bounded so it cannot flood the caller.
MAX_OUTPUT_CHARS = 150_000
MAX_ERROR_CHARS = 300

#: A conservative path-segment pattern for project/service/job/... ids.
_SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")

_SERVICE_TYPES = ("deployment", "build", "combined")
_SECRET_TYPES = ("environment-arguments", "environment", "arguments")
_SECRET_KINDS = ("secret", "config")
#: Response fields that can carry plaintext secret material and must be dropped.
_SECRET_VALUE_KEYS = ("secrets", "variables", "files", "data")

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"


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
    """Return the Northflank API base URL without a trailing slash."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


def _url(path: str) -> str:
    """Join the current base URL with an API path."""
    return f"{_base_url()}{path}"


def _headers(token: str) -> dict[str, str]:
    """Return the upstream headers carrying the bearer credential."""
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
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
    are quoted by the caller, and query parameters are handed to ``requests``
    for encoding.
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


def _clip(text: str, limit: int = MAX_ERROR_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _safe_detail(payload: Any) -> str:
    """Return a short ``error.message`` from a Northflank error body, if any."""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return _clip(message)
    return ""


def _raise_for_status(code: int, payload: Any) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "Northflank rejected the API token, or it lacks permission for this resource.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Northflank resource was not found.")
    if code == 409:
        raise _Fail(_CONFLICT, "Northflank reported a conflict for this resource.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Northflank API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Northflank API is unavailable.", True)
    detail = _safe_detail(payload)
    suffix = f": {detail}" if detail else ""
    raise _Fail(_UPSTREAM_ERROR, f"Northflank returned status {code}{suffix}")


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


def _int_arg(
    args: dict[str, Any],
    key: str,
    default: int | None = None,
    *,
    lo: int = 0,
    hi: int = 1_000_000_000,
) -> int:
    value = args.get(key, default)
    if value is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' is required.")
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an integer between {lo} and {hi}.")
    return value


def _opt_int(args: dict[str, Any], key: str, *, lo: int = 0, hi: int = 1_000_000_000) -> int | None:
    if args.get(key) is None:
        return None
    return _int_arg(args, key, None, lo=lo, hi=hi)


def _enum_arg(
    args: dict[str, Any], key: str, allowed: tuple[str, ...], default: str | None = None
) -> str:
    value = args.get(key, default)
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}.")
    return value


def _segment(args: dict[str, Any], key: str, *, max_len: int = 63) -> str:
    """Return a validated resource-id path segment (still unquoted)."""
    value = _req_str(args, key, max_len=max_len)
    if _SEGMENT_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must match [A-Za-z0-9][A-Za-z0-9._-]{{0,62}}.",
        )
    return value


def _opt_obj(args: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, dict) or not value:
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
                _INVALID_ARGUMENTS, f"'{key}' must map non-empty names to string values."
            )
        _reject_control(name, key)
        _reject_control(item, key)
        out[name] = item
    return out or None


def _pagination_params(args: dict[str, Any]) -> dict[str, Any]:
    """Build bounded pagination query parameters (``per_page``/``page``/``cursor``)."""
    requested = _int_arg(args, "per_page", DEFAULT_PER_PAGE, lo=1, hi=1_000_000)
    per_page = min(requested, MAX_PER_PAGE)
    params: dict[str, Any] = {"per_page": per_page}
    if args.get("page") is not None:
        params["page"] = _int_arg(args, "page", None, lo=1, hi=1_000_000)
    cursor = _opt_str(args, "cursor", max_len=500)
    if cursor is not None:
        params["cursor"] = cursor
    return params


# --------------------------------------------------------------------------
# Response shaping helpers
# --------------------------------------------------------------------------


def _extract(payload: Any, key: str) -> Any:
    """Return a single resource object from a ``{data: ...}`` body."""
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            return data.get(key, data)
        return data
    raise _Fail(
        _UPSTREAM_UNAVAILABLE, "Northflank returned an unexpected response shape.", True
    )


def _list_result(payload: Any, key: str, limit: int) -> dict[str, Any]:
    """Shape a Northflank list body into ``{key, count, pagination?}``."""
    if not isinstance(payload, dict):
        raise _Fail(_UPSTREAM_UNAVAILABLE, "Northflank returned an unexpected list shape.", True)
    data = payload.get("data")
    raw = data.get(key) if isinstance(data, dict) else None
    items = list(raw) if isinstance(raw, list) else []
    shown = items[:limit]
    result: dict[str, Any] = {key: shown, "count": len(shown)}
    pagination = payload.get("pagination")
    if isinstance(pagination, dict):
        result["pagination"] = pagination
    return result


def _redact_secret(item: Any) -> Any:
    """Drop any plaintext secret payload, returning metadata only."""
    if not isinstance(item, dict):
        return item
    return {name: value for name, value in item.items() if name not in _SECRET_VALUE_KEYS}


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
# JSON-Schema helpers (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _i(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": desc, **extra}


def _o(desc: str) -> dict[str, Any]:
    return {"type": "object", "description": desc}


def _e(desc: str, values: tuple[str, ...], **extra: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc, **extra}


def _project_prop(desc: str = "Northflank project id (slug), e.g. 'my-project'.") -> dict[str, Any]:
    return _s(desc, minLength=1, maxLength=63)


def _service_prop() -> dict[str, Any]:
    return _s("Northflank service id (slug), e.g. 'my-service'.", minLength=1, maxLength=63)


def _job_prop() -> dict[str, Any]:
    return _s("Northflank job id (slug).", minLength=1, maxLength=63)


def _secret_prop() -> dict[str, Any]:
    return _s("Northflank secret group id (slug).", minLength=1, maxLength=63)


def _build_prop() -> dict[str, Any]:
    return _s("Northflank build id (see list_builds).", minLength=1, maxLength=63)


def _cluster_prop() -> dict[str, Any]:
    return _s("Northflank BYOC cluster id.", minLength=1, maxLength=63)


def _pagination_props() -> dict[str, Any]:
    return {
        "per_page": _i(
            f"Items per page (default {DEFAULT_PER_PAGE}, max {MAX_PER_PAGE}).",
            minimum=1,
            maximum=MAX_PER_PAGE,
            default=DEFAULT_PER_PAGE,
        ),
        "page": _i("Page number, 1-based, when paging numerically.", minimum=1),
        "cursor": _s("Opaque cursor from a previous response's pagination.cursor."),
    }


@dataclass(frozen=True)
class _ToolSpec:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


_TOOLS: tuple[_ToolSpec, ...] = (
    _ToolSpec(
        "whoami",
        "Report the auth mode, whether a Northflank API token is stored, and the "
        "last known connection state. Never returns any part of the token.",
        dict,
    ),
    # ---- projects ---------------------------------------------------
    _ToolSpec(
        "list_projects",
        "List Northflank projects visible to the API token. Paginate with per_page "
        f"(max {MAX_PER_PAGE}), page and/or cursor; the upstream pagination metadata "
        "is returned unchanged.",
        _pagination_props,
    ),
    _ToolSpec(
        "get_project",
        "Get one Northflank project by id: name, region/cluster, lifecycle status, "
        "and its services, jobs and addons.",
        lambda: {"project_id": _project_prop()},
        ("project_id",),
    ),
    _ToolSpec(
        "create_project",
        "Create a Northflank project. Provide a name (3-39 chars, must start with a "
        "letter) and exactly one of region (shared cloud) or cluster_id (BYOC).",
        lambda: {
            "name": _s(
                "Project name (3-39 chars, starts with a letter).",
                minLength=3,
                maxLength=39,
            ),
            "description": _s("Optional project description.", maxLength=200),
            "color": _s("Optional UI colour, e.g. '#EF233C'.", maxLength=32),
            "region": _s("Shared-cloud region id, e.g. 'europe-west' (see list_regions)."),
            "cluster_id": _cluster_prop(),
        },
        ("name",),
    ),
    _ToolSpec(
        "delete_project",
        "DESTRUCTIVE: permanently delete a Northflank project and all of its "
        "services, jobs, addons and secret groups. This cannot be undone.",
        lambda: {"project_id": _project_prop()},
        ("project_id",),
    ),
    # ---- services ---------------------------------------------------
    _ToolSpec(
        "list_services",
        "List the services in a project (deployment, build and combined services). "
        f"Paginate with per_page (max {MAX_PER_PAGE}), page and/or cursor.",
        lambda: {"project_id": _project_prop(), **_pagination_props()},
        ("project_id",),
    ),
    _ToolSpec(
        "get_service",
        "Get one service by id: type, configuration, deployment settings and status.",
        lambda: {"project_id": _project_prop(), "service_id": _service_prop()},
        ("project_id", "service_id"),
    ),
    _ToolSpec(
        "update_service",
        "Update a service's configuration via PATCH. 'service_type' selects the route "
        "('deployment', 'build' or 'combined') and 'patch' is the partial body "
        "(e.g. description, tags, billing, deployment, ports, runtimeEnvironment, "
        "healthChecks, autoscaling). Maps/arrays you send replace the whole value.",
        lambda: {
            "project_id": _project_prop(),
            "service_id": _service_prop(),
            "service_type": _e(
                "Service kind, choosing the PATCH route.", _SERVICE_TYPES
            ),
            "patch": _o("Partial service update body (non-empty)."),
        },
        ("project_id", "service_id", "service_type", "patch"),
    ),
    _ToolSpec(
        "delete_service",
        "DESTRUCTIVE: permanently delete a service and its deployments. This cannot "
        "be undone.",
        lambda: {"project_id": _project_prop(), "service_id": _service_prop()},
        ("project_id", "service_id"),
    ),
    _ToolSpec(
        "scale_service",
        "SIDE EFFECT: set the number of running instances for a service. instances=0 "
        "stops the workload. Optionally change the deployment plan and a grace period.",
        lambda: {
            "project_id": _project_prop(),
            "service_id": _service_prop(),
            "instances": _i(
                "Desired instance count (0 stops the service).", minimum=0, maximum=1000
            ),
            "deployment_plan": _s("Optional compute plan id, e.g. 'nf-compute-20'.", maxLength=100),
            "grace_period_seconds": _i(
                "Optional scale-down grace period in seconds (15-86400).",
                minimum=15,
                maximum=86400,
            ),
        },
        ("project_id", "service_id", "instances"),
    ),
    _ToolSpec(
        "pause_service",
        "SIDE EFFECT: pause a service, stopping its running deployment (causing "
        "downtime) until resume_service is called. This is Northflank's stop action.",
        lambda: {"project_id": _project_prop(), "service_id": _service_prop()},
        ("project_id", "service_id"),
    ),
    _ToolSpec(
        "resume_service",
        "SIDE EFFECT: resume a previously paused service, redeploying its workload.",
        lambda: {"project_id": _project_prop(), "service_id": _service_prop()},
        ("project_id", "service_id"),
    ),
    _ToolSpec(
        "restart_service",
        "SIDE EFFECT: restart a service's running instances (rolling restart, "
        "causing brief downtime).",
        lambda: {"project_id": _project_prop(), "service_id": _service_prop()},
        ("project_id", "service_id"),
    ),
    # ---- deployments ------------------------------------------------
    _ToolSpec(
        "list_deployments",
        "List a service's deployments newest-first, with per-deployment release type. "
        f"Paginate with per_page (max {MAX_PER_PAGE}), page and/or cursor.",
        lambda: {
            "project_id": _project_prop(),
            "service_id": _service_prop(),
            "release_type": _s("Optional release type filter.", maxLength=40),
            **_pagination_props(),
        },
        ("project_id", "service_id"),
    ),
    _ToolSpec(
        "get_deployment",
        "Get the current deployment configuration of a service.",
        lambda: {"project_id": _project_prop(), "service_id": _service_prop()},
        ("project_id", "service_id"),
    ),
    _ToolSpec(
        "deploy_service",
        "SIDE EFFECT: create/update a service's deployment, triggering a rollout. "
        "Provide at least one of: internal (deploy a Northflank build: {id, branch, "
        "buildSHA}), external (deploy a registry image: {imagePath, credentials}), "
        "docker, or buildpack (runtime config only, no new image).",
        lambda: {
            "project_id": _project_prop(),
            "service_id": _service_prop(),
            "internal": _o("Internal build ref: {\"id\",\"branch\",\"buildSHA\"}."),
            "external": _o("External image ref: {\"imagePath\",\"credentials\"}."),
            "docker": _o("Docker runtime configuration overrides."),
            "buildpack": _o("Buildpack runtime configuration overrides."),
        },
        ("project_id", "service_id"),
    ),
    # ---- builds -----------------------------------------------------
    _ToolSpec(
        "list_builds",
        "List the builds of a service (id, status, branch, sha, success, timestamps). "
        f"Paginate with per_page (max {MAX_PER_PAGE}), page and/or cursor.",
        lambda: {
            "project_id": _project_prop(),
            "service_id": _service_prop(),
            **_pagination_props(),
        },
        ("project_id", "service_id"),
    ),
    _ToolSpec(
        "get_build",
        "Get one build by id: status, success, branch, sha, image registry and timing.",
        lambda: {
            "project_id": _project_prop(),
            "service_id": _service_prop(),
            "build_id": _build_prop(),
        },
        ("project_id", "service_id", "build_id"),
    ),
    _ToolSpec(
        "trigger_build",
        "SIDE EFFECT: start a build for a service. Optionally pin a sha, branch, "
        "pull request, or pass build-settings overrides. Consumes build resources.",
        lambda: {
            "project_id": _project_prop(),
            "service_id": _service_prop(),
            "sha": _s(
                "Commit SHA to build (build services, combined services, jobs).",
                maxLength=80,
            ),
            "branch": _s("Branch to build (build services only).", maxLength=200),
            "pull_request_id": _i("Pull request id to build (build services only).", minimum=1),
            "overrides": _o("Per-build overrides object (e.g. build arguments)."),
        },
        ("project_id", "service_id"),
    ),
    _ToolSpec(
        "cancel_build",
        "DESTRUCTIVE: abort an in-progress or queued build (DELETE). The partial "
        "build output is discarded and cannot be resumed.",
        lambda: {
            "project_id": _project_prop(),
            "service_id": _service_prop(),
            "build_id": _build_prop(),
        },
        ("project_id", "service_id", "build_id"),
    ),
    # ---- jobs -------------------------------------------------------
    _ToolSpec(
        "list_jobs",
        "List the jobs (cron and manual) in a project. Paginate with per_page "
        f"(max {MAX_PER_PAGE}), page and/or cursor.",
        lambda: {"project_id": _project_prop(), **_pagination_props()},
        ("project_id",),
    ),
    _ToolSpec(
        "get_job",
        "Get one job by id: type, schedule/settings, deployment and billing config.",
        lambda: {"project_id": _project_prop(), "job_id": _job_prop()},
        ("project_id", "job_id"),
    ),
    _ToolSpec(
        "run_job",
        "SIDE EFFECT: trigger a job run now. Optionally override runtimeEnvironment, "
        "deployment or billing for this run only. Returns the created run id.",
        lambda: {
            "project_id": _project_prop(),
            "job_id": _job_prop(),
            "runtime_environment": _o("Optional runtime environment overrides."),
            "deployment": _o("Optional deployment overrides."),
            "billing": _o("Optional billing/resource overrides."),
        },
        ("project_id", "job_id"),
    ),
    _ToolSpec(
        "list_job_runs",
        "List the runs of a job, newest-first with status and timing. Paginate with "
        f"per_page (max {MAX_PER_PAGE}), page and/or cursor.",
        lambda: {
            "project_id": _project_prop(),
            "job_id": _job_prop(),
            **_pagination_props(),
        },
        ("project_id", "job_id"),
    ),
    # ---- secrets ----------------------------------------------------
    _ToolSpec(
        "list_secrets",
        "List a project's secret groups. Returns metadata only (id, name, type, "
        "priority, timestamps) — secret values are never returned. Paginate with "
        f"per_page (max {MAX_PER_PAGE}), page and/or cursor.",
        lambda: {"project_id": _project_prop(), **_pagination_props()},
        ("project_id",),
    ),
    _ToolSpec(
        "create_secret",
        "Create a project secret group. Provide name, secret_type and optionally the "
        "variable map (name -> value). The response returns metadata only; the "
        "submitted values are never echoed back.",
        lambda: {
            "project_id": _project_prop(),
            "name": _s("Secret group name.", minLength=3, maxLength=100),
            "secret_type": _e("Secret group type.", _SECRET_TYPES),
            "priority": _i(
                "Secret group priority (default 0).", minimum=0, maximum=100, default=0
            ),
            "type": _e("Secret kind (default 'secret').", _SECRET_KINDS),
            "description": _s("Optional description.", maxLength=200),
            "variables": {
                "type": "object",
                "description": "Secret variables as a name -> value string map.",
                "additionalProperties": {"type": "string"},
            },
            "restrictions": _o("Optional restrictions object."),
        },
        ("project_id", "name", "secret_type"),
    ),
    _ToolSpec(
        "delete_secret",
        "DESTRUCTIVE: permanently delete a project secret group and all of its "
        "variables. Services that reference it lose those values. Cannot be undone.",
        lambda: {"project_id": _project_prop(), "secret_id": _secret_prop()},
        ("project_id", "secret_id"),
    ),
    # ---- registries / plans / nodes / domains -----------------------
    _ToolSpec(
        "list_registries",
        "List the container registry integrations for the team. Paginate with "
        f"per_page (max {MAX_PER_PAGE}), page and/or cursor.",
        _pagination_props,
    ),
    _ToolSpec(
        "list_plans",
        "List the Northflank compute/build plans available for deployments and builds.",
        dict,
    ),
    _ToolSpec(
        "list_regions",
        "List the shared-cloud regions available when creating a project.",
        dict,
    ),
    _ToolSpec(
        "list_nodes",
        "List the nodes of a BYOC cluster. Optionally filter by node status; paginate "
        f"with per_page (max {MAX_PER_PAGE}), page and/or cursor.",
        lambda: {
            "cluster_id": _cluster_prop(),
            "status": _s("Optional node status filter.", maxLength=40),
            **_pagination_props(),
        },
        ("cluster_id",),
    ),
    _ToolSpec(
        "list_domains",
        "List the team's custom domains. Paginate with per_page (max "
        f"{MAX_PER_PAGE}), page and/or cursor.",
        _pagination_props,
    ),
)

_TOOL_NAMES = {spec.name for spec in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class NorthflankPlugin(MCPPlugin):
    """Northflank connector backed by one stored Northflank API token."""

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
            return ConnectResult(status=Status.NOT_CONNECTED, message="No API token.")
        status = self._probe()
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored Northflank API token.",
            Status.AUTH_EXPIRED: "Northflank rejected the API token.",
            Status.ERROR: "The Northflank API is unavailable.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "The Northflank API is unavailable.")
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
            raise _Fail(_AUTH_EXPIRED, "No Northflank API token is stored. Connect the plugin.")
        if "\r" in key or "\n" in key:
            raise _Fail(_AUTH_EXPIRED, "The stored Northflank API token is invalid.")
        return key

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        key = self._api_key()
        if key is None:
            return Status.NOT_CONNECTED
        try:
            response = _request(
                "GET",
                _url("/projects"),
                headers=_headers(key),
                params={"per_page": 1},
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
                _UPSTREAM_UNAVAILABLE, "The Northflank API is unavailable.", True
            ) from exc
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code, payload)
        if payload is None:
            if allow_empty:
                return {}
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "Northflank returned an invalid response.", True
            )
        return payload

    # --- path builders -----------------------------------------------

    @staticmethod
    def _project_path(args: dict[str, Any]) -> str:
        return f"/projects/{_quote(_segment(args, 'project_id'))}"

    @staticmethod
    def _service_path(args: dict[str, Any], suffix: str = "") -> str:
        project = _quote(_segment(args, "project_id"))
        service = _quote(_segment(args, "service_id"))
        return f"/projects/{project}/services/{service}{suffix}"

    @staticmethod
    def _job_path(args: dict[str, Any], suffix: str = "") -> str:
        project = _quote(_segment(args, "project_id"))
        job = _quote(_segment(args, "job_id"))
        return f"/projects/{project}/jobs/{job}{suffix}"

    # --- tools: meta / projects --------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        key = self._api_key()
        return {
            "mode": AuthMode.API_KEY.value,
            "connected": key is not None and self._statuses.get(
                self.ctx.account_id, Status.NOT_CONNECTED
            ) is Status.CONNECTED,
            "credential_present": key is not None,
        }

    def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        payload = self._call("GET", "/projects", params=params)
        return _list_result(payload, "projects", params["per_page"])

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._call("GET", self._project_path(args))
        return {"project": _extract(payload, "project")}

    def _tool_create_project(self, args: dict[str, Any]) -> dict[str, Any]:
        name = _req_str(args, "name", max_len=39)
        if len(name) < 3:
            raise _Fail(_INVALID_ARGUMENTS, "'name' must be at least 3 characters.")
        region = _opt_str(args, "region", max_len=64)
        cluster_id = _opt_str(args, "cluster_id", max_len=64)
        if (region is None) == (cluster_id is None):
            raise _Fail(_INVALID_ARGUMENTS, "Provide exactly one of 'region' or 'cluster_id'.")
        body: dict[str, Any] = {"name": name}
        description = _opt_str(args, "description", max_len=200)
        if description is not None:
            body["description"] = description
        color = _opt_str(args, "color", max_len=32)
        if color is not None:
            body["color"] = color
        if region is not None:
            body["region"] = region
        if cluster_id is not None:
            _segment(args, "cluster_id")
            body["clusterId"] = cluster_id
        payload = self._call("POST", "/projects", json_body=body)
        return {"project": _extract(payload, "project")}

    def _tool_delete_project(self, args: dict[str, Any]) -> dict[str, Any]:
        path = self._project_path(args)
        self._call("DELETE", path, allow_empty=True)
        return {"deleted": True, "project_id": args["project_id"]}

    # --- tools: services ---------------------------------------------

    def _tool_list_services(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _quote(_segment(args, "project_id"))
        params = _pagination_params(args)
        payload = self._call("GET", f"/projects/{project}/services", params=params)
        return _list_result(payload, "services", params["per_page"])

    def _tool_get_service(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._call("GET", self._service_path(args))
        return {"service": _extract(payload, "service")}

    def _tool_update_service(self, args: dict[str, Any]) -> dict[str, Any]:
        service_type = _enum_arg(args, "service_type", _SERVICE_TYPES)
        patch = _opt_obj(args, "patch")
        if patch is None:
            raise _Fail(_INVALID_ARGUMENTS, "'patch' must be a non-empty object.")
        # Northflank's update route puts the type BEFORE the service id:
        # PATCH /projects/{project}/services/{type}/{serviceId}.
        project = _quote(_segment(args, "project_id"))
        service = _quote(_segment(args, "service_id"))
        path = f"/projects/{project}/services/{service_type}/{service}"
        payload = self._call("PATCH", path, json_body=patch)
        return {"service": _extract(payload, "service")}

    def _tool_delete_service(self, args: dict[str, Any]) -> dict[str, Any]:
        path = self._service_path(args)
        self._call("DELETE", path, allow_empty=True)
        return {"deleted": True, "service_id": args["service_id"]}

    def _tool_scale_service(self, args: dict[str, Any]) -> dict[str, Any]:
        instances = _int_arg(args, "instances", None, lo=0, hi=1000)
        body: dict[str, Any] = {"instances": instances}
        plan = _opt_str(args, "deployment_plan", max_len=100)
        if plan is not None:
            body["deploymentPlan"] = plan
        grace = _opt_int(args, "grace_period_seconds", lo=15, hi=86400)
        if grace is not None:
            body["gracePeriodSeconds"] = grace
        path = self._service_path(args, "/scale")
        self._call("POST", path, json_body=body, allow_empty=True)
        return {"scaled": True, "service_id": args["service_id"], "instances": instances}

    def _service_action(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        path = self._service_path(args, f"/{action}")
        self._call("POST", path, allow_empty=True)
        return {"action": action, "service_id": args["service_id"]}

    def _tool_pause_service(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._service_action("pause", args)

    def _tool_resume_service(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._service_action("resume", args)

    def _tool_restart_service(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._service_action("restart", args)

    # --- tools: deployments ------------------------------------------

    def _tool_list_deployments(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        release_type = _opt_str(args, "release_type", max_len=40)
        if release_type is not None:
            params["releaseType"] = release_type
        payload = self._call("GET", self._service_path(args, "/deployments"), params=params)
        return _list_result(payload, "deployments", params["per_page"])

    def _tool_get_deployment(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._call("GET", self._service_path(args, "/deployment"))
        return {"deployment": _extract(payload, "deployment")}

    def _tool_deploy_service(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {}
        for arg in ("internal", "external", "docker", "buildpack"):
            obj = _opt_obj(args, arg)
            if obj is not None:
                body[arg] = obj
        if not body:
            raise _Fail(
                _INVALID_ARGUMENTS,
                "Provide at least one of 'internal', 'external', 'docker' or 'buildpack'.",
            )
        self._call(
            "POST", self._service_path(args, "/deployment"), json_body=body, allow_empty=True
        )
        return {"deployed": True, "service_id": args["service_id"]}

    # --- tools: builds -----------------------------------------------

    def _tool_list_builds(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        payload = self._call("GET", self._service_path(args, "/build"), params=params)
        return _list_result(payload, "builds", params["per_page"])

    def _tool_get_build(self, args: dict[str, Any]) -> dict[str, Any]:
        build = _quote(_segment(args, "build_id"))
        payload = self._call("GET", self._service_path(args, f"/build/{build}"))
        return {"build": _extract(payload, "build")}

    def _tool_trigger_build(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {}
        sha = _opt_str(args, "sha", max_len=80)
        if sha is not None:
            body["sha"] = sha
        branch = _opt_str(args, "branch", max_len=200)
        if branch is not None:
            body["branch"] = branch
        pull_request_id = _opt_int(args, "pull_request_id", lo=1)
        if pull_request_id is not None:
            body["pullRequestId"] = pull_request_id
        overrides = _opt_obj(args, "overrides")
        if overrides is not None:
            body["overrides"] = overrides
        payload = self._call("POST", self._service_path(args, "/build"), json_body=body)
        return {"build": _extract(payload, "build")}

    def _tool_cancel_build(self, args: dict[str, Any]) -> dict[str, Any]:
        build = _quote(_segment(args, "build_id"))
        path = self._service_path(args, f"/build/{build}")
        self._call("DELETE", path, allow_empty=True)
        return {"canceled": True, "service_id": args["service_id"], "build_id": args["build_id"]}

    # --- tools: jobs -------------------------------------------------

    def _tool_list_jobs(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _quote(_segment(args, "project_id"))
        params = _pagination_params(args)
        payload = self._call("GET", f"/projects/{project}/jobs", params=params)
        return _list_result(payload, "jobs", params["per_page"])

    def _tool_get_job(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._call("GET", self._job_path(args))
        return {"job": _extract(payload, "job")}

    def _tool_run_job(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {}
        # Upstream uses camelCase body keys and additionalProperties: false.
        for arg, key in (
            ("runtime_environment", "runtimeEnvironment"),
            ("deployment", "deployment"),
            ("billing", "billing"),
        ):
            obj = _opt_obj(args, arg)
            if obj is not None:
                body[key] = obj
        payload = self._call("POST", self._job_path(args, "/runs"), json_body=body)
        return {"run": _extract(payload, "run")}

    def _tool_list_job_runs(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        payload = self._call("GET", self._job_path(args, "/runs"), params=params)
        return _list_result(payload, "runs", params["per_page"])

    # --- tools: secrets ----------------------------------------------

    def _tool_list_secrets(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _quote(_segment(args, "project_id"))
        params = _pagination_params(args)
        payload = self._call("GET", f"/projects/{project}/secrets", params=params)
        result = _list_result(payload, "secrets", params["per_page"])
        result["secrets"] = [_redact_secret(item) for item in result.get("secrets", [])]
        return result

    def _tool_create_secret(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _quote(_segment(args, "project_id"))
        name = _req_str(args, "name", max_len=100)
        if len(name) < 3:
            raise _Fail(_INVALID_ARGUMENTS, "'name' must be at least 3 characters.")
        body: dict[str, Any] = {
            "name": name,
            "secretType": _enum_arg(args, "secret_type", _SECRET_TYPES),
            "priority": _int_arg(args, "priority", 0, lo=0, hi=100),
        }
        kind = _opt_str(args, "type", max_len=20)
        if kind is not None:
            body["type"] = _enum_arg(args, "type", _SECRET_KINDS)
        description = _opt_str(args, "description", max_len=200)
        if description is not None:
            body["description"] = description
        variables = _str_map_arg(args, "variables")
        if variables:
            body["secrets"] = {"variables": variables}
        restrictions = _opt_obj(args, "restrictions")
        if restrictions is not None:
            body["restrictions"] = restrictions
        payload = self._call("POST", f"/projects/{project}/secrets", json_body=body)
        return {"secret": _redact_secret(_extract(payload, "secret"))}

    def _tool_delete_secret(self, args: dict[str, Any]) -> dict[str, Any]:
        project = _quote(_segment(args, "project_id"))
        secret = _quote(_segment(args, "secret_id"))
        self._call("DELETE", f"/projects/{project}/secrets/{secret}", allow_empty=True)
        return {"deleted": True, "project_id": args["project_id"], "secret_id": args["secret_id"]}

    # --- tools: registries / plans / regions / nodes / domains -------

    def _tool_list_registries(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        payload = self._call("GET", "/integrations/registries", params=params)
        return _list_result(payload, "credentials", params["per_page"])

    def _tool_list_plans(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._call("GET", "/plans")
        return _list_result(payload, "plans", MAX_PER_PAGE)

    def _tool_list_regions(self, args: dict[str, Any]) -> dict[str, Any]:
        payload = self._call("GET", "/regions")
        return _list_result(payload, "regions", MAX_PER_PAGE)

    def _tool_list_nodes(self, args: dict[str, Any]) -> dict[str, Any]:
        cluster = _quote(_segment(args, "cluster_id"))
        params = _pagination_params(args)
        status = _opt_str(args, "status", max_len=40)
        if status is not None:
            params["status"] = status
        payload = self._call(
            "GET", f"/cloud-providers/clusters/{cluster}/nodes", params=params
        )
        return _list_result(payload, "nodes", params["per_page"])

    def _tool_list_domains(self, args: dict[str, Any]) -> dict[str, Any]:
        params = _pagination_params(args)
        payload = self._call("GET", "/domains", params=params)
        return _list_result(payload, "domains", params["per_page"])
