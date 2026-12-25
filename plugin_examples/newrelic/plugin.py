"""New Relic connector plugin (User API key auth).

The host loads this module as the isolated package ``mcp_plugin_newrelic`` and
resolves ``NewRelicPlugin`` from the manifest entry ``plugin:NewRelicPlugin``. It
advertises only ``api_key`` auth: the owner supplies one New Relic **User API
key** (``NRAK-...``), the core stores it at ``core.api_key`` and this plugin
sends it as the ``API-Key`` header to

* **NerdGraph** (GraphQL, ``https://api.newrelic.com/graphql``) for NRQL,
  entities, tags, alerts, muting rules, notifications, dashboards, synthetics,
  change tracking and more, and
* the **REST API v2** (``https://api.newrelic.com/v2``) for APM / browser /
  mobile applications, hosts, instances, metrics, deployments and alert events.

Design notes
------------
* Every upstream HTTP call funnels through :func:`_http_request` so tests can
  monkeypatch exactly one symbol, and every call has a finite timeout.
* User supplied values are always sent as GraphQL *variables*; values that must
  be inlined (NRQL literals, enum names) are escaped or whitelist-validated.
* Handlers raise :class:`_Fail` for expected failures; :meth:`invoke_tool` turns
  them into ``ToolResult.failure``. No credential is ever put in a result, log
  line or storage value.
* The tool set is table driven (``_TOOLS`` plus ``_REST_READS``) and does not
  depend on credentials, so ``list_tools()`` is fast and always works.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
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

#: Scoped data keys (non-secret configuration).
REGION_KEY = "newrelic_region"
DEFAULT_ACCOUNT_KEY = "newrelic_default_account_id"
DEFAULT_ACCOUNT_AUTO_KEY = "newrelic_default_account_auto"

#: Environment overrides (read at call time, used by tests and proxies).
REGION_ENV = "CUSTOM_MCP_NEWRELIC_REGION"
GRAPHQL_URL_ENV = "CUSTOM_MCP_NEWRELIC_GRAPHQL_URL"
REST_URL_ENV = "CUSTOM_MCP_NEWRELIC_REST_URL"

GRAPHQL_URLS = {
    "US": "https://api.newrelic.com/graphql",
    "EU": "https://api.eu.newrelic.com/graphql",
}
REST_URLS = {
    "US": "https://api.newrelic.com/v2",
    "EU": "https://api.eu.newrelic.com/v2",
}

#: HTTP timeouts. The host kills a tool call at 30 s, so stay well below that.
HTTP_TIMEOUT = 20.0
PROBE_TIMEOUT = 5.0
#: Server side NRQL timeout (seconds) sent to NerdGraph.
NRQL_TIMEOUT_SECONDS = 15

DEFAULT_MAX_ROWS = 200
MAX_ROWS_CAP = 2000
MAX_OUTPUT_CHARS = 150_000
MAX_ERROR_CHARS = 300

_NOT_FOUND = "not_found"
_AUTH_EXPIRED = "auth_expired"
_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
_RATE_LIMITED = "rate_limited"
_INVALID_ARGUMENTS = "invalid_arguments"
_UPSTREAM_ERROR = "upstream_error"
_FORBIDDEN = "forbidden"

_GUID_RE = re.compile(r"[A-Za-z0-9_=+/-]{8,256}")
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:-]{1,100}")
_SINCE_RE = re.compile(r"[A-Za-z0-9 :.+/-]{1,80}")
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ][0-9:.+Zz-]{1,40})?")

_REGIONS = ("US", "EU")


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


def _graphql_url(region: str) -> str:
    override = os.environ.get(GRAPHQL_URL_ENV)
    if override:
        return override
    return GRAPHQL_URLS.get(region, GRAPHQL_URLS["US"])


def _rest_url(region: str) -> str:
    override = os.environ.get(REST_URL_ENV)
    base = override if override else REST_URLS.get(region, REST_URLS["US"])
    return base.rstrip("/")


def _http_request(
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
    return requests.request(method, url, params=params, json=json, headers=headers, timeout=timeout)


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
    """Pull a short human message out of a NerdGraph or REST error body."""
    if not payload:
        return ""
    errors = payload.get("errors")
    if isinstance(errors, list):
        parts = [
            str(item.get("message"))
            for item in errors
            if isinstance(item, dict) and item.get("message")
        ]
        if parts:
            return _clip("; ".join(parts))
    error = payload.get("error")
    if isinstance(error, dict):
        title = error.get("title") or error.get("message")
        if title:
            return _clip(str(title))
    return ""


def _raise_for_status(code: int, payload: dict[str, Any] | None) -> None:
    """Map a non-2xx HTTP status to the structured failure contract."""
    if code in (401, 403):
        raise _Fail(
            _AUTH_EXPIRED,
            "New Relic rejected the API key, or the key cannot access this resource. "
            "Check the key, its region (US/EU) and the account permissions.",
        )
    if code == 404:
        raise _Fail(_NOT_FOUND, "The requested New Relic resource was not found.")
    if code == 429:
        raise _Fail(_RATE_LIMITED, "The New Relic API rate limit was hit.", True)
    if code >= 500:
        raise _Fail(_UPSTREAM_UNAVAILABLE, "The New Relic API is unavailable.", True)
    detail = _upstream_message(payload)
    suffix = f": {detail}" if detail else ""
    raise _Fail(_UPSTREAM_ERROR, f"New Relic returned status {code}{suffix}")


def _graphql_error_failure(errors: list[Any]) -> _Fail:
    """Classify NerdGraph ``errors`` (HTTP 200) into a structured failure."""
    messages: list[str] = []
    classes: set[str] = set()
    for item in errors:
        if not isinstance(item, dict):
            continue
        if item.get("message"):
            messages.append(str(item["message"]))
        ext = item.get("extensions")
        if isinstance(ext, dict) and isinstance(ext.get("errorClass"), str):
            classes.add(ext["errorClass"])
    detail = _clip("; ".join(messages)) or "NerdGraph returned an error."
    if classes & {"TIMEOUT", "SERVER_ERROR", "INTERNAL_SERVER_ERROR"}:
        return _Fail(_UPSTREAM_UNAVAILABLE, detail, True)
    if classes & {"RATE_LIMITED", "TOO_MANY_REQUESTS"}:
        return _Fail(_RATE_LIMITED, detail, True)
    if "ACCESS_DENIED" in classes or "UNAUTHORIZED" in classes:
        return _Fail(_FORBIDDEN, detail)
    return _Fail(_UPSTREAM_ERROR, detail)


# --------------------------------------------------------------------------
# Small validation / formatting helpers
# --------------------------------------------------------------------------


def _dig(obj: Any, *path: str) -> Any:
    for part in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _nrql_quote(value: str) -> str:
    """Return ``value`` as a safely escaped NRQL single-quoted literal."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _req_str(args: dict[str, Any], key: str, *, max_len: int = 1000) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty string.")
    if len(value) > max_len:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be at most {max_len} characters.")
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


def _opt_int(args: dict[str, Any], key: str, *, lo: int = 0, hi: int = 1_000_000_000) -> int | None:
    if args.get(key) is None:
        return None
    return _int_arg(args, key, None, lo=lo, hi=hi)


def _num_arg(args: dict[str, Any], key: str) -> float | int:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a number.")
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


def _obj_arg(args: dict[str, Any], key: str, *, required: bool = True) -> dict[str, Any]:
    value = args.get(key)
    if value is None and not required:
        return {}
    if not isinstance(value, dict) or (required and not value):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a non-empty JSON object.")
    return value


def _guid_arg(args: dict[str, Any], key: str = "guid") -> str:
    value = _req_str(args, key, max_len=256)
    if _GUID_RE.fullmatch(value) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be a New Relic entity GUID.")
    return value


def _id_arg(args: dict[str, Any], key: str) -> str:
    """Return a New Relic numeric/opaque id (accepted as string or integer)."""
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' is required.")
    text = str(value)
    if _ID_RE.fullmatch(text) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an id (letters, digits, '-', '_').")
    return text


def _token_arg(args: dict[str, Any], key: str, *, required: bool = True) -> str | None:
    value = args.get(key)
    if value is None and not required:
        return None
    text = _req_str(args, key, max_len=100)
    if _TOKEN_RE.fullmatch(text) is None:
        raise _Fail(_INVALID_ARGUMENTS, f"'{key}' contains unsupported characters.")
    return text


def _since_clause(args: dict[str, Any], default: str = "1 hour ago") -> str:
    since = _opt_str(args, "since", max_len=80) or default
    if _SINCE_RE.fullmatch(since) is None:
        raise _Fail(_INVALID_ARGUMENTS, "'since' must look like '1 hour ago' or a timestamp.")
    clause = f" SINCE {since}"
    until = _opt_str(args, "until", max_len=80)
    if until is not None:
        if _SINCE_RE.fullmatch(until) is None:
            raise _Fail(_INVALID_ARGUMENTS, "'until' must look like 'now' or a timestamp.")
        clause += f" UNTIL {until}"
    return clause


def _check_mutation_errors(result: Any) -> None:
    """Raise when a NerdGraph mutation payload carries a non-empty ``errors``."""
    if not isinstance(result, dict):
        return
    errors = result.get("errors")
    if isinstance(errors, list) and errors:
        parts = []
        for item in errors:
            if isinstance(item, dict):
                text = item.get("description") or item.get("message") or item.get("type")
                if text:
                    parts.append(str(text))
        raise _Fail(_UPSTREAM_ERROR, _clip("; ".join(parts)) or "The mutation reported errors.")


def _bound_output(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep tool results bounded so one call cannot flood the caller."""
    text = json.dumps(payload, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return payload
    return {
        "truncated": True,
        "original_size_chars": len(text),
        "preview": text[:MAX_OUTPUT_CHARS],
        "hint": "Result was too large. Narrow the query, add a LIMIT or use pagination.",
    }


# --------------------------------------------------------------------------
# JSON-Schema helpers (fresh dicts on every call; never shared)
# --------------------------------------------------------------------------


def _s(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": desc, **extra}


def _i(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": desc, **extra}


def _n(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "number", "description": desc, **extra}


def _b(desc: str, **extra: Any) -> dict[str, Any]:
    return {"type": "boolean", "description": desc, **extra}


def _o(desc: str) -> dict[str, Any]:
    return {"type": "object", "description": desc}


def _e(desc: str, values: tuple[str, ...], **extra: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(values), "description": desc, **extra}


def _idp(desc: str) -> dict[str, Any]:
    return {"type": ["string", "integer"], "description": desc}


def _acct() -> dict[str, Any]:
    return _i(
        "New Relic account id. Optional when a default account is set "
        "(set_default_account) or the key can see exactly one account.",
        minimum=1,
    )


def _since_props() -> dict[str, Any]:
    return {
        "since": _s("NRQL SINCE value, e.g. '1 hour ago', '30 minutes ago', '2 days ago'."),
        "until": _s("Optional NRQL UNTIL value, e.g. 'now' or '10 minutes ago'."),
    }


def _limit_prop(default: int, cap: int) -> dict[str, Any]:
    return _i(f"Maximum rows (default {default}, max {cap}).", minimum=1, maximum=cap)


@dataclass(frozen=True)
class _Tool:
    name: str
    description: str
    props: Callable[[], dict[str, Any]]
    required: tuple[str, ...] = ()


@dataclass(frozen=True)
class _RestRead:
    """A declaratively described read-only REST v2 endpoint."""

    name: str
    description: str
    path: str
    path_args: tuple[str, ...] = ()
    #: (argument name, upstream query parameter, kind, description)
    query: tuple[tuple[str, str, str, str], ...] = ()
    paged: bool = True
    extra: dict[str, Any] = field(default_factory=dict)


_REST_READS: tuple[_RestRead, ...] = (
    _RestRead(
        "list_apm_applications",
        "List APM applications (REST v2) with health status and summary metrics "
        "(response time, throughput, error rate, apdex). Filterable; 200 per page.",
        "/applications.json",
        query=(
            ("name", "filter[name]", "str", "Filter by application name (substring)."),
            ("host", "filter[host]", "str", "Filter by host name."),
            ("ids", "filter[ids]", "str", "Comma separated application ids."),
            ("language", "filter[language]", "str", "Agent language, e.g. 'java'."),
        ),
    ),
    _RestRead(
        "get_apm_application",
        "Get one APM application by numeric application id (REST v2).",
        "/applications/{app_id}.json",
        path_args=("app_id",),
        paged=False,
    ),
    _RestRead(
        "list_apm_application_hosts",
        "List the hosts an APM application runs on (REST v2).",
        "/applications/{app_id}/hosts.json",
        path_args=("app_id",),
        query=(
            ("hostname", "filter[hostname]", "str", "Filter by host name."),
            ("ids", "filter[ids]", "str", "Comma separated host ids."),
        ),
    ),
    _RestRead(
        "get_apm_application_host",
        "Get one host of an APM application (REST v2).",
        "/applications/{app_id}/hosts/{host_id}.json",
        path_args=("app_id", "host_id"),
        paged=False,
    ),
    _RestRead(
        "list_apm_application_instances",
        "List the agent instances of an APM application (REST v2).",
        "/applications/{app_id}/instances.json",
        path_args=("app_id",),
        query=(
            ("hostname", "filter[hostname]", "str", "Filter by host name."),
            ("ids", "filter[ids]", "str", "Comma separated instance ids."),
        ),
    ),
    _RestRead(
        "list_apm_metric_names",
        "List the metric names (and value names) reported by an APM application "
        "(REST v2). Use 'name' to narrow by prefix/substring.",
        "/applications/{app_id}/metrics.json",
        path_args=("app_id",),
        query=(("name", "name", "str", "Metric name filter, e.g. 'HttpDispatcher'."),),
    ),
    _RestRead(
        "list_apm_deployments",
        "List deployment markers recorded for an APM application (REST v2).",
        "/applications/{app_id}/deployments.json",
        path_args=("app_id",),
    ),
    _RestRead(
        "list_browser_applications",
        "List Browser (RUM) applications (REST v2).",
        "/browser_applications.json",
        query=(
            ("name", "filter[name]", "str", "Filter by application name."),
            ("ids", "filter[ids]", "str", "Comma separated application ids."),
        ),
    ),
    _RestRead(
        "get_browser_application",
        "Get one Browser application by id (REST v2).",
        "/browser_applications/{browser_app_id}.json",
        path_args=("browser_app_id",),
        paged=False,
    ),
    _RestRead(
        "list_mobile_applications",
        "List Mobile applications (REST v2).",
        "/mobile_applications.json",
        query=(
            ("name", "filter[name]", "str", "Filter by application name."),
            ("ids", "filter[ids]", "str", "Comma separated application ids."),
        ),
    ),
    _RestRead(
        "get_mobile_application",
        "Get one Mobile application by id (REST v2).",
        "/mobile_applications/{mobile_app_id}.json",
        path_args=("mobile_app_id",),
        paged=False,
    ),
    _RestRead(
        "list_key_transactions",
        "List key transactions (REST v2).",
        "/key_transactions.json",
        query=(
            ("name", "filter[name]", "str", "Filter by key transaction name."),
            ("ids", "filter[ids]", "str", "Comma separated key transaction ids."),
        ),
    ),
    _RestRead(
        "get_key_transaction",
        "Get one key transaction by id (REST v2).",
        "/key_transactions/{key_transaction_id}.json",
        path_args=("key_transaction_id",),
        paged=False,
    ),
    _RestRead(
        "list_alert_violations",
        "List alert violations (REST v2, legacy but still served). Use only_open=true "
        "for currently open violations; dates are ISO 8601.",
        "/alerts_violations.json",
        query=(
            ("only_open", "only_open", "bool", "Only return open violations."),
            ("start_date", "start_date", "date", "ISO 8601 start, e.g. 2026-11-01T00:00:00Z."),
            ("end_date", "end_date", "date", "ISO 8601 end."),
        ),
    ),
    _RestRead(
        "list_alert_events",
        "List alert events (REST v2): opens, closes, acknowledgements, notifications.",
        "/alerts_events.json",
        query=(
            ("product", "filter[product]", "str", "Product, e.g. 'APM', 'Browser'."),
            ("entity_type", "filter[entity_type]", "str", "Entity type, e.g. 'Application'."),
            ("entity_id", "filter[entity_id]", "str", "Entity id."),
            ("event_type", "filter[event_type]", "str", "Event type, e.g. 'VIOLATION_OPEN'."),
        ),
    ),
)

_REST_BY_NAME = {spec.name: spec for spec in _REST_READS}

_ENTITY_DOMAINS_HELP = "domain such as APM, BROWSER, INFRA, MOBILE, SYNTH, EXT, NR1, AIOPS, VIZ"
_SEVERITIES = ("CRITICAL", "WARNING", "NOT_ALERTING", "NOT_CONFIGURED")
_PERIODS = (
    "EVERY_MINUTE",
    "EVERY_5_MINUTES",
    "EVERY_10_MINUTES",
    "EVERY_15_MINUTES",
    "EVERY_30_MINUTES",
    "EVERY_HOUR",
    "EVERY_6_HOURS",
    "EVERY_12_HOURS",
    "EVERY_DAY",
)
_INCIDENT_PREFS = ("PER_POLICY", "PER_CONDITION", "PER_CONDITION_AND_TARGET")
_OPERATORS = ("ABOVE", "ABOVE_OR_EQUALS", "BELOW", "BELOW_OR_EQUALS", "EQUALS", "NOT_EQUALS")
_VIZ = (
    "viz.line",
    "viz.area",
    "viz.bar",
    "viz.billboard",
    "viz.table",
    "viz.pie",
    "viz.stacked-bar",
    "viz.bullet",
)
_PERMISSIONS = ("PRIVATE", "PUBLIC_READ_ONLY", "PUBLIC_READ_WRITE")


def _monitor_props(*, create: bool) -> dict[str, Any]:
    props: dict[str, Any] = {
        "name": _s("Monitor name."),
        "uri": _s("URL to ping, e.g. https://example.com/health."),
        "period": _e("Check frequency.", _PERIODS),
        "status": _e("ENABLED or DISABLED (default ENABLED on create).", ("ENABLED", "DISABLED")),
        "locations": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "description": "Public location ids, e.g. ['AWS_US_EAST_1','AWS_EU_WEST_1'].",
        },
        "apdex_target": _n("Apdex target in seconds.", exclusiveMinimum=0),
        "validation_string": _s("Text that must appear in the response body."),
        "verify_ssl": _b("Validate the TLS certificate."),
        "bypass_head_request": _b("Use GET instead of HEAD."),
        "redirect_is_failure": _b("Treat redirects as failures."),
    }
    if create:
        props["account_id"] = _acct()
    else:
        props["guid"] = _s("Entity GUID of the monitor.")
    return props


def _condition_common_props() -> dict[str, Any]:
    return {
        "account_id": _acct(),
        "condition_type": _e("Condition flavour (default STATIC).", ("STATIC", "BASELINE")),
    }


_TOOLS: tuple[_Tool, ...] = (
    # ---- connection / configuration ------------------------------------
    _Tool(
        "whoami",
        "Report auth mode, region and whether a key is stored. Never returns any part of "
        "the API key.",
        dict,
    ),
    _Tool(
        "set_region",
        "Select the New Relic data center for this plugin: 'US' (api.newrelic.com) or "
        "'EU' (api.eu.newrelic.com). Connecting auto-detects it; use this to override.",
        lambda: {"region": _e("Data center region.", _REGIONS)},
        ("region",),
    ),
    _Tool(
        "set_default_account",
        "Remember a default account id so other tools can omit account_id.",
        lambda: {"account_id": _acct()},
        ("account_id",),
    ),
    _Tool(
        "get_current_user",
        "Return the user that owns the API key (id, name, email).",
        dict,
    ),
    _Tool(
        "list_accounts",
        "List the New Relic accounts the API key can access (id, name).",
        dict,
    ),
    # ---- generic NerdGraph ---------------------------------------------
    _Tool(
        "nerdgraph_query",
        "Run an arbitrary read-only NerdGraph GraphQL query. Mutations are rejected here "
        "(use nerdgraph_mutation). Pass values through 'variables'. Use "
        "nerdgraph_introspect_type to discover fields.",
        lambda: {
            "query": _s("GraphQL query document.", maxLength=20000),
            "variables": _o("GraphQL variables object."),
            "operation_name": _s("Operation name when the document holds several."),
        },
        ("query",),
    ),
    _Tool(
        "nerdgraph_mutation",
        "DESTRUCTIVE: run an arbitrary NerdGraph GraphQL mutation. It changes real New Relic "
        "configuration (alerts, dashboards, entities, ...) immediately and may be irreversible.",
        lambda: {
            "query": _s("GraphQL mutation document.", maxLength=20000),
            "variables": _o("GraphQL variables object."),
            "operation_name": _s("Operation name when the document holds several."),
        },
        ("query",),
    ),
    _Tool(
        "nerdgraph_introspect_type",
        "Introspect a NerdGraph schema type (object, input or enum) and list its fields, "
        "argument-free types and enum values. Helps build queries/mutations.",
        lambda: {"type_name": _s("Exact type name, e.g. 'AlertsNrqlConditionStaticInput'.")},
        ("type_name",),
    ),
    # ---- NRQL -----------------------------------------------------------
    _Tool(
        "run_nrql",
        "Run one NRQL query against an account and return result rows. Include a LIMIT and "
        "time range in the query. Read-only.",
        lambda: {
            "nrql": _s(
                'NRQL, e.g. "SELECT count(*) FROM Transaction SINCE 1 hour ago".', maxLength=4000
            ),
            "account_id": _acct(),
            "max_rows": _limit_prop(DEFAULT_MAX_ROWS, MAX_ROWS_CAP),
        },
        ("nrql",),
    ),
    _Tool(
        "run_nrql_batch",
        "Run up to 5 NRQL queries in one NerdGraph request (same account).",
        lambda: {
            "queries": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 5,
                "description": "NRQL query strings.",
            },
            "account_id": _acct(),
            "max_rows": _limit_prop(DEFAULT_MAX_ROWS, MAX_ROWS_CAP),
        },
        ("queries",),
    ),
    _Tool(
        "list_event_types",
        "List the event types (NRQL FROM tables) that reported data in the account recently.",
        lambda: {"account_id": _acct(), **_since_props()},
    ),
    _Tool(
        "list_event_attributes",
        "List the attribute names available on an event type (NRQL keyset()).",
        lambda: {
            "event_type": _s("Event type, e.g. Transaction, Log, SystemSample."),
            "account_id": _acct(),
            **_since_props(),
        },
        ("event_type",),
    ),
    _Tool(
        "list_metric_names",
        "List dimensional metric names from the Metric event type, optionally filtered by "
        "a substring.",
        lambda: {
            "contains": _s("Substring the metric name must contain."),
            "account_id": _acct(),
            "limit": _limit_prop(200, 1000),
            **_since_props(),
        },
    ),
    _Tool(
        "query_logs",
        "Search New Relic Logs (NRQL on the Log event type) with simple filters. Returns "
        "newest first.",
        lambda: {
            "message_contains": _s("Substring the log message must contain."),
            "level": _s("Log level, e.g. ERROR, WARN, INFO."),
            "service_name": _s("Match service.name or entity.name."),
            "where": _s("Extra NRQL WHERE fragment, e.g. \"hostname = 'web-1'\"."),
            "account_id": _acct(),
            "limit": _limit_prop(50, 500),
            **_since_props(),
        },
    ),
    _Tool(
        "get_data_ingest",
        "Report data ingest (GB) per usage metric from NrConsumption for the account.",
        lambda: {"account_id": _acct(), **_since_props()},
    ),
    # ---- entities ---------------------------------------------------------
    _Tool(
        "search_entities",
        "Search the entity platform (applications, hosts, monitors, dashboards, workloads, "
        "...). Combine filters or pass a raw entity-search query. Paginate with cursor.",
        lambda: {
            "query": _s("Raw entity search query, e.g. \"domain = 'APM' AND name LIKE 'shop'\"."),
            "name": _s("Name contains (case-insensitive)."),
            "domain": _s(f"Entity {_ENTITY_DOMAINS_HELP}."),
            "type": _s("Entity type, e.g. APPLICATION, HOST, MONITOR, DASHBOARD, WORKLOAD."),
            "tag_key": _s("Tag key to match (requires tag_value)."),
            "tag_value": _s("Tag value to match (requires tag_key)."),
            "alert_severity": _e("Current alert severity.", _SEVERITIES),
            "reporting": _b("Only entities that are (or are not) reporting."),
            "account_id": _acct(),
            "include_tags": _b("Include each entity's tags."),
            "cursor": _s("nextCursor from a previous page."),
        },
    ),
    _Tool(
        "get_entity",
        "Get one entity by GUID: name, type, domain, account, alert severity, permalink and tags.",
        lambda: {"guid": _s("Entity GUID.")},
        ("guid",),
    ),
    _Tool(
        "get_entity_golden_metrics",
        "Get the golden-metric definitions (name, unit, NRQL) of an entity.",
        lambda: {"guid": _s("Entity GUID.")},
        ("guid",),
    ),
    _Tool(
        "get_related_entities",
        "List entities related to an entity (calls, hosts, contains, ...).",
        lambda: {"guid": _s("Entity GUID.")},
        ("guid",),
    ),
    _Tool(
        "add_entity_tags",
        "Add tag values to an entity (existing values of the same key are kept).",
        lambda: {
            "guid": _s("Entity GUID."),
            "tags": {
                "type": "array",
                "minItems": 1,
                "description": "Tags to add.",
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string"},
                        "values": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                    },
                    "required": ["key", "values"],
                    "additionalProperties": False,
                },
            },
        },
        ("guid", "tags"),
    ),
    _Tool(
        "replace_entity_tags",
        "DESTRUCTIVE: replace the values of the given tag keys on an entity.",
        lambda: {
            "guid": _s("Entity GUID."),
            "tags": {
                "type": "array",
                "minItems": 1,
                "description": "Tags whose values replace the current ones.",
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string"},
                        "values": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                    },
                    "required": ["key", "values"],
                    "additionalProperties": False,
                },
            },
        },
        ("guid", "tags"),
    ),
    _Tool(
        "delete_entity_tag_keys",
        "DESTRUCTIVE: delete whole tag keys (all their values) from an entity.",
        lambda: {
            "guid": _s("Entity GUID."),
            "tag_keys": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "description": "Tag keys to delete.",
            },
        },
        ("guid", "tag_keys"),
    ),
    _Tool(
        "delete_entity_tag_values",
        "DESTRUCTIVE: delete specific tag values from an entity.",
        lambda: {
            "guid": _s("Entity GUID."),
            "tag_values": {
                "type": "array",
                "minItems": 1,
                "description": "Key/value pairs to delete.",
                "items": {
                    "type": "object",
                    "properties": {"key": {"type": "string"}, "value": {"type": "string"}},
                    "required": ["key", "value"],
                    "additionalProperties": False,
                },
            },
        },
        ("guid", "tag_values"),
    ),
    _Tool(
        "delete_entities",
        "DESTRUCTIVE: delete entities by GUID (NerdGraph entityDelete; supported for "
        "external-service and repository entities). Cannot be undone.",
        lambda: {
            "guids": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 25,
                "description": "Entity GUIDs to delete.",
            }
        },
        ("guids",),
    ),
    _Tool(
        "delete_agent_application",
        "DESTRUCTIVE: delete an APM/Browser/Mobile application entity that has not reported "
        "data for 12+ hours. Cannot be undone.",
        lambda: {"guid": _s("Entity GUID of the application.")},
        ("guid",),
    ),
    # ---- APM via NRQL --------------------------------------------------------
    _Tool(
        "apm_app_summary",
        "APM health summary from Transaction events: requests, throughput/min, average and "
        "p95 response time (ms) and error rate (%).",
        lambda: {
            "app_name": _s("APM application name (appName)."),
            "transaction_type": _e("Web, Other or any (default Web).", ("Web", "Other", "any")),
            "account_id": _acct(),
            **_since_props(),
        },
        ("app_name",),
    ),
    _Tool(
        "apm_timeseries",
        "APM time series for throughput, response time, p95 response time or error rate.",
        lambda: {
            "app_name": _s("APM application name (appName)."),
            "metric": _e(
                "Which series.", ("throughput", "response_time", "p95_response_time", "error_rate")
            ),
            "bucket": _s("TIMESERIES bucket, e.g. '5 minutes' (default AUTO)."),
            "account_id": _acct(),
            **_since_props(),
        },
        ("app_name", "metric"),
    ),
    _Tool(
        "apm_top_transactions",
        "Top transactions of an APM application ranked by slowest, total time, requests or errors.",
        lambda: {
            "app_name": _s("APM application name (appName)."),
            "order_by": _e(
                "Ranking (default most_time).",
                ("slowest", "most_time", "most_requests", "most_errors"),
            ),
            "limit": _limit_prop(10, 100),
            "account_id": _acct(),
            **_since_props(),
        },
        ("app_name",),
    ),
    _Tool(
        "apm_recent_errors",
        "Most recent APM transaction errors (class, message, transaction, trace id).",
        lambda: {
            "app_name": _s("APM application name (appName)."),
            "limit": _limit_prop(25, 200),
            "account_id": _acct(),
            **_since_props(),
        },
        ("app_name",),
    ),
    _Tool(
        "apm_error_summary",
        "APM error counts grouped by error class and message.",
        lambda: {
            "app_name": _s("APM application name (appName)."),
            "limit": _limit_prop(20, 100),
            "account_id": _acct(),
            **_since_props(),
        },
        ("app_name",),
    ),
    _Tool(
        "get_trace_spans",
        "Fetch the spans of a distributed trace by trace id (name, service, duration, error).",
        lambda: {
            "trace_id": _s("Distributed trace id."),
            "limit": _limit_prop(200, 2000),
            "account_id": _acct(),
            **_since_props(),
        },
        ("trace_id",),
    ),
    _Tool(
        "browser_summary",
        "Browser (RUM) summary from PageView events: page views and load-time percentiles, "
        "optionally faceted.",
        lambda: {
            "app_name": _s("Browser application name (appName)."),
            "facet": _e(
                "Optional facet (default none).",
                ("none", "pageUrl", "browserFamily", "countryCode", "deviceType"),
            ),
            "limit": _limit_prop(20, 200),
            "account_id": _acct(),
            **_since_props(),
        },
        ("app_name",),
    ),
    _Tool(
        "infra_host_summary",
        "Infrastructure host snapshot (CPU, memory, disk, load) from SystemSample, per host.",
        lambda: {
            "hostname_contains": _s("Only hosts whose hostname contains this text."),
            "limit": _limit_prop(25, 200),
            "account_id": _acct(),
            **_since_props(),
        },
    ),
    _Tool(
        "k8s_pod_status",
        "Kubernetes pod status/readiness from K8sPodSample, per pod.",
        lambda: {
            "cluster_name": _s("Kubernetes cluster name."),
            "namespace": _s("Optional namespace."),
            "limit": _limit_prop(50, 500),
            "account_id": _acct(),
            **_since_props(),
        },
        ("cluster_name",),
    ),
    _Tool(
        "synthetics_results",
        "Synthetic monitor check results from SyntheticCheck: raw checks or a per-location "
        "success/latency summary.",
        lambda: {
            "monitor_name": _s("Monitor name."),
            "summarize": _b("Return a per-location summary instead of raw checks."),
            "limit": _limit_prop(25, 500),
            "account_id": _acct(),
            **_since_props(),
        },
        ("monitor_name",),
    ),
    # ---- APM REST write tools ------------------------------------------------
    _Tool(
        "get_apm_metric_data",
        "Fetch metric timeslice data for an APM application (REST v2). Supply metric names "
        "and the value names to return (e.g. 'average_response_time').",
        lambda: {
            "app_id": _i("Numeric APM application id.", minimum=1),
            "names": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 20,
                "description": "Metric names, e.g. ['HttpDispatcher'].",
            },
            "values": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 20,
                "description": "Value names, e.g. ['call_count','average_response_time'].",
            },
            "from": _s("ISO 8601 start time."),
            "to": _s("ISO 8601 end time."),
            "period": _i("Timeslice period in seconds.", minimum=60),
            "summarize": _b("Return one summary value instead of timeslices."),
        },
        ("app_id", "names"),
    ),
    _Tool(
        "update_apm_application",
        "Update an APM application's name or settings (apdex thresholds, RUM) via REST v2.",
        lambda: {
            "app_id": _i("Numeric APM application id.", minimum=1),
            "name": _s("New application name."),
            "app_apdex_threshold": _n("Server apdex T in seconds.", exclusiveMinimum=0),
            "end_user_apdex_threshold": _n("End-user apdex T in seconds.", exclusiveMinimum=0),
            "enable_real_user_monitoring": _b("Enable browser real user monitoring."),
        },
        ("app_id",),
    ),
    _Tool(
        "create_apm_deployment",
        "Record a deployment marker on an APM application (REST v2).",
        lambda: {
            "app_id": _i("Numeric APM application id.", minimum=1),
            "revision": _s("Revision / version string (required)."),
            "changelog": _s("What changed."),
            "description": _s("Deployment description."),
            "user": _s("Who deployed."),
            "timestamp": _s("ISO 8601 deployment time (default now)."),
        },
        ("app_id", "revision"),
    ),
    _Tool(
        "delete_apm_deployment",
        "DESTRUCTIVE: delete a deployment marker from an APM application (REST v2).",
        lambda: {
            "app_id": _i("Numeric APM application id.", minimum=1),
            "deployment_id": _i("Deployment id.", minimum=1),
        },
        ("app_id", "deployment_id"),
    ),
    _Tool(
        "create_change_tracking_deployment",
        "Record a change-tracking deployment event on any entity (NerdGraph "
        "changeTrackingCreateDeployment).",
        lambda: {
            "entity_guid": _s("GUID of the entity being deployed."),
            "version": _s("Version string (required)."),
            "description": _s("Description."),
            "user": _s("Who deployed."),
            "commit": _s("Commit sha."),
            "changelog": _s("Change log text or URL."),
            "deployment_type": _e(
                "Deployment strategy.",
                ("BASIC", "BLUE_GREEN", "CANARY", "OTHER", "ROLLING", "SHADOW"),
            ),
            "deep_link": _s("Link to the deployment in your CD tool."),
            "group_id": _s("Group id for related deployments."),
        },
        ("entity_guid", "version"),
    ),
    # ---- alert policies --------------------------------------------------------
    _Tool(
        "list_alert_policies",
        "List alert policies of an account (NerdGraph). Paginate with cursor.",
        lambda: {
            "account_id": _acct(),
            "name": _s("Policy name filter."),
            "cursor": _s("nextCursor from a previous page."),
        },
    ),
    _Tool(
        "get_alert_policy",
        "Get one alert policy by id.",
        lambda: {"account_id": _acct(), "policy_id": _idp("Policy id.")},
        ("policy_id",),
    ),
    _Tool(
        "create_alert_policy",
        "Create an alert policy.",
        lambda: {
            "account_id": _acct(),
            "name": _s("Policy name."),
            "incident_preference": _e(
                "How violations roll into issues (default PER_POLICY).", _INCIDENT_PREFS
            ),
        },
        ("name",),
    ),
    _Tool(
        "update_alert_policy",
        "Rename an alert policy and/or change its incident preference.",
        lambda: {
            "account_id": _acct(),
            "policy_id": _idp("Policy id."),
            "name": _s("New name."),
            "incident_preference": _e("New incident preference.", _INCIDENT_PREFS),
        },
        ("policy_id",),
    ),
    _Tool(
        "delete_alert_policy",
        "DESTRUCTIVE: delete an alert policy and all of its conditions. Cannot be undone.",
        lambda: {"account_id": _acct(), "policy_id": _idp("Policy id.")},
        ("policy_id",),
    ),
    # ---- alert conditions ------------------------------------------------------
    _Tool(
        "list_nrql_conditions",
        "List NRQL alert conditions, optionally for one policy or by name substring.",
        lambda: {
            "account_id": _acct(),
            "policy_id": _idp("Only conditions of this policy."),
            "name_contains": _s("Condition name substring."),
            "cursor": _s("nextCursor from a previous page."),
        },
    ),
    _Tool(
        "get_nrql_condition",
        "Get one NRQL alert condition (query, terms, signal settings) by id.",
        lambda: {"account_id": _acct(), "condition_id": _idp("Condition id.")},
        ("condition_id",),
    ),
    _Tool(
        "create_nrql_condition",
        "Create a NRQL alert condition in a policy (static or baseline). Use the shorthand "
        "fields or pass 'extra' to set any other NerdGraph condition-input field.",
        lambda: {
            **_condition_common_props(),
            "policy_id": _idp("Policy id the condition belongs to."),
            "name": _s("Condition name."),
            "nrql_query": _s("NRQL query the condition evaluates.", maxLength=4000),
            "operator": _e("Threshold operator (default ABOVE).", _OPERATORS),
            "threshold": _n("Critical threshold value."),
            "threshold_duration": _i(
                "Seconds the threshold must be breached (60-86400, default 300).",
                minimum=60,
                maximum=86400,
            ),
            "threshold_occurrences": _e(
                "ALL or AT_LEAST_ONCE (default ALL).", ("ALL", "AT_LEAST_ONCE")
            ),
            "priority": _e(
                "Priority of the main term (default CRITICAL).", ("CRITICAL", "WARNING")
            ),
            "warning_threshold": _n("Optional warning threshold (adds a WARNING term)."),
            "enabled": _b("Enable the condition (default true)."),
            "description": _s("Condition description."),
            "runbook_url": _s("Runbook URL."),
            "value_function": _e(
                "Static only: SINGLE_VALUE or SUM (default SINGLE_VALUE).", ("SINGLE_VALUE", "SUM")
            ),
            "baseline_direction": _e(
                "Baseline only: direction to alert on.",
                ("LOWER_ONLY", "UPPER_AND_LOWER", "UPPER_ONLY"),
            ),
            "aggregation_window": _i("Signal aggregation window seconds.", minimum=1),
            "aggregation_method": _e(
                "Signal aggregation method.", ("EVENT_FLOW", "EVENT_TIMER", "CADENCE")
            ),
            "aggregation_delay": _i("Signal aggregation delay seconds.", minimum=0),
            "aggregation_timer": _i("Signal aggregation timer seconds.", minimum=0),
            "violation_time_limit_seconds": _i("Auto-close violations after N seconds.", minimum=1),
            "extra": _o("Extra condition-input fields merged on top (raw NerdGraph names)."),
        },
        ("policy_id", "name", "nrql_query", "threshold"),
    ),
    _Tool(
        "update_nrql_condition",
        "Update a NRQL alert condition. 'condition' is the (partial) NerdGraph update input, "
        'e.g. {"enabled": false} or {"nrql": {"query": "..."}}; shorthand name/enabled '
        "are merged in.",
        lambda: {
            **_condition_common_props(),
            "condition_id": _idp("Condition id."),
            "condition": _o("Partial NerdGraph update input."),
            "name": _s("New name."),
            "enabled": _b("Enable or disable the condition."),
        },
        ("condition_id",),
    ),
    _Tool(
        "delete_alert_condition",
        "DESTRUCTIVE: delete an alert condition (any type). Cannot be undone.",
        lambda: {"account_id": _acct(), "condition_id": _idp("Condition id.")},
        ("condition_id",),
    ),
    # ---- muting rules ----------------------------------------------------------
    _Tool(
        "list_muting_rules",
        "List alert muting rules of an account.",
        lambda: {"account_id": _acct()},
    ),
    _Tool(
        "get_muting_rule",
        "Get one muting rule by id.",
        lambda: {"account_id": _acct(), "rule_id": _idp("Muting rule id.")},
        ("rule_id",),
    ),
    _Tool(
        "create_muting_rule",
        "Create an alert muting rule. 'rule' follows AlertsMutingRuleInput, e.g. "
        '{"name":"Maint","enabled":true,"condition":{"operator":"AND",'
        '"conditions":[{"attribute":"tags.env","operator":"EQUALS","values":["prod"]}]},'
        '"schedule":{"startTime":"2026-12-01T02:00:00","endTime":"2026-12-01T04:00:00",'
        '"timeZone":"UTC"}}.',
        lambda: {"account_id": _acct(), "rule": _o("AlertsMutingRuleInput object.")},
        ("rule",),
    ),
    _Tool(
        "update_muting_rule",
        "Update a muting rule (partial AlertsMutingRuleUpdateInput).",
        lambda: {
            "account_id": _acct(),
            "rule_id": _idp("Muting rule id."),
            "rule": _o("AlertsMutingRuleUpdateInput object."),
        },
        ("rule_id", "rule"),
    ),
    _Tool(
        "delete_muting_rule",
        "DESTRUCTIVE: delete a muting rule.",
        lambda: {"account_id": _acct(), "rule_id": _idp("Muting rule id.")},
        ("rule_id",),
    ),
    # ---- issues / incidents / notifications ---------------------------------------
    _Tool(
        "list_alert_issues",
        "List alert issues (NrAiIssue) with latest state, priority, policy and condition. "
        "Filter by priority or by whether the latest event is open.",
        lambda: {
            "priority": _e("Optional priority filter.", ("CRITICAL", "HIGH", "MEDIUM", "LOW")),
            "limit": _limit_prop(25, 500),
            "account_id": _acct(),
            **_since_props(),
        },
    ),
    _Tool(
        "list_alert_incidents",
        "List alert incidents (NrAiIncident) with latest event, priority, policy and condition.",
        lambda: {
            "priority": _e("Optional priority filter.", ("CRITICAL", "HIGH", "MEDIUM", "LOW")),
            "limit": _limit_prop(25, 500),
            "account_id": _acct(),
            **_since_props(),
        },
    ),
    _Tool(
        "list_notification_destinations",
        "List notification destinations (webhook, email, Slack, PagerDuty, ...).",
        lambda: {"account_id": _acct(), "cursor": _s("nextCursor from a previous page.")},
    ),
    _Tool(
        "list_notification_channels",
        "List notification channels bound to destinations.",
        lambda: {"account_id": _acct(), "cursor": _s("nextCursor from a previous page.")},
    ),
    _Tool(
        "list_workflows",
        "List alert workflows (issue filters routed to notification channels).",
        lambda: {"account_id": _acct(), "cursor": _s("nextCursor from a previous page.")},
    ),
    # ---- dashboards ------------------------------------------------------------------
    _Tool(
        "list_dashboards",
        "List dashboards (entity search type DASHBOARD).",
        lambda: {
            "name": _s("Name contains."),
            "account_id": _acct(),
            "cursor": _s("nextCursor from a previous page."),
        },
    ),
    _Tool(
        "get_dashboard",
        "Get a dashboard with its pages and widgets (title, layout, visualization, NRQL).",
        lambda: {"guid": _s("Dashboard entity GUID.")},
        ("guid",),
    ),
    _Tool(
        "create_dashboard",
        "Create a dashboard from a full DashboardInput object (name, permissions, pages with "
        "widgets). See create_dashboard_from_nrql for a simpler form.",
        lambda: {"account_id": _acct(), "dashboard": _o("DashboardInput object.")},
        ("dashboard",),
    ),
    _Tool(
        "create_dashboard_from_nrql",
        "Create a dashboard with one page where each widget is a NRQL query laid out in a "
        "3-column grid.",
        lambda: {
            "account_id": _acct(),
            "name": _s("Dashboard name."),
            "description": _s("Dashboard description."),
            "permissions": _e("Visibility (default PUBLIC_READ_WRITE).", _PERMISSIONS),
            "page_name": _s("Page name (default: dashboard name)."),
            "widgets": {
                "type": "array",
                "minItems": 1,
                "maxItems": 30,
                "description": "Widgets.",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "nrql": {"type": "string"},
                        "visualization": {"type": "string", "enum": list(_VIZ)},
                        "width": {"type": "integer", "minimum": 1, "maximum": 12},
                        "height": {"type": "integer", "minimum": 1, "maximum": 12},
                    },
                    "required": ["title", "nrql"],
                    "additionalProperties": False,
                },
            },
        },
        ("name", "widgets"),
    ),
    _Tool(
        "update_dashboard",
        "DESTRUCTIVE: replace a dashboard with a complete DashboardUpdateInput. Pages and "
        "widgets omitted from the input (by guid/id) are removed.",
        lambda: {
            "guid": _s("Dashboard entity GUID."),
            "dashboard": _o("Complete DashboardUpdateInput object."),
        },
        ("guid", "dashboard"),
    ),
    _Tool(
        "add_dashboard_widgets",
        "Append NRQL widgets to an existing dashboard page, preserving its current widgets.",
        lambda: {
            "dashboard_guid": _s("Dashboard entity GUID."),
            "page_guid": _s("Page GUID (default: first page)."),
            "account_id": _acct(),
            "widgets": {
                "type": "array",
                "minItems": 1,
                "maxItems": 30,
                "description": "Widgets to add.",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "nrql": {"type": "string"},
                        "visualization": {"type": "string", "enum": list(_VIZ)},
                        "width": {"type": "integer", "minimum": 1, "maximum": 12},
                        "height": {"type": "integer", "minimum": 1, "maximum": 12},
                    },
                    "required": ["title", "nrql"],
                    "additionalProperties": False,
                },
            },
        },
        ("dashboard_guid", "widgets"),
    ),
    _Tool(
        "delete_dashboard",
        "DESTRUCTIVE: delete a dashboard (logical delete, restorable through NerdGraph "
        "dashboardUndelete).",
        lambda: {"guid": _s("Dashboard entity GUID.")},
        ("guid",),
    ),
    _Tool(
        "create_dashboard_snapshot_url",
        "Create a public, static snapshot URL for a dashboard PAGE guid. Anyone with the URL "
        "can view it.",
        lambda: {"page_guid": _s("Dashboard page entity GUID (see get_dashboard).")},
        ("page_guid",),
    ),
    # ---- synthetics / workloads -----------------------------------------------------------
    _Tool(
        "list_synthetic_monitors",
        "List synthetic monitors (entity search domain SYNTH, type MONITOR).",
        lambda: {
            "name": _s("Name contains."),
            "account_id": _acct(),
            "cursor": _s("nextCursor from a previous page."),
        },
    ),
    _Tool(
        "create_synthetic_ping_monitor",
        "Create a simple (ping) synthetic monitor.",
        lambda: _monitor_props(create=True),
        ("name", "uri", "period", "locations"),
    ),
    _Tool(
        "update_synthetic_ping_monitor",
        "Update a simple (ping) synthetic monitor; only supplied fields change.",
        lambda: _monitor_props(create=False),
        ("guid",),
    ),
    _Tool(
        "delete_synthetic_monitor",
        "DESTRUCTIVE: delete a synthetic monitor by entity GUID. Cannot be undone.",
        lambda: {"guid": _s("Monitor entity GUID.")},
        ("guid",),
    ),
    _Tool(
        "list_workloads",
        "List workloads (entity search type WORKLOAD).",
        lambda: {
            "name": _s("Name contains."),
            "account_id": _acct(),
            "cursor": _s("nextCursor from a previous page."),
        },
    ),
)

_TOOL_NAMES = {tool.name for tool in _TOOLS} | set(_REST_BY_NAME)


def _rest_schema(spec: _RestRead) -> dict[str, Any]:
    props: dict[str, Any] = {
        arg: _i(f"Numeric {arg.replace('_', ' ')}.", minimum=1) for arg in spec.path_args
    }
    for arg, _param, kind, desc in spec.query:
        if kind == "bool":
            props[arg] = _b(desc)
        else:
            props[arg] = _s(desc)
    if spec.paged:
        props["page"] = _i("Page number (1-based).", minimum=1, maximum=10000)
    return {
        "type": "object",
        "properties": props,
        "required": list(spec.path_args),
        "additionalProperties": False,
    }


# --------------------------------------------------------------------------
# GraphQL documents
# --------------------------------------------------------------------------

_Q_PROBE = "{ actor { user { id } } }"
_Q_USER = "{ actor { user { id name email } } }"
_Q_ACCOUNTS = "{ actor { accounts { id name } } }"

_Q_NRQL = (
    "query($id: Int!, $nrql: Nrql!, $timeout: Seconds) { actor { account(id: $id) { "
    "nrql(query: $nrql, timeout: $timeout) { results totalResult "
    "metadata { eventTypes facets messages timeWindow { since until } } } } } }"
)

_ENTITY_FIELDS = "guid name type domain entityType accountId reporting permalink alertSeverity"

_Q_INTROSPECT = (
    "query($name: String!) { __type(name: $name) { name kind description "
    "fields { name description type { ...T } } "
    "inputFields { name description type { ...T } } "
    "enumValues { name description } } } "
    "fragment T on __Type { name kind ofType { name kind ofType { name kind ofType "
    "{ name kind ofType { name kind } } } } }"
)


def _strip_graphql(text: str) -> str:
    """Remove comments and string literals so keyword checks see only syntax."""
    text = re.sub(r'"""[\s\S]*?"""', '""', text)
    text = re.sub(r'"(?:\\.|[^"\\\n])*"', '""', text)
    return re.sub(r"#[^\n]*", "", text)


def _is_mutation(document: str) -> bool:
    return re.search(r"\bmutation\b", _strip_graphql(document)) is not None


def _is_subscription(document: str) -> bool:
    return re.search(r"\bsubscription\b", _strip_graphql(document)) is not None


# --------------------------------------------------------------------------
# The plugin
# --------------------------------------------------------------------------


class NewRelicPlugin(MCPPlugin):
    """New Relic connector backed by one stored User API key."""

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._statuses: dict[str, Status] = {}

    # --- required methods --------------------------------------------

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.API_KEY]

    def list_tools(self) -> list[Tool]:
        tools: list[Tool] = []
        for spec in _TOOLS:
            tools.append(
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
            )
        for rest in _REST_READS:
            tools.append(
                Tool(
                    name=rest.name,
                    description=rest.description,
                    input_schema=_rest_schema(rest),
                )
            )
        return tools

    def connect(self) -> ConnectResult:
        if self._api_key() is None:
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return ConnectResult(status=Status.NOT_CONNECTED, message="No API key.")
        status = self._probe(detect_region=True)
        self._statuses[self.ctx.account_id] = status
        messages = {
            Status.CONNECTED: "Connected with the stored New Relic API key.",
            Status.AUTH_EXPIRED: "New Relic rejected the API key.",
        }
        return ConnectResult(
            status=status, message=messages.get(status, "New Relic is unavailable.")
        )

    def ping(self) -> Status:
        if self._api_key() is None:
            self._statuses[self.ctx.account_id] = Status.NOT_CONNECTED
            return Status.NOT_CONNECTED
        status = self._probe(detect_region=False)
        self._statuses[self.ctx.account_id] = status
        return status

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        if name not in _TOOL_NAMES:
            return ToolResult.failure(_NOT_FOUND, f"Unknown tool: {name}")
        if not isinstance(args, dict):
            return ToolResult.failure(_INVALID_ARGUMENTS, "Arguments must be an object.")
        try:
            if name in _REST_BY_NAME:
                result = self._rest_read(_REST_BY_NAME[name], args)
            else:
                handler = getattr(self, f"_tool_{name}")
                result = handler(args)
        except _Fail as failure:
            return ToolResult.failure(failure.code, failure.message, failure.retryable)
        return ToolResult.success(_bound_output(result))

    # --- optional hooks ----------------------------------------------

    def on_api_key_set(self, api_key: str) -> None:
        """Forget an auto-picked default account; a new key may see other accounts."""
        if self.ctx.storage.get(DEFAULT_ACCOUNT_AUTO_KEY) is True:
            self.ctx.storage.delete(DEFAULT_ACCOUNT_KEY)
            self.ctx.storage.delete(DEFAULT_ACCOUNT_AUTO_KEY)

    # --- credential / config helpers ---------------------------------

    def _api_key(self) -> str | None:
        key = self.ctx.secrets.get(CORE_API_KEY)
        return key if isinstance(key, str) and key else None

    def _require_key(self) -> str:
        key = self._api_key()
        if key is None:
            raise _Fail(_AUTH_EXPIRED, "No New Relic API key is stored. Connect the plugin.")
        return key

    def _region(self) -> str:
        stored = self.ctx.storage.get(REGION_KEY)
        if isinstance(stored, str) and stored in _REGIONS:
            return stored
        env = os.environ.get(REGION_ENV, "").upper()
        return env if env in _REGIONS else "US"

    # --- connection probe --------------------------------------------

    def _probe_region(self, region: str) -> Status:
        key = self._api_key()
        if key is None:
            return Status.NOT_CONNECTED
        try:
            response = _http_request(
                "POST",
                _graphql_url(region),
                json={"query": _Q_PROBE},
                headers={
                    "API-Key": key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                timeout=PROBE_TIMEOUT,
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

    def _probe(self, *, detect_region: bool) -> Status:
        region = self._region()
        status = self._probe_region(region)
        if status is Status.AUTH_EXPIRED and detect_region and not os.environ.get(GRAPHQL_URL_ENV):
            other = "EU" if region == "US" else "US"
            if self._probe_region(other) is Status.CONNECTED:
                self.ctx.storage.set(REGION_KEY, other)
                self.ctx.log("info", f"Detected New Relic region {other}.")
                return Status.CONNECTED
        elif status is Status.CONNECTED and detect_region:
            self.ctx.storage.set(REGION_KEY, region)
        return status

    # --- upstream plumbing -------------------------------------------

    def _send(
        self,
        method: str,
        url: str,
        *,
        header_name: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float = HTTP_TIMEOUT,
    ) -> Any:
        key = self._require_key()
        headers = {header_name: key, "Accept": "application/json"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        try:
            return _http_request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "The New Relic API is unavailable.", True) from exc

    def _gql_raw(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, list[Any]]:
        body: dict[str, Any] = {"query": query}
        if variables:
            body["variables"] = variables
        response = self._send(
            "POST",
            _graphql_url(self._region()),
            header_name="API-Key",
            json_body=body,
        )
        code = int(response.status_code)
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code, payload)
        if payload is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "NerdGraph returned an invalid response.", True)
        errors = payload.get("errors")
        data = payload.get("data")
        return (data if isinstance(data, dict) else None), (
            errors if isinstance(errors, list) else []
        )

    def _gql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        data, errors = self._gql_raw(query, variables)
        if errors:
            raise _graphql_error_failure(errors)
        if data is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "NerdGraph returned no data.", True)
        return data

    def _rest(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        response = self._send(
            method,
            f"{_rest_url(self._region())}{path}",
            header_name="Api-Key",
            params=params,
            json_body=json_body,
        )
        code = int(response.status_code)
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code, payload)
        if payload is None:
            if allow_empty:
                return {}
            raise _Fail(
                _UPSTREAM_UNAVAILABLE, "The New Relic API returned an invalid response.", True
            )
        return payload

    # --- account / NRQL helpers --------------------------------------

    def _accounts(self) -> list[dict[str, Any]]:
        data = self._gql(_Q_ACCOUNTS)
        raw = _dig(data, "actor", "accounts")
        if not isinstance(raw, list):
            return []
        return [
            {"id": item.get("id"), "name": item.get("name")}
            for item in raw
            if isinstance(item, dict)
        ]

    def _account_id(self, args: dict[str, Any]) -> int:
        if args.get("account_id") is not None:
            return _int_arg(args, "account_id", None, lo=1)
        stored = self.ctx.storage.get(DEFAULT_ACCOUNT_KEY)
        if isinstance(stored, int) and not isinstance(stored, bool) and stored > 0:
            return stored
        accounts = self._accounts()
        if len(accounts) == 1 and isinstance(accounts[0].get("id"), int):
            account = int(accounts[0]["id"])
            self.ctx.storage.set(DEFAULT_ACCOUNT_KEY, account)
            self.ctx.storage.set(DEFAULT_ACCOUNT_AUTO_KEY, True)
            return account
        listing = ", ".join(f"{a['id']} ({a['name']})" for a in accounts[:20]) or "none visible"
        raise _Fail(
            _INVALID_ARGUMENTS,
            "'account_id' is required (or call set_default_account). "
            f"Accessible accounts: {listing}.",
        )

    def _run_nrql(
        self, account_id: int, nrql: str, max_rows: int = DEFAULT_MAX_ROWS
    ) -> dict[str, Any]:
        data = self._gql(_Q_NRQL, {"id": account_id, "nrql": nrql, "timeout": NRQL_TIMEOUT_SECONDS})
        node = _dig(data, "actor", "account", "nrql")
        if not isinstance(node, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "NerdGraph returned an unexpected shape.", True)
        return _nrql_payload(node, nrql, max_rows)

    def _nrql_tool(
        self, args: dict[str, Any], nrql: str, *, default_rows: int = 200
    ) -> dict[str, Any]:
        account = self._account_id(args)
        rows = _int_arg(args, "max_rows", default_rows, lo=1, hi=MAX_ROWS_CAP)
        return self._run_nrql(account, nrql, rows)

    # --- configuration tools -----------------------------------------

    def _tool_whoami(self, args: dict[str, Any]) -> dict[str, Any]:
        stored = self.ctx.storage.get(DEFAULT_ACCOUNT_KEY)
        return {
            "mode": AuthMode.API_KEY.value,
            "connected": self._api_key() is not None and self._statuses.get(
                self.ctx.account_id, Status.NOT_CONNECTED
            ) is Status.CONNECTED,
            "credential_present": self._api_key() is not None,
            "region": self._region(),
            "default_account_id": stored if isinstance(stored, int) else None,
        }

    def _tool_set_region(self, args: dict[str, Any]) -> dict[str, Any]:
        region = _enum_arg(args, "region", _REGIONS)
        self.ctx.storage.set(REGION_KEY, region)
        return {"region": region}

    def _tool_set_default_account(self, args: dict[str, Any]) -> dict[str, Any]:
        account = _int_arg(args, "account_id", None, lo=1)
        self.ctx.storage.set(DEFAULT_ACCOUNT_KEY, account)
        self.ctx.storage.delete(DEFAULT_ACCOUNT_AUTO_KEY)
        return {"default_account_id": account}

    def _tool_get_current_user(self, args: dict[str, Any]) -> dict[str, Any]:
        user = _dig(self._gql(_Q_USER), "actor", "user")
        return {"user": user if isinstance(user, dict) else None}

    def _tool_list_accounts(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"accounts": self._accounts()}

    # --- generic NerdGraph tools -------------------------------------

    def _run_document(self, args: dict[str, Any]) -> dict[str, Any]:
        document = _req_str(args, "query", max_len=20000)
        if _is_subscription(document):
            raise _Fail(_INVALID_ARGUMENTS, "Subscriptions are not supported.")
        variables = _obj_arg(args, "variables", required=False) or None
        body: dict[str, Any] = {"query": document}
        if variables:
            body["variables"] = variables
        operation = _opt_str(args, "operation_name", max_len=100)
        if operation is not None:
            body["operationName"] = operation
        response = self._send(
            "POST",
            _graphql_url(self._region()),
            header_name="API-Key",
            json_body=body,
        )
        code = int(response.status_code)
        payload = _decode_payload(response)
        if not 200 <= code < 300:
            _raise_for_status(code, payload)
        if payload is None:
            raise _Fail(_UPSTREAM_UNAVAILABLE, "NerdGraph returned an invalid response.", True)
        data = payload.get("data")
        errors = payload.get("errors")
        if isinstance(errors, list) and errors and data is None:
            raise _graphql_error_failure(errors)
        result: dict[str, Any] = {"data": data}
        if isinstance(errors, list) and errors:
            result["errors"] = [
                {"message": _clip(str(item.get("message", "")))}
                for item in errors
                if isinstance(item, dict)
            ]
        return result

    def _tool_nerdgraph_query(self, args: dict[str, Any]) -> dict[str, Any]:
        if _is_mutation(_req_str(args, "query", max_len=20000)):
            raise _Fail(
                _INVALID_ARGUMENTS,
                "This looks like a mutation. Use nerdgraph_mutation for changes.",
            )
        return self._run_document(args)

    def _tool_nerdgraph_mutation(self, args: dict[str, Any]) -> dict[str, Any]:
        if not _is_mutation(_req_str(args, "query", max_len=20000)):
            raise _Fail(_INVALID_ARGUMENTS, "The document must contain a mutation.")
        return self._run_document(args)

    def _tool_nerdgraph_introspect_type(self, args: dict[str, Any]) -> dict[str, Any]:
        name = _token_arg(args, "type_name")
        data = self._gql(_Q_INTROSPECT, {"name": name})
        node = data.get("__type")
        if not isinstance(node, dict):
            raise _Fail(_NOT_FOUND, f"No NerdGraph type named '{name}'.")
        return {"type": node}

    # --- NRQL tools --------------------------------------------------

    def _tool_run_nrql(self, args: dict[str, Any]) -> dict[str, Any]:
        nrql = _req_str(args, "nrql", max_len=4000)
        return self._nrql_tool(args, nrql)

    def _tool_run_nrql_batch(self, args: dict[str, Any]) -> dict[str, Any]:
        queries = args.get("queries")
        if (
            not isinstance(queries, list)
            or not 1 <= len(queries) <= 5
            or not all(isinstance(q, str) and q.strip() and len(q) <= 4000 for q in queries)
        ):
            raise _Fail(_INVALID_ARGUMENTS, "'queries' must hold 1-5 non-empty NRQL strings.")
        account = self._account_id(args)
        max_rows = _int_arg(args, "max_rows", DEFAULT_MAX_ROWS, lo=1, hi=MAX_ROWS_CAP)
        decls = ", ".join(f"$n{i}: Nrql!" for i in range(len(queries)))
        fields = " ".join(
            f"q{i}: nrql(query: $n{i}, timeout: $t) {{ results totalResult }}"
            for i in range(len(queries))
        )
        document = (
            f"query($id: Int!, {decls}, $t: Seconds) "
            f"{{ actor {{ account(id: $id) {{ {fields} }} }} }}"
        )
        variables: dict[str, Any] = {"id": account, "t": NRQL_TIMEOUT_SECONDS}
        for i, query in enumerate(queries):
            variables[f"n{i}"] = query
        data = self._gql(document, variables)
        node = _dig(data, "actor", "account")
        if not isinstance(node, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "NerdGraph returned an unexpected shape.", True)
        results = []
        for i, query in enumerate(queries):
            part = node.get(f"q{i}")
            results.append(
                _nrql_payload(part, query, max_rows)
                if isinstance(part, dict)
                else {"nrql": query, "error": "no result"}
            )
        return {"results": results}

    def _tool_list_event_types(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._nrql_tool(args, "SHOW EVENT TYPES" + _since_clause(args, "1 day ago"))

    def _tool_list_event_attributes(self, args: dict[str, Any]) -> dict[str, Any]:
        event = _token_arg(args, "event_type")
        return self._nrql_tool(
            args, f"SELECT keyset() FROM {event}" + _since_clause(args, "1 day ago")
        )

    def _tool_list_metric_names(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _int_arg(args, "limit", 200, lo=1, hi=1000)
        where = ""
        contains = _opt_str(args, "contains", max_len=200)
        if contains is not None:
            where = f" WHERE metricName LIKE {_nrql_quote('%' + contains + '%')}"
        nrql = f"SELECT uniques(metricName, {limit}) FROM Metric{where}" + _since_clause(
            args, "1 hour ago"
        )
        return self._nrql_tool(args, nrql)

    def _tool_query_logs(self, args: dict[str, Any]) -> dict[str, Any]:
        clauses: list[str] = []
        text = _opt_str(args, "message_contains", max_len=500)
        if text is not None:
            clauses.append(f"message LIKE {_nrql_quote('%' + text + '%')}")
        level = _opt_str(args, "level", max_len=40)
        if level is not None:
            clauses.append(f"level = {_nrql_quote(level.upper())}")
        service = _opt_str(args, "service_name", max_len=200)
        if service is not None:
            quoted = _nrql_quote(service)
            clauses.append(f"(`service.name` = {quoted} OR `entity.name` = {quoted})")
        extra = _opt_str(args, "where", max_len=1000)
        if extra is not None:
            clauses.append(f"({extra})")
        limit = _int_arg(args, "limit", 50, lo=1, hi=500)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        nrql = f"SELECT * FROM Log{where}{_since_clause(args)} LIMIT {limit}"
        return self._nrql_tool(args, nrql, default_rows=limit)

    def _tool_get_data_ingest(self, args: dict[str, Any]) -> dict[str, Any]:
        nrql = (
            "SELECT sum(GigabytesIngested) AS gigabytes FROM NrConsumption "
            "WHERE productLine = 'DataPlatform' FACET usageMetric"
            + _since_clause(args, "1 month ago")
        )
        return self._nrql_tool(args, nrql)

    # --- entity tools ------------------------------------------------

    def _entity_search(
        self, args: dict[str, Any], preset: list[str], *, include_tags: bool = False
    ) -> dict[str, Any]:
        clauses = list(preset)
        raw = _opt_str(args, "query", max_len=1000)
        if raw is not None:
            clauses.append(f"({raw})")
        name = _opt_str(args, "name", max_len=200)
        if name is not None:
            clauses.append(f"name LIKE {_nrql_quote(name)}")
        domain = _token_arg(args, "domain", required=False)
        if domain is not None:
            clauses.append(f"domain = {_nrql_quote(domain.upper())}")
        etype = _token_arg(args, "type", required=False)
        if etype is not None:
            clauses.append(f"type = {_nrql_quote(etype.upper())}")
        tag_key = _token_arg(args, "tag_key", required=False)
        tag_value = _opt_str(args, "tag_value", max_len=200)
        if (tag_key is None) != (tag_value is None):
            raise _Fail(_INVALID_ARGUMENTS, "'tag_key' and 'tag_value' must be used together.")
        if tag_key is not None and tag_value is not None:
            clauses.append(f"tags.{tag_key} = {_nrql_quote(tag_value)}")
        if args.get("alert_severity") is not None:
            severity = _enum_arg(args, "alert_severity", _SEVERITIES)
            clauses.append(f"alertSeverity = '{severity}'")
        if args.get("reporting") is not None:
            clauses.append(
                f"reporting = '{'true' if _bool_arg(args, 'reporting', True) else 'false'}'"
            )
        if args.get("account_id") is not None:
            clauses.append(f"accountId = {_int_arg(args, 'account_id', None, lo=1)}")
        if not clauses:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one search filter.")
        wants_tags = include_tags or _bool_arg(args, "include_tags", False)
        fields = _ENTITY_FIELDS + (" tags { key values }" if wants_tags else "")
        document = (
            "query($q: String!, $c: String) { actor { entitySearch(query: $q) { count "
            f"results(cursor: $c) {{ nextCursor entities {{ {fields} }} }} }} }} }}"
        )
        variables: dict[str, Any] = {"q": " AND ".join(clauses)}
        cursor = _opt_str(args, "cursor", max_len=500)
        if cursor is not None:
            variables["c"] = cursor
        node = _dig(self._gql(document, variables), "actor", "entitySearch")
        if not isinstance(node, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "NerdGraph returned an unexpected shape.", True)
        results = node.get("results") if isinstance(node.get("results"), dict) else {}
        return {
            "count": node.get("count"),
            "entities": results.get("entities", []),
            "next_cursor": results.get("nextCursor"),
            "query": variables["q"],
        }

    def _tool_search_entities(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._entity_search(args, [])

    def _tool_get_entity(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args)
        document = (
            "query($g: EntityGuid!) { actor { entity(guid: $g) { guid name type domain "
            "entityType accountId reporting permalink indexedAt tags { key values } "
            "... on AlertableEntity { alertSeverity } } } }"
        )
        entity = _dig(self._gql(document, {"g": guid}), "actor", "entity")
        if not isinstance(entity, dict):
            raise _Fail(_NOT_FOUND, "No entity with that GUID is visible to this key.")
        return {"entity": entity}

    def _tool_get_entity_golden_metrics(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args)
        document = (
            "query($g: EntityGuid!) { actor { entity(guid: $g) { guid name goldenMetrics "
            "{ metrics { name title unit query } } } } }"
        )
        entity = _dig(self._gql(document, {"g": guid}), "actor", "entity")
        if not isinstance(entity, dict):
            raise _Fail(_NOT_FOUND, "No entity with that GUID is visible to this key.")
        return {"entity": entity}

    def _tool_get_related_entities(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args)
        document = (
            "query($g: EntityGuid!) { actor { entity(guid: $g) { guid name relatedEntities "
            "{ results { type source { entity { guid name type } } "
            "target { entity { guid name type } } } } } } }"
        )
        entity = _dig(self._gql(document, {"g": guid}), "actor", "entity")
        if not isinstance(entity, dict):
            raise _Fail(_NOT_FOUND, "No entity with that GUID is visible to this key.")
        return {"entity": entity}

    def _tagging(
        self,
        mutation: str,
        var_decl: str,
        args: dict[str, Any],
        key: str,
        variables: dict[str, Any],
    ) -> dict[str, Any]:
        guid = _guid_arg(args)
        document = (
            f"mutation($g: EntityGuid!, {var_decl}) {{ {mutation}(guid: $g, {key}: ${key}) "
            "{ errors { message } } }"
            "}"
        )
        data = self._gql(document, {"g": guid, **variables})
        _check_mutation_errors(data.get(mutation))
        return {"guid": guid, "ok": True}

    @staticmethod
    def _tag_list(args: dict[str, Any]) -> list[dict[str, Any]]:
        tags = args.get("tags")
        if not isinstance(tags, list) or not tags:
            raise _Fail(_INVALID_ARGUMENTS, "'tags' must be a non-empty list.")
        out = []
        for tag in tags:
            if (
                not isinstance(tag, dict)
                or not isinstance(tag.get("key"), str)
                or not tag["key"]
                or not isinstance(tag.get("values"), list)
                or not tag["values"]
                or not all(isinstance(v, str) and v for v in tag["values"])
            ):
                raise _Fail(_INVALID_ARGUMENTS, "Each tag needs a 'key' and non-empty 'values'.")
            out.append({"key": tag["key"], "values": list(tag["values"])})
        return out

    def _tool_add_entity_tags(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._tagging(
            "taggingAddTagsToEntity",
            "$tags: [TaggingTagInput!]!",
            args,
            "tags",
            {"tags": self._tag_list(args)},
        )

    def _tool_replace_entity_tags(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._tagging(
            "taggingReplaceTagsOnEntity",
            "$tags: [TaggingTagInput!]!",
            args,
            "tags",
            {"tags": self._tag_list(args)},
        )

    def _tool_delete_entity_tag_keys(self, args: dict[str, Any]) -> dict[str, Any]:
        keys = args.get("tag_keys")
        if (
            not isinstance(keys, list)
            or not keys
            or not all(isinstance(k, str) and k for k in keys)
        ):
            raise _Fail(_INVALID_ARGUMENTS, "'tag_keys' must be a non-empty list of strings.")
        return self._tagging(
            "taggingDeleteTagFromEntity",
            "$tagKeys: [String!]!",
            args,
            "tagKeys",
            {"tagKeys": list(keys)},
        )

    def _tool_delete_entity_tag_values(self, args: dict[str, Any]) -> dict[str, Any]:
        values = args.get("tag_values")
        if (
            not isinstance(values, list)
            or not values
            or not all(
                isinstance(v, dict)
                and isinstance(v.get("key"), str)
                and v["key"]
                and isinstance(v.get("value"), str)
                and v["value"]
                for v in values
            )
        ):
            raise _Fail(_INVALID_ARGUMENTS, "'tag_values' must hold {key, value} pairs.")
        return self._tagging(
            "taggingDeleteTagValuesFromEntity",
            "$tagValues: [TaggingTagValueInput!]!",
            args,
            "tagValues",
            {"tagValues": [{"key": v["key"], "value": v["value"]} for v in values]},
        )

    def _tool_delete_entities(self, args: dict[str, Any]) -> dict[str, Any]:
        guids = args.get("guids")
        if not isinstance(guids, list) or not 1 <= len(guids) <= 25:
            raise _Fail(_INVALID_ARGUMENTS, "'guids' must hold 1-25 entity GUIDs.")
        for guid in guids:
            if not isinstance(guid, str) or _GUID_RE.fullmatch(guid) is None:
                raise _Fail(_INVALID_ARGUMENTS, "Every item of 'guids' must be an entity GUID.")
        document = (
            "mutation($g: [EntityGuid]!) { entityDelete(guids: $g) "
            "{ deletedEntities failures { guid message } } }"
        )
        result = self._gql(document, {"g": list(guids)}).get("entityDelete")
        failures = result.get("failures") if isinstance(result, dict) else None
        return {
            "deleted": result.get("deletedEntities") if isinstance(result, dict) else None,
            "failures": failures or [],
        }

    def _tool_delete_agent_application(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args)
        document = "mutation($g: EntityGuid!) { agentApplicationDelete(guid: $g) { success } }"
        result = self._gql(document, {"g": guid}).get("agentApplicationDelete")
        return {"guid": guid, "success": _dig(result, "success")}

    # --- APM / browser / infra / synthetics via NRQL -----------------

    @staticmethod
    def _app_where(args: dict[str, Any], field_name: str = "appName") -> str:
        return f"{field_name} = {_nrql_quote(_req_str(args, 'app_name', max_len=300))}"

    def _tool_apm_app_summary(self, args: dict[str, Any]) -> dict[str, Any]:
        where = self._app_where(args)
        ttype = _enum_arg(args, "transaction_type", ("Web", "Other", "any"), "Web")
        if ttype != "any":
            where += f" AND transactionType = '{ttype}'"
        nrql = (
            "SELECT count(*) AS requests, rate(count(*), 1 minute) AS throughput_per_min, "
            "average(duration) * 1000 AS avg_response_ms, "
            "percentile(duration, 95) * 1000 AS p95_response_ms, "
            "percentage(count(*), WHERE error IS true) AS error_rate_pct "
            f"FROM Transaction WHERE {where}" + _since_clause(args)
        )
        return self._nrql_tool(args, nrql)

    def _tool_apm_timeseries(self, args: dict[str, Any]) -> dict[str, Any]:
        where = self._app_where(args)
        metric = _enum_arg(
            args,
            "metric",
            ("throughput", "response_time", "p95_response_time", "error_rate"),
        )
        select = {
            "throughput": "rate(count(*), 1 minute) AS throughput_per_min",
            "response_time": "average(duration) * 1000 AS avg_response_ms",
            "p95_response_time": "percentile(duration, 95) * 1000 AS p95_response_ms",
            "error_rate": "percentage(count(*), WHERE error IS true) AS error_rate_pct",
        }[metric]
        bucket = _opt_str(args, "bucket", max_len=40) or "AUTO"
        if bucket != "AUTO" and _SINCE_RE.fullmatch(bucket) is None:
            raise _Fail(_INVALID_ARGUMENTS, "'bucket' must look like '5 minutes' or AUTO.")
        nrql = (
            f"SELECT {select} FROM Transaction WHERE {where} AND transactionType = 'Web'"
            + _since_clause(args)
            + f" TIMESERIES {bucket}"
        )
        return self._nrql_tool(args, nrql)

    def _tool_apm_top_transactions(self, args: dict[str, Any]) -> dict[str, Any]:
        where = self._app_where(args)
        order = _enum_arg(
            args, "order_by", ("slowest", "most_time", "most_requests", "most_errors"), "most_time"
        )
        limit = _int_arg(args, "limit", 10, lo=1, hi=100)
        select = {
            "slowest": "average(duration) AS avg_duration_s, count(*) AS calls",
            "most_time": "sum(duration) AS total_time_s, average(duration) AS avg_duration_s, "
            "count(*) AS calls",
            "most_requests": "count(*) AS calls, average(duration) AS avg_duration_s",
            "most_errors": "filter(count(*), WHERE error IS true) AS errors, count(*) AS calls",
        }[order]
        nrql = (
            f"SELECT {select} FROM Transaction WHERE {where} FACET name"
            + _since_clause(args)
            + f" LIMIT {limit}"
        )
        return self._nrql_tool(args, nrql, default_rows=limit)

    def _tool_apm_recent_errors(self, args: dict[str, Any]) -> dict[str, Any]:
        where = self._app_where(args)
        limit = _int_arg(args, "limit", 25, lo=1, hi=200)
        nrql = (
            "SELECT timestamp, `error.class`, `error.message`, transactionName, traceId "
            f"FROM TransactionError WHERE {where}" + _since_clause(args) + f" LIMIT {limit}"
        )
        return self._nrql_tool(args, nrql, default_rows=limit)

    def _tool_apm_error_summary(self, args: dict[str, Any]) -> dict[str, Any]:
        where = self._app_where(args)
        limit = _int_arg(args, "limit", 20, lo=1, hi=100)
        nrql = (
            "SELECT count(*) AS errors FROM TransactionError "
            f"WHERE {where} FACET `error.class`, `error.message`"
            + _since_clause(args)
            + f" LIMIT {limit}"
        )
        return self._nrql_tool(args, nrql, default_rows=limit)

    def _tool_get_trace_spans(self, args: dict[str, Any]) -> dict[str, Any]:
        trace_id = _req_str(args, "trace_id", max_len=128)
        limit = _int_arg(args, "limit", 200, lo=1, hi=2000)
        nrql = (
            "SELECT timestamp, id, `parent.id`, name, `entity.name`, `duration.ms`, "
            "`error.message`, `span.kind` FROM Span "
            f"WHERE `trace.id` = {_nrql_quote(trace_id)}"
            + _since_clause(args, "1 day ago")
            + f" LIMIT {limit}"
        )
        return self._nrql_tool(args, nrql, default_rows=limit)

    def _tool_browser_summary(self, args: dict[str, Any]) -> dict[str, Any]:
        where = self._app_where(args)
        facet = _enum_arg(
            args, "facet", ("none", "pageUrl", "browserFamily", "countryCode", "deviceType"), "none"
        )
        limit = _int_arg(args, "limit", 20, lo=1, hi=200)
        nrql = (
            "SELECT count(*) AS page_views, average(duration) AS avg_load_s, "
            "percentile(duration, 75, 95) AS load_percentiles_s "
            f"FROM PageView WHERE {where}"
        )
        if facet != "none":
            nrql += f" FACET {facet}"
        nrql += _since_clause(args) + f" LIMIT {limit}"
        return self._nrql_tool(args, nrql, default_rows=limit)

    def _tool_infra_host_summary(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = _int_arg(args, "limit", 25, lo=1, hi=200)
        where = ""
        text = _opt_str(args, "hostname_contains", max_len=200)
        if text is not None:
            where = f" WHERE hostname LIKE {_nrql_quote('%' + text + '%')}"
        nrql = (
            "SELECT latest(cpuPercent) AS cpu_pct, latest(memoryUsedPercent) AS mem_pct, "
            "latest(diskUsedPercent) AS disk_pct, latest(loadAverageOneMinute) AS load_1m "
            f"FROM SystemSample{where} FACET hostname"
            + _since_clause(args, "30 minutes ago")
            + f" LIMIT {limit}"
        )
        return self._nrql_tool(args, nrql, default_rows=limit)

    def _tool_k8s_pod_status(self, args: dict[str, Any]) -> dict[str, Any]:
        cluster = _req_str(args, "cluster_name", max_len=300)
        limit = _int_arg(args, "limit", 50, lo=1, hi=500)
        where = f"clusterName = {_nrql_quote(cluster)}"
        namespace = _opt_str(args, "namespace", max_len=300)
        if namespace is not None:
            where += f" AND namespaceName = {_nrql_quote(namespace)}"
        nrql = (
            "SELECT latest(status) AS status, latest(isReady) AS ready, "
            "latest(deploymentName) AS deployment "
            f"FROM K8sPodSample WHERE {where} FACET podName"
            + _since_clause(args, "30 minutes ago")
            + f" LIMIT {limit}"
        )
        return self._nrql_tool(args, nrql, default_rows=limit)

    def _tool_synthetics_results(self, args: dict[str, Any]) -> dict[str, Any]:
        where = f"monitorName = {_nrql_quote(_req_str(args, 'monitor_name', max_len=300))}"
        limit = _int_arg(args, "limit", 25, lo=1, hi=500)
        if _bool_arg(args, "summarize", False):
            nrql = (
                "SELECT percentage(count(*), WHERE result = 'SUCCESS') AS success_pct, "
                "average(duration) AS avg_duration_ms, count(*) AS checks "
                f"FROM SyntheticCheck WHERE {where} FACET location"
                + _since_clause(args, "1 day ago")
                + f" LIMIT {limit}"
            )
        else:
            nrql = (
                "SELECT timestamp, monitorName, location, result, duration, error "
                f"FROM SyntheticCheck WHERE {where}"
                + _since_clause(args, "1 day ago")
                + f" LIMIT {limit}"
            )
        return self._nrql_tool(args, nrql, default_rows=limit)

    # --- REST v2 tools -----------------------------------------------

    def _rest_read(self, spec: _RestRead, args: dict[str, Any]) -> dict[str, Any]:
        path_values = {arg: _int_arg(args, arg, None, lo=1) for arg in spec.path_args}
        params: dict[str, Any] = {}
        for arg, param, kind, _desc in spec.query:
            if args.get(arg) is None:
                continue
            if kind == "bool":
                params[param] = "true" if _bool_arg(args, arg, False) else "false"
            elif kind == "date":
                value = _req_str(args, arg, max_len=60)
                if _ISO_RE.fullmatch(value) is None:
                    raise _Fail(_INVALID_ARGUMENTS, f"'{arg}' must be an ISO 8601 timestamp.")
                params[param] = value
            else:
                params[param] = _req_str(args, arg, max_len=300)
        if spec.paged and args.get("page") is not None:
            params["page"] = _int_arg(args, "page", None, lo=1, hi=10000)
        return self._rest("GET", spec.path.format(**path_values), params=params or None)

    def _tool_get_apm_metric_data(self, args: dict[str, Any]) -> dict[str, Any]:
        app_id = _int_arg(args, "app_id", None, lo=1)
        names = args.get("names")
        if (
            not isinstance(names, list)
            or not 1 <= len(names) <= 20
            or not all(isinstance(n, str) and n for n in names)
        ):
            raise _Fail(_INVALID_ARGUMENTS, "'names' must hold 1-20 metric names.")
        params: dict[str, Any] = {"names[]": list(names)}
        values = args.get("values")
        if values is not None:
            if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
                raise _Fail(_INVALID_ARGUMENTS, "'values' must be a list of strings.")
            if values:
                params["values[]"] = list(values)
        for key in ("from", "to"):
            value = _opt_str(args, key, max_len=60)
            if value is not None:
                if _ISO_RE.fullmatch(value) is None:
                    raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be an ISO 8601 timestamp.")
                params[key] = value
        period = _opt_int(args, "period", lo=60)
        if period is not None:
            params["period"] = period
        if args.get("summarize") is not None:
            params["summarize"] = "true" if _bool_arg(args, "summarize", False) else "false"
        return self._rest("GET", f"/applications/{app_id}/metrics/data.json", params=params)

    def _tool_update_apm_application(self, args: dict[str, Any]) -> dict[str, Any]:
        app_id = _int_arg(args, "app_id", None, lo=1)
        application: dict[str, Any] = {}
        name = _opt_str(args, "name", max_len=300)
        if name is not None:
            application["name"] = name
        settings: dict[str, Any] = {}
        for key in ("app_apdex_threshold", "end_user_apdex_threshold"):
            if args.get(key) is not None:
                value = _num_arg(args, key)
                if value <= 0:
                    raise _Fail(_INVALID_ARGUMENTS, f"'{key}' must be positive.")
                settings[key] = value
        if args.get("enable_real_user_monitoring") is not None:
            settings["enable_real_user_monitoring"] = _bool_arg(
                args, "enable_real_user_monitoring", False
            )
        if settings:
            application["settings"] = settings
        if not application:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one field to update.")
        return self._rest(
            "PUT", f"/applications/{app_id}.json", json_body={"application": application}
        )

    def _tool_create_apm_deployment(self, args: dict[str, Any]) -> dict[str, Any]:
        app_id = _int_arg(args, "app_id", None, lo=1)
        deployment: dict[str, Any] = {"revision": _req_str(args, "revision", max_len=200)}
        for key in ("changelog", "description", "user"):
            value = _opt_str(args, key, max_len=2000)
            if value is not None:
                deployment[key] = value
        stamp = _opt_str(args, "timestamp", max_len=60)
        if stamp is not None:
            if _ISO_RE.fullmatch(stamp) is None:
                raise _Fail(_INVALID_ARGUMENTS, "'timestamp' must be an ISO 8601 timestamp.")
            deployment["timestamp"] = stamp
        return self._rest(
            "POST",
            f"/applications/{app_id}/deployments.json",
            json_body={"deployment": deployment},
        )

    def _tool_delete_apm_deployment(self, args: dict[str, Any]) -> dict[str, Any]:
        app_id = _int_arg(args, "app_id", None, lo=1)
        dep_id = _int_arg(args, "deployment_id", None, lo=1)
        result = self._rest(
            "DELETE", f"/applications/{app_id}/deployments/{dep_id}.json", allow_empty=True
        )
        return {"deleted": True, "response": result}

    def _tool_create_change_tracking_deployment(self, args: dict[str, Any]) -> dict[str, Any]:
        deployment: dict[str, Any] = {
            "entityGuid": _guid_arg(args, "entity_guid"),
            "version": _req_str(args, "version", max_len=200),
        }
        mapping = {
            "description": "description",
            "user": "user",
            "commit": "commit",
            "changelog": "changelog",
            "deep_link": "deepLink",
            "group_id": "groupId",
        }
        for arg, field_name in mapping.items():
            value = _opt_str(args, arg, max_len=2000)
            if value is not None:
                deployment[field_name] = value
        if args.get("deployment_type") is not None:
            deployment["deploymentType"] = _enum_arg(
                args,
                "deployment_type",
                ("BASIC", "BLUE_GREEN", "CANARY", "OTHER", "ROLLING", "SHADOW"),
            )
        document = (
            "mutation($d: ChangeTrackingDeploymentInput!) { "
            "changeTrackingCreateDeployment(deployment: $d) "
            "{ deploymentId entityGuid timestamp } }"
        )
        result = self._gql(document, {"d": deployment}).get("changeTrackingCreateDeployment")
        return {"deployment": result}

    # --- alert policy tools ------------------------------------------

    def _alerts_query(
        self,
        account: int,
        fields: str,
        extra_decl: str = "",
        variables: dict[str, Any] | None = None,
    ) -> Any:
        document = (
            f"query($id: Int!{extra_decl}) {{ actor {{ account(id: $id) "
            f"{{ alerts {{ {fields} }} }} }} }}"
        )
        data = self._gql(document, {"id": account, **(variables or {})})
        node = _dig(data, "actor", "account", "alerts")
        if not isinstance(node, dict):
            raise _Fail(_UPSTREAM_UNAVAILABLE, "NerdGraph returned an unexpected shape.", True)
        return node

    def _tool_list_alert_policies(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        decl = ", $c: String"
        variables: dict[str, Any] = {}
        criteria = ""
        name = _opt_str(args, "name", max_len=300)
        if name is not None:
            decl += ", $n: String"
            criteria = ", searchCriteria: { name: $n }"
            variables["n"] = name
        cursor = _opt_str(args, "cursor", max_len=500)
        if cursor is not None:
            variables["c"] = cursor
        fields = (
            f"policiesSearch(cursor: $c{criteria}) {{ policies {{ id name incidentPreference "
            "accountId }} nextCursor totalCount }}"
        )
        node = self._alerts_query(account, fields, decl, variables)
        return {"policies_search": node.get("policiesSearch")}

    def _tool_get_alert_policy(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        policy_id = _id_arg(args, "policy_id")
        node = self._alerts_query(
            account,
            "policy(id: $pid) { id name incidentPreference accountId }",
            ", $pid: ID!",
            {"pid": policy_id},
        )
        return {"policy": node.get("policy")}

    def _tool_create_alert_policy(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        pref = _enum_arg(args, "incident_preference", _INCIDENT_PREFS, "PER_POLICY")
        document = (
            "mutation($id: Int!, $name: String!) { alertsPolicyCreate(accountId: $id, "
            f"policy: {{ name: $name, incidentPreference: {pref} }}) "
            "{ id name incidentPreference accountId } }"
        )
        data = self._gql(document, {"id": account, "name": _req_str(args, "name", max_len=300)})
        return {"policy": data.get("alertsPolicyCreate")}

    def _tool_update_alert_policy(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        policy_id = _id_arg(args, "policy_id")
        parts: list[str] = []
        variables: dict[str, Any] = {"id": account, "pid": policy_id}
        decl = "$id: Int!, $pid: ID!"
        name = _opt_str(args, "name", max_len=300)
        if name is not None:
            parts.append("name: $name")
            decl += ", $name: String"
            variables["name"] = name
        if args.get("incident_preference") is not None:
            parts.append(
                f"incidentPreference: {_enum_arg(args, 'incident_preference', _INCIDENT_PREFS)}"
            )
        if not parts:
            raise _Fail(_INVALID_ARGUMENTS, "Provide 'name' and/or 'incident_preference'.")
        document = (
            f"mutation({decl}) {{ alertsPolicyUpdate(accountId: $id, id: $pid, "
            f"policy: {{ {', '.join(parts)} }}) {{ id name incidentPreference accountId }} }}"
        )
        return {"policy": self._gql(document, variables).get("alertsPolicyUpdate")}

    def _tool_delete_alert_policy(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        policy_id = _id_arg(args, "policy_id")
        document = (
            "mutation($id: Int!, $pid: ID!) { alertsPolicyDelete(accountId: $id, id: $pid) { id } }"
        )
        data = self._gql(document, {"id": account, "pid": policy_id})
        return {"deleted": True, "result": data.get("alertsPolicyDelete")}

    # --- alert condition tools ---------------------------------------

    _CONDITION_FIELDS = (
        "id name enabled policyId type description runbookUrl nrql { query } "
        "terms { operator priority threshold thresholdDuration thresholdOccurrences } "
        "signal { aggregationWindow aggregationMethod aggregationDelay aggregationTimer "
        "fillOption fillValue slideBy } violationTimeLimitSeconds"
    )

    def _tool_list_nrql_conditions(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        decl = ", $c: String"
        variables: dict[str, Any] = {}
        criteria: list[str] = []
        if args.get("policy_id") is not None:
            decl += ", $pid: ID"
            criteria.append("policyId: $pid")
            variables["pid"] = _id_arg(args, "policy_id")
        name = _opt_str(args, "name_contains", max_len=300)
        if name is not None:
            decl += ", $nl: String"
            criteria.append("nameLike: $nl")
            variables["nl"] = name
        cursor = _opt_str(args, "cursor", max_len=500)
        if cursor is not None:
            variables["c"] = cursor
        crit = f", searchCriteria: {{ {', '.join(criteria)} }}" if criteria else ""
        fields = (
            f"nrqlConditionsSearch(cursor: $c{crit}) {{ nrqlConditions {{ id name enabled "
            "policyId type description nrql { query } terms { operator priority threshold "
            "thresholdDuration thresholdOccurrences } } nextCursor totalCount }}"
        )
        node = self._alerts_query(account, fields, decl, variables)
        return {"conditions_search": node.get("nrqlConditionsSearch")}

    def _tool_get_nrql_condition(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        cid = _id_arg(args, "condition_id")
        node = self._alerts_query(
            account,
            f"nrqlCondition(id: $cid) {{ {self._CONDITION_FIELDS} }}",
            ", $cid: ID!",
            {"cid": cid},
        )
        return {"condition": node.get("nrqlCondition")}

    def _tool_create_nrql_condition(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        policy_id = _id_arg(args, "policy_id")
        ctype = _enum_arg(args, "condition_type", ("STATIC", "BASELINE"), "STATIC")
        operator = _enum_arg(args, "operator", _OPERATORS, "ABOVE")
        occurrences = _enum_arg(args, "threshold_occurrences", ("ALL", "AT_LEAST_ONCE"), "ALL")
        duration = _int_arg(args, "threshold_duration", 300, lo=60, hi=86400)

        def term(value: float | int, priority: str) -> dict[str, Any]:
            return {
                "threshold": value,
                "thresholdDuration": duration,
                "thresholdOccurrences": occurrences,
                "operator": operator,
                "priority": priority,
            }

        priority = _enum_arg(args, "priority", ("CRITICAL", "WARNING"), "CRITICAL")
        terms = [term(_num_arg(args, "threshold"), priority)]
        if args.get("warning_threshold") is not None:
            terms.append(term(_num_arg(args, "warning_threshold"), "WARNING"))
        condition: dict[str, Any] = {
            "name": _req_str(args, "name", max_len=300),
            "enabled": _bool_arg(args, "enabled", True),
            "nrql": {"query": _req_str(args, "nrql_query", max_len=4000)},
            "terms": terms,
        }
        for arg, field_name in (("description", "description"), ("runbook_url", "runbookUrl")):
            value = _opt_str(args, arg, max_len=2000)
            if value is not None:
                condition[field_name] = value
        if ctype == "STATIC":
            condition["valueFunction"] = _enum_arg(
                args, "value_function", ("SINGLE_VALUE", "SUM"), "SINGLE_VALUE"
            )
        elif args.get("baseline_direction") is not None:
            condition["baselineDirection"] = _enum_arg(
                args, "baseline_direction", ("LOWER_ONLY", "UPPER_AND_LOWER", "UPPER_ONLY")
            )
        else:
            raise _Fail(_INVALID_ARGUMENTS, "BASELINE conditions need 'baseline_direction'.")
        signal: dict[str, Any] = {}
        for arg, field_name in (
            ("aggregation_window", "aggregationWindow"),
            ("aggregation_delay", "aggregationDelay"),
            ("aggregation_timer", "aggregationTimer"),
        ):
            number = _opt_int(args, arg, lo=0)
            if number is not None:
                signal[field_name] = number
        if args.get("aggregation_method") is not None:
            signal["aggregationMethod"] = _enum_arg(
                args, "aggregation_method", ("EVENT_FLOW", "EVENT_TIMER", "CADENCE")
            )
        if signal:
            condition["signal"] = signal
        limit = _opt_int(args, "violation_time_limit_seconds", lo=1)
        if limit is not None:
            condition["violationTimeLimitSeconds"] = limit
        condition.update(_obj_arg(args, "extra", required=False))

        kind = "Static" if ctype == "STATIC" else "Baseline"
        document = (
            f"mutation($id: Int!, $pid: ID!, $c: AlertsNrqlCondition{kind}Input!) "
            f"{{ alertsNrqlCondition{kind}Create(accountId: $id, policyId: $pid, condition: $c) "
            "{ id name enabled policyId type } }"
        )
        data = self._gql(document, {"id": account, "pid": policy_id, "c": condition})
        return {"condition": data.get(f"alertsNrqlCondition{kind}Create")}

    def _tool_update_nrql_condition(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        cid = _id_arg(args, "condition_id")
        ctype = _enum_arg(args, "condition_type", ("STATIC", "BASELINE"), "STATIC")
        condition = dict(_obj_arg(args, "condition", required=False))
        name = _opt_str(args, "name", max_len=300)
        if name is not None:
            condition["name"] = name
        if args.get("enabled") is not None:
            condition["enabled"] = _bool_arg(args, "enabled", True)
        if not condition:
            raise _Fail(_INVALID_ARGUMENTS, "Provide 'condition', 'name' or 'enabled'.")
        kind = "Static" if ctype == "STATIC" else "Baseline"
        document = (
            f"mutation($id: Int!, $cid: ID!, $c: AlertsNrqlConditionUpdate{kind}Input!) "
            f"{{ alertsNrqlCondition{kind}Update(accountId: $id, id: $cid, condition: $c) "
            "{ id name enabled policyId type } }"
        )
        data = self._gql(document, {"id": account, "cid": cid, "c": condition})
        return {"condition": data.get(f"alertsNrqlCondition{kind}Update")}

    def _tool_delete_alert_condition(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        cid = _id_arg(args, "condition_id")
        document = (
            "mutation($id: Int!, $cid: ID!) { alertsConditionDelete(accountId: $id, id: $cid) "
            "{ id } }"
        )
        data = self._gql(document, {"id": account, "cid": cid})
        return {"deleted": True, "result": data.get("alertsConditionDelete")}

    # --- muting rule tools -------------------------------------------

    _MUTING_FIELDS = (
        "id name description enabled condition { operator conditions { attribute operator "
        "values } } schedule { startTime endTime timeZone repeat endRepeat weeklyRepeatDays }"
    )

    def _tool_list_muting_rules(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        node = self._alerts_query(account, f"mutingRules {{ {self._MUTING_FIELDS} }}")
        return {"muting_rules": node.get("mutingRules")}

    def _tool_get_muting_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        rid = _id_arg(args, "rule_id")
        node = self._alerts_query(
            account,
            f"mutingRule(id: $rid) {{ {self._MUTING_FIELDS} }}",
            ", $rid: ID!",
            {"rid": rid},
        )
        return {"muting_rule": node.get("mutingRule")}

    def _tool_create_muting_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        rule = _obj_arg(args, "rule")
        document = (
            "mutation($id: Int!, $r: AlertsMutingRuleInput!) "
            "{ alertsMutingRuleCreate(accountId: $id, rule: $r) "
            f"{{ {self._MUTING_FIELDS} }} }}"
        )
        data = self._gql(document, {"id": account, "r": rule})
        return {"muting_rule": data.get("alertsMutingRuleCreate")}

    def _tool_update_muting_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        rid = _id_arg(args, "rule_id")
        rule = _obj_arg(args, "rule")
        document = (
            "mutation($id: Int!, $rid: ID!, $r: AlertsMutingRuleUpdateInput!) "
            "{ alertsMutingRuleUpdate(accountId: $id, id: $rid, rule: $r) "
            f"{{ {self._MUTING_FIELDS} }} }}"
        )
        data = self._gql(document, {"id": account, "rid": rid, "r": rule})
        return {"muting_rule": data.get("alertsMutingRuleUpdate")}

    def _tool_delete_muting_rule(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        rid = _id_arg(args, "rule_id")
        document = (
            "mutation($id: Int!, $rid: ID!) { alertsMutingRuleDelete(accountId: $id, id: $rid) "
            "{ id } }"
        )
        data = self._gql(document, {"id": account, "rid": rid})
        return {"deleted": True, "result": data.get("alertsMutingRuleDelete")}

    # --- issues / notifications --------------------------------------

    def _alert_events_tool(
        self, args: dict[str, Any], table: str, id_field: str, extra_select: str
    ) -> dict[str, Any]:
        limit = _int_arg(args, "limit", 25, lo=1, hi=500)
        where = ""
        if args.get("priority") is not None:
            priority = _enum_arg(args, "priority", ("CRITICAL", "HIGH", "MEDIUM", "LOW"))
            where = f" WHERE priority = '{priority}'"
        nrql = (
            "SELECT latest(title) AS title, latest(priority) AS priority, "
            f"{extra_select}, earliest(timestamp) AS first_seen, latest(timestamp) AS last_seen "
            f"FROM {table}{where} FACET {id_field}"
            + _since_clause(args, "1 day ago")
            + f" LIMIT {limit}"
        )
        return self._nrql_tool(args, nrql, default_rows=limit)

    def _tool_list_alert_issues(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._alert_events_tool(
            args,
            "NrAiIssue",
            "issueId",
            "latest(state) AS state, latest(policyName) AS policy, "
            "latest(conditionName) AS condition",
        )

    def _tool_list_alert_incidents(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._alert_events_tool(
            args,
            "NrAiIncident",
            "incidentId",
            "latest(event) AS event, latest(policyName) AS policy, "
            "latest(conditionName) AS condition",
        )

    def _notifications(
        self, args: dict[str, Any], body: str, path: tuple[str, ...], key: str
    ) -> dict[str, Any]:
        account = self._account_id(args)
        variables: dict[str, Any] = {"id": account}
        cursor = _opt_str(args, "cursor", max_len=500)
        if cursor is not None:
            variables["c"] = cursor
        document = f"query($id: Int!, $c: String) {{ actor {{ account(id: $id) {{ {body} }} }} }}"
        node = _dig(self._gql(document, variables), "actor", "account", *path)
        return {key: node}

    def _tool_list_notification_destinations(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._notifications(
            args,
            "aiNotifications { destinations(cursor: $c) { entities { id name type status "
            "active } nextCursor totalCount } }",
            ("aiNotifications", "destinations"),
            "destinations",
        )

    def _tool_list_notification_channels(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._notifications(
            args,
            "aiNotifications { channels(cursor: $c) { entities { id name type product status "
            "active destinationId } nextCursor totalCount } }",
            ("aiNotifications", "channels"),
            "channels",
        )

    def _tool_list_workflows(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._notifications(
            args,
            "aiWorkflows { workflows(cursor: $c) { entities { id name enabled lastRun "
            "mutingRulesHandling destinationConfigurations { channelId name type } } "
            "nextCursor totalCount } }",
            ("aiWorkflows", "workflows"),
            "workflows",
        )

    # --- dashboards --------------------------------------------------

    def _tool_list_dashboards(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._entity_search(args, ["type = 'DASHBOARD'"])

    def _tool_get_dashboard(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args)
        document = (
            "query($g: EntityGuid!) { actor { entity(guid: $g) { guid name accountId permalink "
            "... on DashboardEntity { description permissions createdAt updatedAt "
            "pages { guid name description widgets { id title layout { column row width "
            "height } visualization { id } rawConfiguration } } } } } }"
        )
        entity = _dig(self._gql(document, {"g": guid}), "actor", "entity")
        if not isinstance(entity, dict):
            raise _Fail(_NOT_FOUND, "No dashboard with that GUID is visible to this key.")
        return {"dashboard": entity}

    @staticmethod
    def _nrql_widgets(widgets: Any, account: int, *, start_index: int = 0) -> list[dict[str, Any]]:
        if not isinstance(widgets, list) or not widgets:
            raise _Fail(_INVALID_ARGUMENTS, "'widgets' must be a non-empty list.")
        out: list[dict[str, Any]] = []
        for offset, widget in enumerate(widgets):
            if not isinstance(widget, dict):
                raise _Fail(_INVALID_ARGUMENTS, "Each widget must be an object.")
            title = _req_str(widget, "title", max_len=200)
            nrql = _req_str(widget, "nrql", max_len=4000)
            viz = _enum_arg(widget, "visualization", _VIZ, "viz.line")
            width = _int_arg(widget, "width", 4, lo=1, hi=12)
            height = _int_arg(widget, "height", 3, lo=1, hi=12)
            index = start_index + offset
            out.append(
                {
                    "title": title,
                    "layout": {
                        "column": (index % 3) * 4 + 1,
                        "row": (index // 3) * 3 + 1,
                        "width": width,
                        "height": height,
                    },
                    "visualization": {"id": viz},
                    "rawConfiguration": {"nrqlQueries": [{"accountIds": [account], "query": nrql}]},
                }
            )
        return out

    def _tool_create_dashboard(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        dashboard = _obj_arg(args, "dashboard")
        document = (
            "mutation($id: Int!, $d: DashboardInput!) { dashboardCreate(accountId: $id, "
            "dashboard: $d) { entityResult { guid name } errors { description type } } }"
        )
        result = self._gql(document, {"id": account, "d": dashboard}).get("dashboardCreate")
        _check_mutation_errors(result)
        return {"dashboard": _dig(result, "entityResult")}

    def _tool_create_dashboard_from_nrql(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        name = _req_str(args, "name", max_len=200)
        page: dict[str, Any] = {
            "name": _opt_str(args, "page_name", max_len=200) or name,
            "widgets": self._nrql_widgets(args.get("widgets"), account),
        }
        dashboard: dict[str, Any] = {
            "name": name,
            "permissions": _enum_arg(args, "permissions", _PERMISSIONS, "PUBLIC_READ_WRITE"),
            "pages": [page],
        }
        description = _opt_str(args, "description", max_len=1000)
        if description is not None:
            dashboard["description"] = description
        document = (
            "mutation($id: Int!, $d: DashboardInput!) { dashboardCreate(accountId: $id, "
            "dashboard: $d) { entityResult { guid name permalink } errors { description type } } }"
        )
        result = self._gql(document, {"id": account, "d": dashboard}).get("dashboardCreate")
        _check_mutation_errors(result)
        return {"dashboard": _dig(result, "entityResult")}

    def _tool_update_dashboard(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args)
        dashboard = _obj_arg(args, "dashboard")
        document = (
            "mutation($g: EntityGuid!, $d: DashboardUpdateInput!) { dashboardUpdate(guid: $g, "
            "dashboard: $d) { entityResult { guid name } errors { description type } } }"
        )
        result = self._gql(document, {"g": guid, "d": dashboard}).get("dashboardUpdate")
        _check_mutation_errors(result)
        return {"dashboard": _dig(result, "entityResult")}

    def _tool_add_dashboard_widgets(self, args: dict[str, Any]) -> dict[str, Any]:
        dash_guid = _guid_arg(args, "dashboard_guid")
        account = self._account_id(args)
        query = (
            "query($g: EntityGuid!) { actor { entity(guid: $g) { ... on DashboardEntity { "
            "pages { guid name description widgets { id title layout { column row width height } "
            "visualization { id } rawConfiguration linkedEntities { guid } } } } } } }"
        )
        entity = _dig(self._gql(query, {"g": dash_guid}), "actor", "entity")
        pages = entity.get("pages") if isinstance(entity, dict) else None
        if not isinstance(pages, list) or not pages:
            raise _Fail(_NOT_FOUND, "Dashboard (or its pages) not found.")
        wanted = _opt_str(args, "page_guid", max_len=256)
        page = (
            next((p for p in pages if isinstance(p, dict) and p.get("guid") == wanted), None)
            if wanted
            else pages[0]
        )
        if not isinstance(page, dict):
            raise _Fail(_NOT_FOUND, "That page GUID is not part of the dashboard.")
        existing: list[dict[str, Any]] = []
        for widget in page.get("widgets") or []:
            if not isinstance(widget, dict):
                continue
            kept: dict[str, Any] = {
                "id": widget.get("id"),
                "title": widget.get("title"),
                "layout": widget.get("layout"),
                "visualization": widget.get("visualization"),
                "rawConfiguration": widget.get("rawConfiguration"),
            }
            linked = [
                e.get("guid") for e in widget.get("linkedEntities") or [] if isinstance(e, dict)
            ]
            if linked:
                kept["linkedEntityGuids"] = linked
            existing.append(kept)
        new_widgets = self._nrql_widgets(args.get("widgets"), account, start_index=len(existing))
        # Place new widgets below everything already on the page.
        bottom = max(
            (
                (w["layout"].get("row", 1) + w["layout"].get("height", 1))
                for w in existing
                if isinstance(w.get("layout"), dict)
            ),
            default=1,
        )
        for index, widget in enumerate(new_widgets):
            widget["layout"]["row"] = bottom + (index // 3) * 3
        update = {
            "name": page.get("name"),
            "description": page.get("description"),
            "widgets": existing + new_widgets,
        }
        document = (
            "mutation($g: EntityGuid!, $p: DashboardUpdatePageInput!) { dashboardUpdatePage("
            "guid: $g, page: $p) { entityResult { guid name } errors { description type } } }"
        )
        result = self._gql(document, {"g": page.get("guid"), "p": update}).get(
            "dashboardUpdatePage"
        )
        _check_mutation_errors(result)
        return {"page": _dig(result, "entityResult"), "widgets_added": len(new_widgets)}

    def _tool_delete_dashboard(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args)
        document = (
            "mutation($g: EntityGuid!) { dashboardDelete(guid: $g) "
            "{ status errors { description type } } }"
        )
        result = self._gql(document, {"g": guid}).get("dashboardDelete")
        _check_mutation_errors(result)
        return {"status": _dig(result, "status")}

    def _tool_create_dashboard_snapshot_url(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args, "page_guid")
        document = "mutation($g: EntityGuid!) { dashboardCreateSnapshotUrl(guid: $g) }"
        url = self._gql(document, {"g": guid}).get("dashboardCreateSnapshotUrl")
        return {"url": url}

    # --- synthetics / workloads --------------------------------------

    def _tool_list_synthetic_monitors(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._entity_search(args, ["domain = 'SYNTH'", "type = 'MONITOR'"])

    def _tool_list_workloads(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._entity_search(args, ["type = 'WORKLOAD'"])

    def _monitor_literal(
        self, args: dict[str, Any], *, create: bool
    ) -> tuple[str, str, dict[str, Any]]:
        """Return ``(declarations, object literal, variables)`` for a ping monitor."""
        decls: list[str] = []
        fields: list[str] = []
        variables: dict[str, Any] = {}

        def put(var: str, gql_type: str, field_name: str, value: Any) -> None:
            decls.append(f"${var}: {gql_type}")
            fields.append(f"{field_name}: ${var}")
            variables[var] = value

        name = _opt_str(args, "name", max_len=300)
        uri = _opt_str(args, "uri", max_len=2000)
        if create and (name is None or uri is None):
            raise _Fail(_INVALID_ARGUMENTS, "'name' and 'uri' are required.")
        if name is not None:
            put("name", "String!", "name", name)
        if uri is not None:
            put("uri", "String!", "uri", uri)
        if args.get("period") is not None or create:
            fields.append(f"period: {_enum_arg(args, 'period', _PERIODS)}")
        status = (
            _enum_arg(
                args,
                "status",
                ("ENABLED", "DISABLED"),
                "ENABLED" if create else None,
            )
            if (create or args.get("status") is not None)
            else None
        )
        if status is not None:
            fields.append(f"status: {status}")
        locations = args.get("locations")
        if create or locations is not None:
            if (
                not isinstance(locations, list)
                or not locations
                or not all(isinstance(x, str) and _TOKEN_RE.fullmatch(x) for x in locations)
            ):
                raise _Fail(_INVALID_ARGUMENTS, "'locations' must list public location ids.")
            decls.append("$loc: [String!]!")
            fields.append("locations: { public: $loc }")
            variables["loc"] = list(locations)
        if args.get("apdex_target") is not None:
            put("apdex", "Float", "apdexTarget", float(_num_arg(args, "apdex_target")))
        advanced: list[str] = []
        text = _opt_str(args, "validation_string", max_len=500)
        if text is not None:
            decls.append("$rvt: String")
            advanced.append("responseValidationText: $rvt")
            variables["rvt"] = text
        for arg, var, field_name in (
            ("verify_ssl", "tls", "useTlsValidation"),
            ("bypass_head_request", "bhr", "shouldBypassHeadRequest"),
            ("redirect_is_failure", "rif", "redirectIsFailure"),
        ):
            if args.get(arg) is not None:
                decls.append(f"${var}: Boolean")
                advanced.append(f"{field_name}: ${var}")
                variables[var] = _bool_arg(args, arg, False)
        if advanced:
            fields.append(f"advancedOptions: {{ {', '.join(advanced)} }}")
        return ", ".join(decls), ", ".join(fields), variables

    def _tool_create_synthetic_ping_monitor(self, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account_id(args)
        decls, literal, variables = self._monitor_literal(args, create=True)
        document = (
            f"mutation($id: Int!, {decls}) {{ syntheticsCreateSimpleMonitor(accountId: $id, "
            f"monitor: {{ {literal} }}) {{ monitor {{ guid name status }} "
            "errors { description type } } }"
            "}"
        )
        result = self._gql(document, {"id": account, **variables}).get(
            "syntheticsCreateSimpleMonitor"
        )
        _check_mutation_errors(result)
        return {"monitor": _dig(result, "monitor")}

    def _tool_update_synthetic_ping_monitor(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args)
        decls, literal, variables = self._monitor_literal(args, create=False)
        if not literal:
            raise _Fail(_INVALID_ARGUMENTS, "Provide at least one field to update.")
        document = (
            f"mutation($g: EntityGuid!{', ' + decls if decls else ''}) "
            f"{{ syntheticsUpdateSimpleMonitor(guid: $g, monitor: {{ {literal} }}) "
            "{ monitor { guid name status } errors { description type } } }"
        )
        result = self._gql(document, {"g": guid, **variables}).get("syntheticsUpdateSimpleMonitor")
        _check_mutation_errors(result)
        return {"monitor": _dig(result, "monitor")}

    def _tool_delete_synthetic_monitor(self, args: dict[str, Any]) -> dict[str, Any]:
        guid = _guid_arg(args)
        document = "mutation($g: EntityGuid!) { syntheticsDeleteMonitor(guid: $g) { deletedGuid } }"
        result = self._gql(document, {"g": guid}).get("syntheticsDeleteMonitor")
        return {"deleted_guid": _dig(result, "deletedGuid")}


def _nrql_payload(node: dict[str, Any], nrql: str, max_rows: int) -> dict[str, Any]:
    rows = node.get("results")
    rows = rows if isinstance(rows, list) else []
    truncated = len(rows) > max_rows
    payload: dict[str, Any] = {
        "nrql": nrql,
        "row_count": len(rows),
        "truncated": truncated,
        "results": rows[:max_rows],
    }
    metadata = node.get("metadata")
    if isinstance(metadata, dict):
        payload["metadata"] = metadata
    total = node.get("totalResult")
    if total is not None:
        payload["total_result"] = total
    return payload
