"""Supabase connector plugin (personal access token / api_key auth).

The host loads this module as the isolated package ``mcp_plugin_supabase`` and
resolves ``SupabasePlugin`` from the manifest entry
``plugin:SupabasePlugin``. It advertises only ``api_key`` auth: the owner
supplies one Supabase **personal access token** (created in the dashboard under
*Account* -> *Access Tokens*), the core stores it at ``core.api_key`` and this
plugin sends it as

* ``Authorization: Bearer <token>`` and
* ``Content-Type: application/json``

to the Supabase Management API v1 (``https://api.supabase.com/v1``). The base
URL can be overridden with ``CUSTOM_MCP_SUPABASE_BASE_URL`` (read at call time).

Secret hygiene (hard requirement)
---------------------------------
The Management API returns credential material in a few places: project API keys
(``api_key``), project secrets (``value``) and some auth-config provider fields
(``*_secret``, ``*_password``). This plugin **never** returns those values. List
and create responses are passed through :func:`_strip_sensitive`, which drops any
field whose name looks like a credential, and secret lists are reduced to names.

Design notes
------------
* Every upstream HTTP call funnels through :func:`_request` so tests can
  monkeypatch exactly one symbol, and every call has a finite timeout.
* User supplied values used in a URL path are validated against a strict regex
  and quoted with ``urllib.parse.quote(value, safe="")``.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool` turns
  them into ``ToolResult.failure``. No token is ever put in a result, log line,
  description, schema or storage value.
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

#: Environment override for the Management API base URL (read at call time).
BASE_URL_ENV = "CUSTOM_MCP_SUPABASE_BASE_URL"
DEFAULT_BASE_URL = "https://api.supabase.com/v1"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

#: Keep one tool result bounded so it cannot flood the caller.
MAX_OUTPUT_CHARS = 150_000

#: List sizes requested from the upstream when a cap is useful.
MAX_ARRAY_ITEMS = 200

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"

#: Supabase project refs are exactly 20 lowercase alphanumeric characters.
_REF_RE = re.compile(r"[a-z0-9]{20}")
#: Conservative identifier rule for organization ids/slugs, branches, key ids.
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
#: Edge function slugs.
_SLUG_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
#: Environment-variable-style secret names.
_SECRET_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")

#: Field-name fragments whose values must never be returned to the caller.
_SENSITIVE_PARTS = (
    "secret",
    "password",
    "passwd",
    "pass",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "access_key",
    "credential",
)
_SENSITIVE_EXACT = frozenset({"value", "anon_key"})

#: Compute plans the create-project API accepts.
_PLANS = ("free", "pro")
#: API-key kinds the create-key API accepts.
_API_KEY_TYPES = ("publishable", "secret")
#: Upstream's key-name rule (`^[a-z_][a-z0-9_]+$`, 4-64 chars).
_API_KEY_NAME_RE = re.compile(r"[a-z_][a-z0-9_]+")
#: Upstream reserves the `SUPABASE_` prefix for secret names.
_RESERVED_SECRET_PREFIX = "SUPABASE_"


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
    """Return the Management API base URL without a trailing slash."""
    return os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL).rstrip("/")


def _url(path: str) -> str:
    """Join the current base URL with an API path."""
    return f"{_base_url()}{path}"


def _headers(token: str) -> dict[str, str]:
    """Return the upstream headers carrying the bearer credential."""
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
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
    test can monkeypatch it without touching ``requests`` itself.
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
            "Supabase rejected the personal access token, or it cannot access "
            "this resource.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested Supabase resource was not found.")
    if code == 409:
        raise _Fail(
            _CONFLICT, "The request conflicts with the current Supabase state."
        )
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The Supabase API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The Supabase API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"Supabase returned an unexpected status ({code}).")


def _quote(value: str) -> str:
    """Quote one URL path segment so it cannot reshape the request."""
    return quote(value, safe="")


# --------------------------------------------------------------------------
# Secret hygiene
# --------------------------------------------------------------------------


def _is_sensitive_key(key: str) -> bool:
    """Return whether a response field name should never be surfaced."""
    lowered = key.lower()
    if lowered in _SENSITIVE_EXACT:
        return True
    return any(part in lowered for part in _SENSITIVE_PARTS)


def _strip_sensitive(value: Any) -> Any:
    """Recursively drop credential-looking fields from an upstream body."""
    if isinstance(value, dict):
        return {
            key: _strip_sensitive(item)
            for key, item in value.items()
            if not _is_sensitive_key(str(key))
        }
    if isinstance(value, list):
        return [_strip_sensitive(item) for item in value]
    return value


def _secret_names(items: Any) -> list[str]:
    """Extract secret names from a secret list/create response."""
    names: list[str] = []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.append(item["name"])
    return names


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------


def _reject_control(value: str, key: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must not contain control characters."
        )


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 200) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters."
        )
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
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters."
        )
    _reject_control(value, key)
    return value


def _enum_arg(
    args: dict[str, Any], key: str, allowed: tuple[str, ...], default: str | None = None
) -> str | None:
    value = args.get(key, default)
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be one of: {', '.join(allowed)}."
        )
    return value


def _ref_arg(args: dict[str, Any], key: str = "ref") -> str:
    value = _req_str(args, key, max_len=20)
    if _REF_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a Supabase project ref (20 lowercase characters).",
        )
    return value


def _id_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=64)
    if _ID_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be an id (letters, digits, '-', '_').",
        )
    return value


def _slug_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=100)
    if _SLUG_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be an edge function slug (letters, digits, '-', '_').",
        )
    return value


def _secret_name_arg(value: Any, key: str = "name") -> str:
    if not isinstance(value, str) or _SECRET_NAME_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a valid secret name (letters, digits, '_').",
        )
    if value.startswith(_RESERVED_SECRET_PREFIX):
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must not start with the reserved '{_RESERVED_SECRET_PREFIX}' prefix.",
        )
    return value


def _api_key_name_arg(value: Any, key: str = "name") -> str:
    """Validate an API-key name against upstream's lowercase rule."""
    if (
        not isinstance(value, str)
        or not 4 <= len(value) <= 64
        or _API_KEY_NAME_RE.fullmatch(value) is None
    ):
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be 4-64 lowercase letters, digits or '_' and start "
            "with a letter or '_'.",
        )
    return value


def _obj_arg(args: dict[str, Any], key: str) -> dict[str, Any]:
    value = args.get(key)
    if not isinstance(value, dict) or not value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty object.")
    return value


def _as_list(payload: Any) -> list[Any]:
    """Return a list body, accepting a couple of wrapped shapes defensively."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "items", "result", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    raise _Fail(
        _UPSTREAM_UNAVAILABLE, "The Supabase API returned an unexpected shape.", True
    )


def _extract(payload: Any, wrapper_key: str) -> dict[str, Any]:
    """Return a single resource object from a direct or wrapped body."""
    if isinstance(payload, dict):
        inner = payload.get(wrapper_key)
        if isinstance(inner, dict):
            return inner
        return payload
    raise _Fail(
        _UPSTREAM_UNAVAILABLE, "The Supabase API returned an unexpected shape.", True
    )


def _bound(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = json.dumps(payload, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Narrow the request.",
    }


# --------------------------------------------------------------------------
# JSON-Schema helpers (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _e(desc: str, values: tuple[str, ...], **extra: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc, **extra}


def _ref_prop() -> dict[str, Any]:
    return _s(
        "Supabase project ref (the 20 lowercase characters in the project URL).",
        minLength=20,
        maxLength=20,
        pattern="^[a-z0-9]{20}$",
    )


def _org_prop() -> dict[str, Any]:
    return _s(
        "Supabase organization id or slug (from list_organizations).",
        minLength=1,
        maxLength=64,
        pattern="^[A-Za-z0-9_-]{1,64}$",
    )


def _id_prop(desc: str) -> dict[str, Any]:
    return _s(desc, minLength=1, maxLength=64, pattern="^[A-Za-z0-9_-]{1,64}$")


def _secret_name_prop() -> dict[str, Any]:
    return _s(
        "Secret name (letters, digits, '_').",
        minLength=1,
        maxLength=64,
        pattern="^[A-Za-z_][A-Za-z0-9_]{0,63}$",
    )


def _secret_items_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "minItems": 1,
        "maxItems": 50,
        "description": "Secrets to create. Values are write-only and never returned.",
        "items": {
            "type": "object",
            "properties": {
                "name": _secret_name_prop(),
                "value": _s(
                    "Secret value (write-only; never stored or returned by this plugin).",
                    minLength=1,
                    maxLength=4096,
                ),
            },
            "required": ["name", "value"],
            "additionalProperties": False,
        },
    }


def _secret_names_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "minItems": 1,
        "maxItems": 50,
        "description": "Secret names to delete.",
        "items": _secret_name_prop(),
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
        "Report the auth mode, whether a Supabase personal access token is "
        "stored, and the last known connection state. Never returns any part "
        "of the token.",
        dict,
    ),
    _ToolSpec(
        "list_organizations",
        "List the Supabase organizations visible to the token (id, name).",
        dict,
    ),
    _ToolSpec(
        "list_projects",
        "List the Supabase projects visible to the token (ref, name, region, "
        "status, organization id).",
        dict,
    ),
    _ToolSpec(
        "get_project",
        "Get one project by ref: name, region, status, organization, database "
        "and created time.",
        lambda: {"ref": _ref_prop()},
        ("ref",),
    ),
    _ToolSpec(
        "create_project",
        "Create a new Supabase project. Requires the organization slug, a name, "
        "a region and a database password (write-only, never returned).",
        lambda: {
            "name": _s("Project name.", minLength=1, maxLength=200),
            "organization_slug": _org_prop(),
            "region": _s(
                "Region code, e.g. 'us-east-1' or 'eu-west-2'.",
                minLength=1,
                maxLength=64,
            ),
            "db_pass": _s(
                "Database password for the new project (write-only; never "
                "stored or returned by this plugin).",
                minLength=4,
                maxLength=128,
            ),
            "plan": _e("Optional compute plan (default 'free').", _PLANS),
        },
        ("name", "organization_slug", "region", "db_pass"),
    ),
    _ToolSpec(
        "delete_project",
        "DESTRUCTIVE: permanently delete a Supabase project and all of its "
        "data. This cannot be undone.",
        lambda: {"ref": _ref_prop()},
        ("ref",),
    ),
    _ToolSpec(
        "list_project_api_keys",
        "List a project's API keys as non-sensitive metadata only (id, name, "
        "type, created_at). The key values are never returned.",
        lambda: {"ref": _ref_prop()},
        ("ref",),
    ),
    _ToolSpec(
        "create_project_api_key",
        "Create a new project API key. The generated key value is never "
        "returned; retrieve it from the Supabase dashboard.",
        lambda: {
            "ref": _ref_prop(),
            "name": _s(
                "Key name: 4-64 lowercase letters, digits or '_', starting with "
                "a letter or '_'.",
                minLength=4,
                maxLength=64,
                pattern="^[a-z_][a-z0-9_]+$",
            ),
            "type": _e("Key type.", _API_KEY_TYPES),
        },
        ("ref", "name", "type"),
    ),
    _ToolSpec(
        "delete_project_api_key",
        "DESTRUCTIVE: revoke a project API key by id. Any client using it "
        "stops working immediately and this cannot be undone.",
        lambda: {"ref": _ref_prop(), "id": _id_prop("API key id from list_project_api_keys.")},
        ("ref", "id"),
    ),
    _ToolSpec(
        "list_project_secrets",
        "List a project's secrets. Only the secret NAMES (and any non-sensitive "
        "metadata) are returned; values are never returned.",
        lambda: {"ref": _ref_prop()},
        ("ref",),
    ),
    _ToolSpec(
        "create_project_secrets",
        "Create or overwrite project secrets (bulk). Values are write-only and "
        "are never returned.",
        lambda: {"ref": _ref_prop(), "secrets": _secret_items_prop()},
        ("ref", "secrets"),
    ),
    _ToolSpec(
        "delete_project_secrets",
        "DESTRUCTIVE: delete one or more project secrets by name. This cannot "
        "be undone.",
        lambda: {"ref": _ref_prop(), "names": _secret_names_prop()},
        ("ref", "names"),
    ),
    _ToolSpec(
        "list_edge_functions",
        "List a project's Edge Functions with their non-sensitive metadata "
        "(id, slug, name, status, version, updated time).",
        lambda: {"ref": _ref_prop()},
        ("ref",),
    ),
    _ToolSpec(
        "get_edge_function",
        "Get one Edge Function by slug (status, version, entrypoint, updated "
        "time). Function body and secrets are not returned.",
        lambda: {
            "ref": _ref_prop(),
            "slug": _s(
                "Edge function slug.",
                minLength=1,
                maxLength=100,
                pattern="^[A-Za-z0-9_-]{1,100}$",
            ),
        },
        ("ref", "slug"),
    ),
    _ToolSpec(
        "delete_edge_function",
        "DESTRUCTIVE: permanently delete an Edge Function by slug. This cannot "
        "be undone.",
        lambda: {
            "ref": _ref_prop(),
            "slug": _s(
                "Edge function slug.",
                minLength=1,
                maxLength=100,
                pattern="^[A-Za-z0-9_-]{1,100}$",
            ),
        },
        ("ref", "slug"),
    ),
    _ToolSpec(
        "list_database_backups",
        "List a project's database backups (id, status, inserted_at, "
        "physical/logical flag).",
        lambda: {"ref": _ref_prop()},
        ("ref",),
    ),
    _ToolSpec(
        "get_auth_config",
        "Get a project's Auth configuration. Secret fields (external provider "
        "client secrets, SMTP/phone passwords) are stripped before returning.",
        lambda: {"ref": _ref_prop()},
        ("ref",),
    ),
    _ToolSpec(
        "update_auth_config",
        "Update a project's Auth configuration (PATCH; only supplied fields "
        "change). Secret fields in the response are stripped before returning. "
        "Changing auth settings can lock users out of the project.",
        lambda: {
            "ref": _ref_prop(),
            "config": {
                "type": "object",
                "description": "Partial Auth configuration object to merge.",
                "additionalProperties": True,
            },
        },
        ("ref", "config"),
    ),
    _ToolSpec(
        "list_organization_members",
        "List the members of an organization (user_id, username, role).",
        lambda: {"org_id": _org_prop()},
        ("org_id",),
    ),
    _ToolSpec(
        "list_branches",
        "List a project's preview branches (id, name, status, git branch, "
        "created time).",
        lambda: {"ref": _ref_prop()},
        ("ref",),
    ),
    _ToolSpec(
        "create_branch",
        "Create a preview branch for a project.",
        lambda: {
            "ref": _ref_prop(),
            "name": _s("Branch name.", minLength=1, maxLength=64),
            "git_branch": _s(
                "Optional git branch to track for the preview.", maxLength=200
            ),
        },
        ("ref", "name"),
    ),
    _ToolSpec(
        "delete_branch",
        "DESTRUCTIVE: delete a preview branch by id. Any environment or data "
        "on the branch is removed and this cannot be undone.",
        lambda: {
            "branch_id": _id_prop("Branch id from list_branches."),
        },
        ("branch_id",),
    ),
    _ToolSpec(
        "get_project_health",
        "Report a project's service health (db, auth, rest, realtime, storage, "
        "...). The API requires the service list.",
        lambda: {
            "ref": _ref_prop(),
            "services": _s(
                "Comma-separated service names, e.g. 'db,auth,rest'.",
                minLength=1,
                maxLength=200,
            ),
        },
        ("ref", "services"),
    ),
    _ToolSpec(
        "list_project_addons",
        "List a project's add-ons (id, type, plan, status, created time).",
        lambda: {"ref": _ref_prop()},
        ("ref",),
    ),
)

_TOOL_NAMES = {spec.name for spec in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class SupabasePlugin(MCPPlugin):
    """Supabase connector backed by one stored personal access token."""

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
            Status.CONNECTED: "Connected with the stored Supabase access token.",
            Status.AUTH_EXPIRED: "Supabase rejected the access token.",
            Status.ERROR: "The Supabase API is unavailable.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "The Supabase API is unavailable.")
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
            raise _Fail(
                _AUTH_EXPIRED, "No Supabase access token is stored. Connect the plugin."
            )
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
    ) -> Any:
        key = self._require_key()
        try:
            response = _request(
                method,
                _url(path),
                headers=_headers(key),
                params=params,
                json=json_body,
                timeout=HTTP_TIMEOUT,
            )
            code = int(response.status_code)
        except requests.RequestException as exc:
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "The Supabase API is unavailable.", True
            ) from exc
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code)
        if payload is None:
            if allow_empty:
                return None
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "The Supabase API returned an invalid response.", True
            )
        return payload

    def _list_result(
        self, method: str, path: str, output_key: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        items = _as_list(self._call(method, path, params=params))
        stripped = _strip_sensitive(items)
        return {output_key: stripped, "count": len(stripped)}

    # --- tools -------------------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        key = self._api_key()
        return {
            "mode": AuthMode.API_KEY.value,
            "connected": key is not None and self._statuses.get(
                self.ctx.account_id, Status.NOT_CONNECTED
            ) is Status.CONNECTED,
            "credential_present": key is not None,
        }

    def _tool_list_organizations(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._list_result("GET", "/organizations", "organizations")

    def _tool_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._list_result("GET", "/projects", "projects")

    def _tool_get_project(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        payload = self._call("GET", f"/projects/{_quote(ref)}")
        return {"project": _strip_sensitive(_extract(payload, "project"))}

    def _tool_create_project(self, args: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "name": _req_str(args, "name", max_len=200),
            "organization_slug": _req_str(args, "organization_slug", max_len=64),
            "region": _req_str(args, "region", max_len=64),
            "db_pass": _req_str(args, "db_pass", max_len=128),
        }
        plan = _enum_arg(args, "plan", _PLANS)
        if plan is not None:
            body["plan"] = plan
        payload = self._call("POST", "/projects", json_body=body)
        return {"project": _strip_sensitive(_extract(payload, "project"))}

    def _tool_delete_project(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        self._call("DELETE", f"/projects/{_quote(ref)}", allow_empty=True)
        return {"deleted": True, "ref": ref}

    def _tool_list_project_api_keys(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        return self._list_result(
            "GET",
            f"/projects/{_quote(ref)}/api-keys",
            "api_keys",
            params={"reveal": "false"},
        )

    def _tool_create_project_api_key(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        key_type = _enum_arg(args, "type", _API_KEY_TYPES)
        if key_type is None:
            raise _Fail(_INVALID_ARGUMENTS, "The 'type' argument is required.")
        body: dict[str, Any] = {
            "name": _api_key_name_arg(args.get("name")),
            "type": key_type,
        }
        payload = self._call(
            "POST", f"/projects/{_quote(ref)}/api-keys", json_body=body
        )
        return {
            "created": _strip_sensitive(payload),
            "note": "The key value is not returned; read it from the Supabase dashboard.",
        }

    def _tool_delete_project_api_key(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        key_id = _id_arg(args, "id")
        self._call(
            "DELETE",
            f"/projects/{_quote(ref)}/api-keys/{_quote(key_id)}",
            allow_empty=True,
        )
        return {"deleted": True, "ref": ref, "id": key_id}

    def _tool_list_project_secrets(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        return self._list_result(
            "GET", f"/projects/{_quote(ref)}/secrets", "secrets"
        )

    def _tool_create_project_secrets(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        raw = args.get("secrets")
        if not isinstance(raw, list) or not raw:
            raise _Fail(_INVALID_ARGUMENTS, "'secrets' must be a non-empty list.")
        if len(raw) > 50:
            raise _Fail(_INVALID_ARGUMENTS, "'secrets' must hold at most 50 items.")
        body: list[dict[str, str]] = []
        input_names: list[str] = []
        for item in raw:
            if not isinstance(item, dict):
                raise _Fail(_INVALID_ARGUMENTS, "Each 'secrets' item must be an object.")
            name = _secret_name_arg(item.get("name"))
            value = item.get("value")
            if not isinstance(value, str) or not value:
                raise _Fail(
                    _INVALID_ARGUMENTS, "Each 'secrets' item needs a non-empty 'value'."
                )
            body.append({"name": name, "value": value})
            input_names.append(name)
        payload = self._call(
            "POST",
            f"/projects/{_quote(ref)}/secrets",
            json_body=body,
            allow_empty=True,
        )
        names = _secret_names(payload) or sorted(set(input_names))
        return {"created": names, "count": len(names)}

    def _tool_delete_project_secrets(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        raw = args.get("names")
        if not isinstance(raw, list) or not raw:
            raise _Fail(_INVALID_ARGUMENTS, "'names' must be a non-empty list.")
        if len(raw) > 50:
            raise _Fail(_INVALID_ARGUMENTS, "'names' must hold at most 50 items.")
        names = [_secret_name_arg(name) for name in raw]
        self._call(
            "DELETE",
            f"/projects/{_quote(ref)}/secrets",
            json_body=names,
            allow_empty=True,
        )
        return {"deleted": names, "count": len(names)}

    def _tool_list_edge_functions(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        return self._list_result(
            "GET", f"/projects/{_quote(ref)}/functions", "functions"
        )

    def _tool_get_edge_function(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        slug = _slug_arg(args, "slug")
        payload = self._call(
            "GET", f"/projects/{_quote(ref)}/functions/{_quote(slug)}"
        )
        return {"function": _strip_sensitive(_extract(payload, "function"))}

    def _tool_delete_edge_function(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        slug = _slug_arg(args, "slug")
        self._call(
            "DELETE",
            f"/projects/{_quote(ref)}/functions/{_quote(slug)}",
            allow_empty=True,
        )
        return {"deleted": True, "ref": ref, "slug": slug}

    def _tool_list_database_backups(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        return self._list_result(
            "GET", f"/projects/{_quote(ref)}/database/backups", "backups"
        )

    def _tool_get_auth_config(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        payload = self._call("GET", f"/projects/{_quote(ref)}/config/auth")
        return {"auth_config": _strip_sensitive(_extract(payload, "auth_config"))}

    def _tool_update_auth_config(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        config = _obj_arg(args, "config")
        payload = self._call(
            "PATCH",
            f"/projects/{_quote(ref)}/config/auth",
            json_body=config,
        )
        return {"auth_config": _strip_sensitive(_extract(payload, "auth_config"))}

    def _tool_list_organization_members(self, args: dict[str, Any]) -> dict[str, Any]:
        org_id = _id_arg(args, "org_id")
        return self._list_result(
            "GET", f"/organizations/{_quote(org_id)}/members", "members"
        )

    def _tool_list_branches(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        return self._list_result(
            "GET", f"/projects/{_quote(ref)}/branches", "branches"
        )

    def _tool_create_branch(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        body: dict[str, Any] = {"branch_name": _req_str(args, "name", max_len=64)}
        git_branch = _opt_str(args, "git_branch", max_len=200)
        if git_branch is not None:
            body["git_branch"] = git_branch
        payload = self._call(
            "POST", f"/projects/{_quote(ref)}/branches", json_body=body
        )
        return {"branch": _strip_sensitive(_extract(payload, "branch"))}

    def _tool_delete_branch(self, args: dict[str, Any]) -> dict[str, Any]:
        branch_id = _id_arg(args, "branch_id")
        self._call(
            "DELETE",
            f"/branches/{_quote(branch_id)}",
            allow_empty=True,
        )
        return {"deleted": True, "branch_id": branch_id}

    def _tool_get_project_health(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        services = _req_str(args, "services", max_len=200)
        return self._list_result(
            "GET",
            f"/projects/{_quote(ref)}/health",
            "health",
            params={"services": services},
        )

    def _tool_list_project_addons(self, args: dict[str, Any]) -> dict[str, Any]:
        ref = _ref_arg(args)
        return self._list_result(
            "GET", f"/projects/{_quote(ref)}/billing/addons", "addons"
        )
