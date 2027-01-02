"""HubSpot CRM connector plugin (private app access token via ``api_key``).

The host loads this module as the isolated package ``mcp_plugin_hubspot`` and
resolves ``HubSpotPlugin`` from the manifest entry ``plugin:HubSpotPlugin``. It
advertises only ``api_key`` auth: the owner supplies a HubSpot **private app
access token**, the core stores it at ``core.api_key``, and this plugin sends:

    Authorization: Bearer <token>

All requests target the HubSpot CRM API v3, ``https://api.hubapi.com`` by
default, overridable with ``CUSTOM_MCP_HUBSPOT_BASE_URL`` (read at call time).

Design notes
------------
* Every upstream HTTP call funnels through the single module-level
  :func:`_request` helper so tests can monkeypatch exactly one symbol, and every
  call carries a finite timeout (20 s for API calls, 5 s for the probe).
* Object ids are validated against ``^[0-9]{1,32}$`` and every path segment is
  still quoted with ``urllib.parse.quote(value, safe="")``.
* HubSpot paginates with ``paging.next.after``. :func:`_next_after` extracts only
  that bounded cursor string; the raw paging URL is never returned.
* Object results are curated to ``id``/``createdAt``/``updatedAt``/``archived``
  /``properties`` and unexpected keys are stripped. Pipelines, stages and owners
  are curated field by field as well.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool` turns
  them into ``ToolResult.failure``. No credential is ever put in a result, a log
  line or a storage value, and no account-specific state is cached on the plugin
  instance or in module globals.
* The tool set is table driven and does not depend on credentials, so
  ``list_tools()`` is fast and always works.
"""

from __future__ import annotations

import json
import math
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
BASE_URL_ENV = "CUSTOM_MCP_HUBSPOT_BASE_URL"
DEFAULT_BASE_URL = "https://api.hubapi.com"

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0

DEFAULT_LIMIT = 20
DEFAULT_OWNER_LIMIT = 50
MAX_LIMIT = 100
MAX_OUTPUT_CHARS = 150_000
MAX_CURSOR_CHARS = 512
MAX_PROPERTIES_LIST = 50
MAX_PROPERTIES_BYTES = 65536
MAX_SEARCH_BYTES = 65536
MAX_FILTER_GROUPS = 10
MAX_FILTERS_PER_GROUP = 50
MAX_FILTER_VALUES = 100
MAX_SORTS = 10
MAX_PROPERTY_KEYS = 500
MAX_PROPERTY_KEY_CHARS = 256
MAX_FIELD_CHARS = 10_000
MAX_JSON_DEPTH = 4
MAX_CONTAINER_ITEMS = 1000

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_CONFLICT = "conflict"

_ID_RE = re.compile(r"[0-9]{1,32}")
_OPERATOR_RE = re.compile(r"[A-Z][A-Z0-9_]{0,31}")
_CONTROL_CHARS = frozenset([chr(code) for code in range(32)] + [chr(127)])
_FILTER_KEYS = frozenset(
    {"propertyName", "operator", "value", "values", "highValue", "timestamp"}
)
_SORT_DIRECTIONS = ("ASCENDING", "DESCENDING")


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
    configured = os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL)
    return (configured.strip() or DEFAULT_BASE_URL).rstrip("/")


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
    except (ValueError, TypeError):
        return None


def _next_after(body: Any) -> str | None:
    """Extract a bounded ``paging.next.after`` cursor from a response body.

    Returns ``None`` when no next cursor is present. The paging object and its
    raw URL are never returned to the caller.
    """
    if not isinstance(body, dict):
        return None
    paging = body.get("paging")
    if not isinstance(paging, dict):
        return None
    next_page = paging.get("next")
    if not isinstance(next_page, dict):
        return None
    after = next_page.get("after")
    if isinstance(after, str) and after:
        return after[:MAX_CURSOR_CHARS]
    return None


def _raise_for_status(code: int) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "HubSpot rejected the private app access token, or it lacks the required "
            "scope. Check the token and its crm.objects scopes.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested HubSpot resource was not found.")
    if code == 409:
        raise _Fail(_CONFLICT, "HubSpot reported a conflict for this request.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The HubSpot API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The HubSpot API is unavailable.", True)
    raise _Fail(_UPSTREAM_ERROR, f"HubSpot returned status {code}.")


def _bound_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = repr(payload)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Narrow the request or paginate with 'after'.",
    }


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------


def _has_control(value: str) -> bool:
    return any(char in _CONTROL_CHARS for char in value)


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 1000) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
    if _has_control(value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _bool_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a boolean.")
    return value


def _limit_arg(args: dict[str, Any], *, default: int) -> int:
    """Return a page size clamped to ``1..MAX_LIMIT``."""
    value = args.get("limit", default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be an integer.")
    if value < 1:
        raise _Fail(_INVALID_ARGUMENTS, "'limit' must be at least 1.")
    return min(value, MAX_LIMIT)


def _cursor_arg(args: dict[str, Any], key: str = "after") -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a string.")
    if not value.strip():
        return None
    if len(value) > MAX_CURSOR_CHARS:
        raise _Fail(
            _INVALID_ARGUMENTS, f"'{key}' must be at most {MAX_CURSOR_CHARS} characters."
        )
    if _has_control(value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return value


def _id_arg(args: dict[str, Any], key: str) -> str:
    value = _req_str(args, key, max_len=32)
    if _ID_RE.fullmatch(value) is None:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must be a numeric HubSpot object id (1-32 digits).",
        )
    return value


def _properties_list_arg(args: dict[str, Any], key: str = "properties") -> list[str] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an array of property names.")
    if len(value) > MAX_PROPERTIES_LIST:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must contain at most {MAX_PROPERTIES_LIST} property names.",
        )
    cleaned: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{key}[{index}]' must be a non-empty string.",
            )
        if len(item) > MAX_PROPERTY_KEY_CHARS:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{key}[{index}]' must be at most {MAX_PROPERTY_KEY_CHARS} characters.",
            )
        if _has_control(item):
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{key}[{index}]' contains unsupported characters.",
            )
        cleaned.append(item)
    return cleaned


def _validate_json_value(value: Any, path: str, depth: int) -> None:
    if depth > MAX_JSON_DEPTH:
        raise _Fail(_INVALID_ARGUMENTS, f"{path} is nested too deeply.")
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _Fail(_INVALID_ARGUMENTS, f"{path} must be a finite number.")
        return
    if isinstance(value, str):
        if len(value) > MAX_PROPERTIES_BYTES:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"{path} must be at most {MAX_PROPERTIES_BYTES} characters.",
            )
        return
    if isinstance(value, list):
        if len(value) > MAX_CONTAINER_ITEMS:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"{path} must contain at most {MAX_CONTAINER_ITEMS} items.",
            )
        for index, item in enumerate(value):
            _validate_json_value(item, f"{path}[{index}]", depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > MAX_CONTAINER_ITEMS:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"{path} must contain at most {MAX_CONTAINER_ITEMS} keys.",
            )
        for key, item in value.items():
            if (
                not isinstance(key, str)
                or not key
                or len(key) > MAX_PROPERTY_KEY_CHARS
                or _has_control(key)
            ):
                raise _Fail(
                    _INVALID_ARGUMENTS,
                    f"{path} contains an invalid key.",
                )
            _validate_json_value(item, f"{path}.{key}", depth + 1)
        return
    raise _Fail(_INVALID_ARGUMENTS, f"{path} must be JSON-serializable.")


def _properties_object_arg(
    args: dict[str, Any], key: str = "properties"
) -> dict[str, Any]:
    value = args.get(key)
    if not isinstance(value, dict) or not value:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty JSON object.")
    if len(value) > MAX_PROPERTY_KEYS:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must contain at most {MAX_PROPERTY_KEYS} properties.",
        )
    for name, prop_value in value.items():
        if not isinstance(name, str) or not name.strip():
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{key}' property names must be non-empty strings.",
            )
        if len(name) > MAX_PROPERTY_KEY_CHARS:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{key}' property names must be at most {MAX_PROPERTY_KEY_CHARS} "
                "characters.",
            )
        if _has_control(name):
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{key}' property names contain unsupported characters.",
            )
        _validate_json_value(prop_value, f"'{key}.{name}'", 1)
    try:
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be JSON-serializable.") from exc
    if len(encoded.encode("utf-8")) > MAX_PROPERTIES_BYTES:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'{key}' must serialize to at most {MAX_PROPERTIES_BYTES} bytes.",
        )
    return dict(value)


def _validate_scalar(value: Any, path: str) -> None:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _Fail(_INVALID_ARGUMENTS, f"{path} must be a finite number.")
        return
    if isinstance(value, str):
        if len(value) > MAX_FIELD_CHARS:
            raise _Fail(
                _INVALID_ARGUMENTS, f"{path} must be at most {MAX_FIELD_CHARS} characters."
            )
        return
    raise _Fail(_INVALID_ARGUMENTS, f"{path} must be a scalar JSON value.")


def _filter_groups_arg(args: dict[str, Any]) -> list[dict[str, Any]] | None:
    raw = args.get("filterGroups")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise _Fail(_INVALID_ARGUMENTS, "'filterGroups' must be an array.")
    if len(raw) > MAX_FILTER_GROUPS:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'filterGroups' must contain at most {MAX_FILTER_GROUPS} groups.",
        )
    groups: list[dict[str, Any]] = []
    for group_index, group in enumerate(raw):
        group_path = f"filterGroups[{group_index}]"
        if not isinstance(group, dict):
            raise _Fail(_INVALID_ARGUMENTS, f"'{group_path}' must be an object.")
        if set(group) - {"filters"}:
            raise _Fail(
                _INVALID_ARGUMENTS, f"'{group_path}' contains unsupported properties."
            )
        if "filters" not in group:
            raise _Fail(_INVALID_ARGUMENTS, f"'{group_path}.filters' is required.")
        filters = group["filters"]
        if not isinstance(filters, list) or not 1 <= len(filters) <= MAX_FILTERS_PER_GROUP:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{group_path}.filters' must be an array of 1-{MAX_FILTERS_PER_GROUP} "
                "filter objects.",
            )
        cleaned_filters: list[dict[str, Any]] = []
        for filter_index, item in enumerate(filters):
            item_path = f"{group_path}.filters[{filter_index}]"
            if not isinstance(item, dict):
                raise _Fail(_INVALID_ARGUMENTS, f"'{item_path}' must be an object.")
            if set(item) - _FILTER_KEYS:
                raise _Fail(
                    _INVALID_ARGUMENTS, f"'{item_path}' contains unsupported properties."
                )
            property_name = item.get("propertyName")
            if (
                not isinstance(property_name, str)
                or not property_name.strip()
                or len(property_name) > MAX_PROPERTY_KEY_CHARS
                or _has_control(property_name)
            ):
                raise _Fail(
                    _INVALID_ARGUMENTS,
                    f"'{item_path}.propertyName' must be a valid property name.",
                )
            operator = item.get("operator")
            if not isinstance(operator, str) or _OPERATOR_RE.fullmatch(operator) is None:
                raise _Fail(
                    _INVALID_ARGUMENTS,
                    f"'{item_path}.operator' must be an uppercase operator name.",
                )
            cleaned_item: dict[str, Any] = {
                "propertyName": property_name,
                "operator": operator,
            }
            for extra_key in ("value", "values", "highValue", "timestamp"):
                if extra_key not in item:
                    continue
                extra_value = item[extra_key]
                if extra_key == "values":
                    if (
                        not isinstance(extra_value, list)
                        or len(extra_value) > MAX_FILTER_VALUES
                    ):
                        raise _Fail(
                            _INVALID_ARGUMENTS,
                            f"'{item_path}.values' must be an array of at most "
                            f"{MAX_FILTER_VALUES} values.",
                        )
                    for value_index, value_item in enumerate(extra_value):
                        _validate_scalar(value_item, f"{item_path}.values[{value_index}]")
                else:
                    _validate_scalar(extra_value, f"{item_path}.{extra_key}")
                cleaned_item[extra_key] = extra_value
            cleaned_filters.append(cleaned_item)
        groups.append({"filters": cleaned_filters})
    return groups


def _sorts_arg(args: dict[str, Any]) -> list[dict[str, str]] | None:
    raw = args.get("sorts")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise _Fail(_INVALID_ARGUMENTS, "'sorts' must be an array.")
    if len(raw) > MAX_SORTS:
        raise _Fail(
            _INVALID_ARGUMENTS,
            f"'sorts' must contain at most {MAX_SORTS} sort objects.",
        )
    sorts: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        path = f"sorts[{index}]"
        if not isinstance(item, dict):
            raise _Fail(_INVALID_ARGUMENTS, f"'{path}' must be an object.")
        if set(item) - {"propertyName", "direction"}:
            raise _Fail(_INVALID_ARGUMENTS, f"'{path}' contains unsupported properties.")
        property_name = item.get("propertyName")
        if (
            not isinstance(property_name, str)
            or not property_name.strip()
            or len(property_name) > MAX_PROPERTY_KEY_CHARS
            or _has_control(property_name)
        ):
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{path}.propertyName' must be a valid property name.",
            )
        direction = item.get("direction")
        if direction not in _SORT_DIRECTIONS:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"'{path}.direction' must be one of: {', '.join(_SORT_DIRECTIONS)}.",
            )
        sorts.append({"propertyName": property_name, "direction": direction})
    return sorts


# --------------------------------------------------------------------------
# Curated result helpers
# --------------------------------------------------------------------------


def _clean_scalar(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value[:MAX_FIELD_CHARS]
    return None


def _clean_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _curate_properties(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if len(cleaned) >= MAX_PROPERTY_KEYS:
            break
        if (
            not isinstance(key, str)
            or not key
            or len(key) > MAX_PROPERTY_KEY_CHARS
            or _has_control(key)
        ):
            continue
        if value is None or isinstance(value, (str, int, float, bool)):
            if isinstance(value, float) and not math.isfinite(value):
                continue
            cleaned[key] = _clean_scalar(value)
    return cleaned


def _curate_object(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    return {
        "id": _clean_scalar(raw.get("id")),
        "createdAt": _clean_scalar(raw.get("createdAt")),
        "updatedAt": _clean_scalar(raw.get("updatedAt")),
        "archived": _clean_bool(raw.get("archived")),
        "properties": _curate_properties(raw.get("properties")),
    }


def _curate_objects(raw: list[Any]) -> list[dict[str, Any]]:
    curated: list[dict[str, Any]] = []
    for item in raw:
        cleaned = _curate_object(item)
        if cleaned is not None:
            curated.append(cleaned)
    return curated


def _curate_pipelines(raw: list[Any]) -> list[dict[str, Any]]:
    pipelines: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        stages: list[dict[str, Any]] = []
        raw_stages = item.get("stages")
        if isinstance(raw_stages, list):
            for stage in raw_stages:
                if not isinstance(stage, dict):
                    continue
                stages.append(
                    {
                        "id": _clean_scalar(stage.get("id")),
                        "label": _clean_scalar(stage.get("label")),
                        "displayOrder": _clean_scalar(stage.get("displayOrder")),
                        "archived": _clean_bool(stage.get("archived")),
                        "metadata": _curate_properties(stage.get("metadata")),
                        "createdAt": _clean_scalar(stage.get("createdAt")),
                        "updatedAt": _clean_scalar(stage.get("updatedAt")),
                    }
                )
        pipelines.append(
            {
                "id": _clean_scalar(item.get("id")),
                "label": _clean_scalar(item.get("label")),
                "displayOrder": _clean_scalar(item.get("displayOrder")),
                "archived": _clean_bool(item.get("archived")),
                "stages": stages,
                "createdAt": _clean_scalar(item.get("createdAt")),
                "updatedAt": _clean_scalar(item.get("updatedAt")),
            }
        )
    return pipelines


def _curate_owners(raw: list[Any]) -> list[dict[str, Any]]:
    owners: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        teams: list[dict[str, Any]] = []
        raw_teams = item.get("teams")
        if isinstance(raw_teams, list):
            for team in raw_teams:
                if not isinstance(team, dict):
                    continue
                teams.append(
                    {
                        "id": _clean_scalar(team.get("id")),
                        "name": _clean_scalar(team.get("name")),
                        "primary": _clean_bool(team.get("primary")),
                    }
                )
        owners.append(
            {
                "id": _clean_scalar(item.get("id")),
                "email": _clean_scalar(item.get("email")),
                "firstName": _clean_scalar(item.get("firstName")),
                "lastName": _clean_scalar(item.get("lastName")),
                "userId": _clean_scalar(item.get("userId")),
                "createdAt": _clean_scalar(item.get("createdAt")),
                "updatedAt": _clean_scalar(item.get("updatedAt")),
                "archived": _clean_bool(item.get("archived")),
                "teams": teams,
            }
        )
    return owners


# --------------------------------------------------------------------------
# JSON-Schema fragments (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _b(desc: str) -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _object_id_prop(kind: str) -> dict[str, Any]:
    return _s(
        f"Numeric HubSpot {kind} id (1-32 digits).",
        minLength=1,
        maxLength=32,
        pattern="^[0-9]{1,32}$",
    )


def _limit_prop(default: int = DEFAULT_LIMIT) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_LIMIT,
        "default": default,
        "description": f"Page size (1-{MAX_LIMIT}, default {default}).",
    }


def _after_prop() -> dict[str, Any]:
    return _s(
        "Opaque pagination cursor from a previous call's 'next_after' field.",
        minLength=1,
        maxLength=MAX_CURSOR_CHARS,
    )


def _properties_list_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "items": _s("HubSpot property name.", minLength=1, maxLength=MAX_PROPERTY_KEY_CHARS),
        "maxItems": MAX_PROPERTIES_LIST,
        "description": f"Optional property names to include (at most {MAX_PROPERTIES_LIST}).",
    }


def _properties_object_prop(desc: str) -> dict[str, Any]:
    return {
        "type": "object",
        "minProperties": 1,
        "description": desc,
        "additionalProperties": True,
    }


def _archived_prop() -> dict[str, Any]:
    return _b("When true, include or return only archived records. Default false.")


def _filter_groups_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "maxItems": MAX_FILTER_GROUPS,
        "description": (
            "Optional HubSpot CRM search filter groups (at most "
            f"{MAX_FILTER_GROUPS}). Each group has a non-empty 'filters' array; "
            "each filter has 'propertyName', 'operator' and optional value fields."
        ),
        "items": {
            "type": "object",
            "properties": {
                "filters": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_FILTERS_PER_GROUP,
                    "items": {
                        "type": "object",
                        "properties": {
                            "propertyName": _s(
                                "Property name to filter on.",
                                minLength=1,
                                maxLength=MAX_PROPERTY_KEY_CHARS,
                            ),
                            "operator": _s(
                                "HubSpot filter operator, e.g. 'EQ', 'CONTAINS_TOKEN'.",
                                minLength=1,
                                maxLength=32,
                                pattern="^[A-Z][A-Z0-9_]{0,31}$",
                            ),
                            "value": {"description": "Scalar comparison value."},
                            "values": {
                                "type": "array",
                                "maxItems": MAX_FILTER_VALUES,
                                "items": {},
                                "description": "Comparison values for IN/NOT_IN.",
                            },
                            "highValue": {"description": "Upper bound for BETWEEN."},
                            "timestamp": {"description": "Comparison timestamp."},
                        },
                        "required": ["propertyName", "operator"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["filters"],
            "additionalProperties": False,
        },
    }


def _sorts_prop() -> dict[str, Any]:
    return {
        "type": "array",
        "maxItems": MAX_SORTS,
        "description": f"Optional search sort objects (at most {MAX_SORTS}).",
        "items": {
            "type": "object",
            "properties": {
                "propertyName": _s(
                    "Property name to sort by.",
                    minLength=1,
                    maxLength=MAX_PROPERTY_KEY_CHARS,
                ),
                "direction": {
                    "type": "string",
                    "enum": list(_SORT_DIRECTIONS),
                    "description": "Sort direction.",
                },
            },
            "required": ["propertyName", "direction"],
            "additionalProperties": False,
        },
    }


def _maybe_after() -> dict[str, Any]:
    return {"after": _after_prop()}


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


def _list_props() -> dict[str, Any]:
    return {
        "limit": _limit_prop(),
        "after": _after_prop(),
        "properties": _properties_list_prop(),
        "archived": _archived_prop(),
    }


def _get_props(id_key: str, kind: str) -> dict[str, Any]:
    return {
        id_key: _object_id_prop(kind),
        "properties": _properties_list_prop(),
        "archived": _archived_prop(),
    }


def _create_props() -> dict[str, Any]:
    return {
        "properties": _properties_object_prop(
            "Non-empty JSON object mapping HubSpot property names to values."
        )
    }


def _update_props(id_key: str, kind: str) -> dict[str, Any]:
    return {
        id_key: _object_id_prop(kind),
        "properties": _properties_object_prop(
            "Non-empty JSON object mapping HubSpot property names to updated values."
        ),
    }


_TOOLS: tuple[_Tool, ...] = (
    _Tool(
        "whoami",
        "Probe HubSpot with the stored private app access token and report "
        "'credential_present', whether the token is accepted ('connected'), and the "
        "active API base URL. Never returns any part of the token.",
        dict,
    ),
    _Tool(
        "list_contacts",
        "List HubSpot contacts. Side-effect free. 'limit' is 1-100 (default 20), "
        "'after' is the cursor from a previous 'next_after', 'properties' selects at "
        "most 50 property names, and 'archived' defaults to false. Returns curated "
        "contacts and a bounded 'next_after' cursor.",
        _list_props,
    ),
    _Tool(
        "get_contact",
        "Get one HubSpot contact by numeric id. Side-effect free. Optionally select "
        "up to 50 'properties' and include 'archived' records. Returns a curated "
        "contact (id, createdAt, updatedAt, archived, properties).",
        lambda: _get_props("contact_id", "contact"),
        ("contact_id",),
    ),
    _Tool(
        "create_contact",
        "Side effect: create one HubSpot contact from a non-empty 'properties' JSON "
        "object (serialized size at most 65536 bytes). Returns the created curated "
        "contact.",
        _create_props,
        ("properties",),
    ),
    _Tool(
        "update_contact",
        "Side effect: partially update one HubSpot contact by numeric id with a "
        "non-empty 'properties' JSON object (serialized size at most 65536 bytes). "
        "Returns the updated curated contact.",
        lambda: _update_props("contact_id", "contact"),
        ("contact_id", "properties"),
    ),
    _Tool(
        "delete_contact",
        "DESTRUCTIVE: permanently delete one HubSpot contact by numeric id. This "
        "cannot be undone.",
        lambda: {"contact_id": _object_id_prop("contact")},
        ("contact_id",),
    ),
    _Tool(
        "search_contacts",
        "Search HubSpot contacts with filterGroups (at most 10), sorts (at most 10), "
        "selected properties (at most 50), limit 1-100 (default 20) and 'after' "
        "cursor. Side-effect free. Returns curated results and a bounded 'next_after' "
        "cursor; raw paging URLs are never returned.",
        lambda: {
            "filterGroups": _filter_groups_prop(),
            "sorts": _sorts_prop(),
            "properties": _properties_list_prop(),
            "limit": _limit_prop(),
            "after": _after_prop(),
        },
    ),
    _Tool(
        "list_companies",
        "List HubSpot companies. Side-effect free. 'limit' is 1-100 (default 20), "
        "'after' is the cursor from a previous 'next_after', 'properties' selects at "
        "most 50 property names, and 'archived' defaults to false. Returns curated "
        "companies and a bounded 'next_after' cursor.",
        _list_props,
    ),
    _Tool(
        "get_company",
        "Get one HubSpot company by numeric id. Side-effect free. Optionally select "
        "up to 50 'properties' and include 'archived' records. Returns a curated "
        "company (id, createdAt, updatedAt, archived, properties).",
        lambda: _get_props("company_id", "company"),
        ("company_id",),
    ),
    _Tool(
        "create_company",
        "Side effect: create one HubSpot company from a non-empty 'properties' JSON "
        "object (serialized size at most 65536 bytes). Returns the created curated "
        "company.",
        _create_props,
        ("properties",),
    ),
    _Tool(
        "update_company",
        "Side effect: partially update one HubSpot company by numeric id with a "
        "non-empty 'properties' JSON object (serialized size at most 65536 bytes). "
        "Returns the updated curated company.",
        lambda: _update_props("company_id", "company"),
        ("company_id", "properties"),
    ),
    _Tool(
        "delete_company",
        "DESTRUCTIVE: permanently delete one HubSpot company by numeric id. This "
        "cannot be undone.",
        lambda: {"company_id": _object_id_prop("company")},
        ("company_id",),
    ),
    _Tool(
        "list_deals",
        "List HubSpot deals. Side-effect free. 'limit' is 1-100 (default 20), "
        "'after' is the cursor from a previous 'next_after', 'properties' selects at "
        "most 50 property names, and 'archived' defaults to false. Returns curated "
        "deals and a bounded 'next_after' cursor.",
        _list_props,
    ),
    _Tool(
        "get_deal",
        "Get one HubSpot deal by numeric id. Side-effect free. Optionally select up "
        "to 50 'properties' and include 'archived' records. Returns a curated deal "
        "(id, createdAt, updatedAt, archived, properties).",
        lambda: _get_props("deal_id", "deal"),
        ("deal_id",),
    ),
    _Tool(
        "create_deal",
        "Side effect: create one HubSpot deal from a non-empty 'properties' JSON "
        "object (serialized size at most 65536 bytes). Returns the created curated "
        "deal.",
        _create_props,
        ("properties",),
    ),
    _Tool(
        "update_deal",
        "Side effect: partially update one HubSpot deal by numeric id with a "
        "non-empty 'properties' JSON object (serialized size at most 65536 bytes). "
        "Returns the updated curated deal.",
        lambda: _update_props("deal_id", "deal"),
        ("deal_id", "properties"),
    ),
    _Tool(
        "delete_deal",
        "DESTRUCTIVE: permanently delete one HubSpot deal by numeric id. This cannot "
        "be undone.",
        lambda: {"deal_id": _object_id_prop("deal")},
        ("deal_id",),
    ),
    _Tool(
        "list_pipelines",
        "List HubSpot deal pipelines and their stages. Side-effect free. Returns "
        "curated id/label/displayOrder/archived fields, stages and safe metadata.",
        dict,
    ),
    _Tool(
        "list_owners",
        "List HubSpot owners. Side-effect free. 'limit' is 1-100 (default 50) and "
        "'after' is the cursor from a previous 'next_after'. Returns curated owners "
        "and a bounded 'next_after' cursor.",
        lambda: {"limit": _limit_prop(DEFAULT_OWNER_LIMIT), **_maybe_after()},
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS}


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class HubSpotPlugin(MCPPlugin):
    """HubSpot CRM connector backed by one stored private app access token."""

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
            return ConnectResult(
                status=Status.NOT_CONNECTED,
                message="No HubSpot private app access token.",
            )
        status = self._probe()
        messages = {
            Status.CONNECTED: "Connected with the stored HubSpot private app access token.",
            Status.AUTH_EXPIRED: "HubSpot rejected the private app access token.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "HubSpot is unavailable.")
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
        if not isinstance(token, str) or not token or not token.strip():
            return None
        if any(char in token for char in ("\r", "\n", "\x00")):
            return None
        return token

    def _require_token(self) -> str:
        token = self._token()
        if token is None:
            raise _Fail(
                _AUTH_EXPIRED,
                "No valid HubSpot private app access token is stored. Connect the plugin.",
            )
        return token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._require_token()}",
            "Accept": "application/json",
        }

    # --- connection probe --------------------------------------------

    def _probe(self) -> Status:
        try:
            response = _request(
                "GET",
                _url("/crm/v3/objects/contacts"),
                params={"limit": 1},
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
            raise _Fail(_UPSTREAM_UNAVAILABLE, "HubSpot is unavailable.", True) from exc
        if not 200 <= code < 300:
            _raise_for_status(code)
        return response

    def _read(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._send("GET", path, params=params)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "HubSpot returned an invalid response.", True
            )
        return body

    def _write(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
    ) -> dict[str, Any]:
        response = self._send(method, path, json_body=json_body)
        body = _decode_json(response)
        if not isinstance(body, dict):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "HubSpot returned an invalid response.", True
            )
        return body

    def _delete(self, path: str) -> None:
        self._send("DELETE", path)

    @staticmethod
    def _results_list(body: dict[str, Any]) -> list[Any]:
        results = body.get("results")
        if not isinstance(results, list):
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "HubSpot returned an invalid response.", True
            )
        return results

    # --- generic object handlers -------------------------------------

    def _list_objects(
        self, object_type: str, list_key: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        limit = _limit_arg(args, default=DEFAULT_LIMIT)
        after = _cursor_arg(args)
        properties = _properties_list_arg(args)
        archived = _bool_arg(args, "archived", False)
        params: dict[str, Any] = {"limit": limit}
        if after is not None:
            params["after"] = after
        if properties is not None:
            params["properties"] = ",".join(properties)
        if archived:
            params["archived"] = "true"
        body = self._read(f"/crm/v3/objects/{object_type}", params=params)
        items = _curate_objects(self._results_list(body))
        return {
            list_key: items,
            "count": len(items),
            "limit": limit,
            "next_after": _next_after(body),
        }

    def _get_object(
        self,
        object_type: str,
        result_key: str,
        id_key: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        object_id = _id_arg(args, id_key)
        properties = _properties_list_arg(args)
        archived = _bool_arg(args, "archived", False)
        params: dict[str, Any] = {}
        if properties is not None:
            params["properties"] = ",".join(properties)
        if archived:
            params["archived"] = "true"
        body = self._read(
            f"/crm/v3/objects/{object_type}/{_seg(object_id)}",
            params=params or None,
        )
        return {result_key: _curate_object(body)}

    def _create_object(
        self, object_type: str, result_key: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        properties = _properties_object_arg(args)
        body = self._write(
            "POST",
            f"/crm/v3/objects/{object_type}",
            json_body={"properties": properties},
        )
        return {result_key: _curate_object(body)}

    def _update_object(
        self,
        object_type: str,
        result_key: str,
        id_key: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        object_id = _id_arg(args, id_key)
        properties = _properties_object_arg(args)
        body = self._write(
            "PATCH",
            f"/crm/v3/objects/{object_type}/{_seg(object_id)}",
            json_body={"properties": properties},
        )
        return {result_key: _curate_object(body)}

    def _delete_object(
        self, object_type: str, id_key: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        object_id = _id_arg(args, id_key)
        self._delete(f"/crm/v3/objects/{object_type}/{_seg(object_id)}")
        return {"deleted": True, "id": object_id}

    # --- handlers: account -------------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        present = self._token() is not None
        if not present:
            return {
                "credential_present": False,
                "connected": False,
                "base_url": _base_url(),
            }
        status = self._probe()
        return {
            "credential_present": True,
            "connected": status is Status.CONNECTED,
            "base_url": _base_url(),
        }

    # --- handlers: contacts ------------------------------------------

    def _tool_list_contacts(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._list_objects("contacts", "contacts", args)

    def _tool_get_contact(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._get_object("contacts", "contact", "contact_id", args)

    def _tool_create_contact(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._create_object("contacts", "contact", args)

    def _tool_update_contact(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._update_object("contacts", "contact", "contact_id", args)

    def _tool_delete_contact(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._delete_object("contacts", "contact_id", args)

    def _tool_search_contacts(self, args: dict[str, Any]) -> dict[str, Any]:
        filter_groups = _filter_groups_arg(args)
        sorts = _sorts_arg(args)
        properties = _properties_list_arg(args)
        limit = _limit_arg(args, default=DEFAULT_LIMIT)
        after = _cursor_arg(args)
        body: dict[str, Any] = {"limit": limit}
        if filter_groups is not None:
            body["filterGroups"] = filter_groups
        if sorts is not None:
            body["sorts"] = sorts
        if properties is not None:
            body["properties"] = properties
        if after is not None:
            body["after"] = after
        try:
            encoded = json.dumps(body, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError, RecursionError) as exc:
            raise _Fail(
                _INVALID_ARGUMENTS, "The search request must be JSON-serializable."
            ) from exc
        if len(encoded.encode("utf-8")) > MAX_SEARCH_BYTES:
            raise _Fail(
                _INVALID_ARGUMENTS,
                f"The search request must serialize to at most {MAX_SEARCH_BYTES} bytes.",
            )
        response = self._write(
            "POST", "/crm/v3/objects/contacts/search", json_body=body
        )
        items = _curate_objects(self._results_list(response))
        return {
            "results": items,
            "count": len(items),
            "limit": limit,
            "next_after": _next_after(response),
        }

    # --- handlers: companies -----------------------------------------

    def _tool_list_companies(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._list_objects("companies", "companies", args)

    def _tool_get_company(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._get_object("companies", "company", "company_id", args)

    def _tool_create_company(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._create_object("companies", "company", args)

    def _tool_update_company(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._update_object("companies", "company", "company_id", args)

    def _tool_delete_company(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._delete_object("companies", "company_id", args)

    # --- handlers: deals ---------------------------------------------

    def _tool_list_deals(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._list_objects("deals", "deals", args)

    def _tool_get_deal(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._get_object("deals", "deal", "deal_id", args)

    def _tool_create_deal(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._create_object("deals", "deal", args)

    def _tool_update_deal(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._update_object("deals", "deal", "deal_id", args)

    def _tool_delete_deal(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._delete_object("deals", "deal_id", args)

    # --- handlers: pipelines and owners ------------------------------

    def _tool_list_pipelines(self, args: dict[str, Any]) -> dict[str, Any]:
        body = self._read("/crm/v3/pipelines/deals")
        pipelines = _curate_pipelines(self._results_list(body))
        return {"pipelines": pipelines, "count": len(pipelines)}

    def _tool_list_owners(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _limit_arg(args, default=DEFAULT_OWNER_LIMIT)
        after = _cursor_arg(args)
        params: dict[str, Any] = {"limit": limit}
        if after is not None:
            params["after"] = after
        body = self._read("/crm/v3/owners", params=params)
        owners = _curate_owners(self._results_list(body))
        return {
            "owners": owners,
            "count": len(owners),
            "limit": limit,
            "next_after": _next_after(body),
        }
