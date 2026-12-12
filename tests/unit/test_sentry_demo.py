"""Unit tests for the ``sentry`` connector plugin.

The example module is imported directly from ``plugin_examples/sentry`` and
driven with an in-memory storage/secret context. Every HTTP call is served by a
monkeypatched ``_request`` helper, so nothing touches the network.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import requests
from jsonschema import Draft202012Validator

from mcp_plugin_sdk import AuthMode, PluginContext, Status

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "sentry"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_SENTRY_BASE_URL"
API_BASE = "https://sentry.test/api/0"
TOKEN = "sntrys_test_1234567890abcdef"

EVENT_ID = "a" * 32


class MemoryStorage:
    """Minimal in-memory implementation of the SDK ``Storage`` protocol."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.ttls: dict[str, int | None] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.values[key] = value
        self.ttls[key] = ttl

    def delete(self, key: str) -> bool:
        self.ttls.pop(key, None)
        if key in self.values:
            del self.values[key]
            return True
        return False

    def list_keys(self, prefix: str = "") -> list[str]:
        return sorted(key for key in self.values if key.startswith(prefix))


class FakeResponse:
    """A stand-in for ``requests.Response`` used by the HTTP helper."""

    def __init__(
        self,
        status_code: int,
        payload: Any = None,
        *,
        json_raises: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_raises = json_raises
        self.headers = headers or {}

    def json(self) -> Any:
        if self._json_raises:
            raise ValueError("no json body")
        return self._payload


class RecordingRequest:
    """A monkeypatched ``_request`` that records every call."""

    def __init__(
        self, response: FakeResponse | None = None, exc: BaseException | None = None
    ) -> None:
        self.response = response
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
    ) -> FakeResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": params,
                "json": json,
                "headers": headers,
                "timeout": timeout,
            }
        )
        if self.exc is not None:
            raise self.exc
        assert self.response is not None
        return self.response


@pytest.fixture(scope="module")
def example() -> Any:
    """Import the example plugin module directly from its source file."""
    spec = importlib.util.spec_from_file_location("sentry_plugin_under_test", PLUGIN_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BASE_URL_ENV, API_BASE)


def _make_plugin(
    module: Any, *, key: str | None = TOKEN
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if key is not None:
        secrets.set("core.api_key", key)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="sentry",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/sentry/oauth/callback",
    )
    return module.SentryPlugin(ctx), storage, secrets, logs


def _install(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    *,
    response: FakeResponse | None = None,
    exc: BaseException | None = None,
) -> RecordingRequest:
    http = RecordingRequest(response, exc)
    monkeypatch.setattr(module, "_request", http)
    return http


def _link_header(cursor: str, *, results: bool = True) -> dict[str, str]:
    return {
        "Link": (
            f'<{API_BASE}/organizations/my-org/projects/?cursor={cursor}>; '
            f'rel="next"; results="{str(results).lower()}"; cursor="{cursor}"'
        )
    }


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "sentry"
    assert parsed["display_name"] == "Sentry"
    assert parsed["entry"] == "plugin:SentryPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "sentry"
    assert manifest.entry_class == "SentryPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


# ---------------------------------------------------------------------------
# Auth methods and tool surface
# ---------------------------------------------------------------------------


def test_auth_methods_is_api_key_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.API_KEY]


def test_tool_names_are_unique_valid_and_complete(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    names = [tool.name for tool in plugin.list_tools()]
    assert len(names) == len(set(names))
    assert len(names) == 22
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert {
        "whoami",
        "list_organizations",
        "list_projects",
        "get_project",
        "list_teams",
        "get_team",
        "list_organization_members",
        "list_issues",
        "get_issue",
        "update_issue",
        "list_issue_events",
        "get_issue_event",
        "list_releases",
        "get_release",
        "create_release",
        "list_project_keys",
        "list_dsns",
        "list_alert_rules",
        "list_monitors",
        "get_monitor",
        "list_organization_repos",
    } <= set(names)


def test_every_schema_is_object_valid_and_fresh(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    first = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    second = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    for name, schema in first.items():
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema["properties"], dict)
        Draft202012Validator.check_schema(schema)
        assert schema is not second[name]
        assert schema["properties"] is not second[name]["properties"]


def test_every_required_name_exists_in_properties(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    for tool in plugin.list_tools():
        for required in tool.input_schema.get("required", []):
            assert required in tool.input_schema["properties"]


def test_delete_release_is_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" in tools["delete_release"].description.upper()


def test_side_effect_tools_are_described_as_side_effects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "side effect" in tools["update_issue"].description.lower()
    assert "side effect" in tools["create_release"].description.lower()


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.connect()
    assert result.status is Status.NOT_CONNECTED
    assert http.calls == []


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (403, Status.AUTH_EXPIRED),
        (500, Status.ERROR),
        (503, Status.ERROR),
    ],
)
def test_connect_status_matrix(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    expected: Status,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(status_code, []))
    assert plugin.connect().status is expected
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/organizations/"
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert 0 < call["timeout"] < 60


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (503, Status.ERROR),
    ],
)
def test_ping_status_matrix(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    expected: Status,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(status_code, []))
    assert plugin.ping() is expected


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    assert plugin.ping() is Status.NOT_CONNECTED
    assert http.calls == []


@pytest.mark.parametrize(
    "exc", [requests.Timeout("slow"), requests.ConnectionError("down")]
)
def test_connect_network_error_is_error(
    example: Any, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=exc)
    assert plugin.connect().status is Status.ERROR
    assert plugin.ping() is Status.ERROR


# ---------------------------------------------------------------------------
# whoami
# ---------------------------------------------------------------------------


def test_whoami_reports_presence_without_token_value(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["mode"] == "api_key"
    assert result.result["credential_present"] is True
    assert result.result["base_url"] == API_BASE
    assert TOKEN not in json.dumps(result.result)


def test_whoami_without_key(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    result = plugin.invoke_tool("whoami", {})
    assert result.result is not None
    assert result.result["credential_present"] is False
    assert result.result["connected"] is False


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_list_organizations_returns_items_and_cursor(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = [{"id": "1", "slug": "my-org", "name": "My Org"}]
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, payload, headers=_link_header("0:0:1:0")),
    )
    result = plugin.invoke_tool("list_organizations", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["organizations"] == payload
    assert result.result["count"] == 1
    assert result.result["next_cursor"] == "0:0:1:0"
    assert 'rel=' not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/"


def test_cursor_absent_without_next_link(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_organizations", {})
    assert result.result is not None
    assert result.result["next_cursor"] is None


def test_cursor_absent_when_results_false(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, [], headers=_link_header("0:0:9:0", results=False)),
    )
    result = plugin.invoke_tool("list_organizations", {})
    assert result.result is not None
    assert result.result["next_cursor"] is None


def test_list_projects_passes_cursor(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, [{"id": "p1"}]))
    result = plugin.invoke_tool("list_projects", {"org_slug": "my-org", "cursor": "abc"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["projects"] == [{"id": "p1"}]
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/organizations/my-org/projects/"
    assert call["params"] == {"cursor": "abc"}


def test_get_project_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"slug": "backend"}))
    result = plugin.invoke_tool("get_project", {"org_slug": "my-org", "project_slug": "backend"})
    assert result.ok is True
    assert result.result == {"project": {"slug": "backend"}}
    assert http.calls[0]["url"] == f"{API_BASE}/projects/my-org/backend/"


def test_get_team_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"slug": "eng"}))
    plugin.invoke_tool("get_team", {"org_slug": "my-org", "team_slug": "eng"})
    assert http.calls[0]["url"] == f"{API_BASE}/teams/my-org/eng/"


def test_list_organization_members_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, [{"id": "m1"}]))
    result = plugin.invoke_tool("list_organization_members", {"org_slug": "my-org"})
    assert result.result is not None
    assert result.result["members"] == [{"id": "m1"}]
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/members/"


def test_list_issues_defaults_limit_and_forwards_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, [{"id": "i1"}]))
    result = plugin.invoke_tool(
        "list_issues",
        {
            "org_slug": "my-org",
            "project_slug": "backend",
            "query": "is:unresolved level:error",
            "statsPeriod": "24h",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["issues"] == [{"id": "i1"}]
    assert result.result["limit"] == example.DEFAULT_LIMIT
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/organizations/my-org/issues/"
    assert call["params"]["limit"] == example.DEFAULT_LIMIT
    assert call["params"]["project"] == "backend"
    assert call["params"]["query"] == "is:unresolved level:error"
    assert call["params"]["statsPeriod"] == "24h"


def test_list_issues_clamps_limit_to_max(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_issues", {"org_slug": "my-org", "limit": 1000})
    assert result.result is not None
    assert result.result["limit"] == example.MAX_LIMIT
    assert http.calls[0]["params"]["limit"] == example.MAX_LIMIT


def test_get_issue_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "123"}))
    result = plugin.invoke_tool("get_issue", {"org_slug": "my-org", "issue_id": "123"})
    assert result.result == {"issue": {"id": "123"}}
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/issues/123/"


def test_update_issue_sends_body_and_returns_issue(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"id": "123", "status": "resolved"}),
    )
    result = plugin.invoke_tool(
        "update_issue",
        {"org_slug": "my-org", "issue_id": "123", "status": "resolved", "hasSeen": True},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["issue"]["status"] == "resolved"
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_BASE}/organizations/my-org/issues/123/"
    assert call["json"] == {"status": "resolved", "hasSeen": True}


def test_list_issue_events_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, [{"eventID": EVENT_ID}], headers=_link_header("c2")),
    )
    result = plugin.invoke_tool("list_issue_events", {"org_slug": "my-org", "issue_id": "123"})
    assert result.result is not None
    assert result.result["next_cursor"] == "c2"
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/issues/123/events/"


def test_get_issue_event_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"eventID": EVENT_ID}))
    result = plugin.invoke_tool(
        "get_issue_event",
        {"org_slug": "my-org", "project_slug": "backend", "event_id": EVENT_ID},
    )
    assert result.result == {"event": {"eventID": EVENT_ID}}
    assert http.calls[0]["url"] == f"{API_BASE}/projects/my-org/backend/events/{EVENT_ID}/"


def test_list_releases_project_filter(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, [{"version": "1.0.0"}]))
    result = plugin.invoke_tool("list_releases", {"org_slug": "my-org", "project_slug": "backend"})
    assert result.result is not None
    assert result.result["releases"] == [{"version": "1.0.0"}]
    assert http.calls[0]["params"] == {"project": "backend"}
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/releases/"


def test_get_release_path_quotes_version(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"version": "1/2"}))
    plugin.invoke_tool("get_release", {"org_slug": "my-org", "version": "1/2"})
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/releases/1%2F2/"


def test_create_release_builds_body(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(201, {"version": "1.2.3"}))
    result = plugin.invoke_tool(
        "create_release",
        {
            "org_slug": "my-org",
            "version": "1.2.3",
            "projects": ["backend"],
            "ref": "abc123",
        },
    )
    assert result.ok is True
    assert result.result == {"release": {"version": "1.2.3"}}
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/organizations/my-org/releases/"
    assert call["json"] == {"version": "1.2.3", "projects": ["backend"], "ref": "abc123"}


def test_delete_release_sends_delete(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    result = plugin.invoke_tool("delete_release", {"org_slug": "my-org", "version": "1.2.3"})
    assert result.ok is True
    assert result.result == {"deleted": True, "version": "1.2.3"}
    assert http.calls[0]["method"] == "DELETE"
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/releases/1.2.3/"


def test_list_project_keys_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, [{"id": "k1"}]))
    result = plugin.invoke_tool(
        "list_project_keys", {"org_slug": "my-org", "project_slug": "backend"}
    )
    assert result.result is not None
    assert result.result["keys"] == [{"id": "k1"}]
    assert http.calls[0]["url"] == f"{API_BASE}/projects/my-org/backend/keys/"


def test_list_dsns_extracts_dsn(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = [
        {"id": "k1", "name": "Default", "isActive": True, "dsn": {"public": "abc"}},
        "not-a-dict",
    ]
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_dsns", {"org_slug": "my-org", "project_slug": "backend"})
    assert result.result is not None
    assert result.result["dsns"] == [
        {"id": "k1", "name": "Default", "isActive": True, "dsn": {"public": "abc"}}
    ]
    assert http.calls[0]["url"] == f"{API_BASE}/projects/my-org/backend/keys/"


def test_list_alert_rules_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, [{"id": "r1"}]))
    result = plugin.invoke_tool("list_alert_rules", {"org_slug": "my-org"})
    assert result.result is not None
    assert result.result["alert_rules"] == [{"id": "r1"}]
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/alert-rules/"


def test_list_monitors_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, [{"slug": "cron"}]))
    result = plugin.invoke_tool("list_monitors", {"org_slug": "my-org"})
    assert result.result is not None
    assert result.result["monitors"] == [{"slug": "cron"}]
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/monitors/"


def test_get_monitor_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"slug": "cron"}))
    result = plugin.invoke_tool("get_monitor", {"org_slug": "my-org", "monitor_slug": "cron"})
    assert result.result == {"monitor": {"slug": "cron"}}
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/monitors/cron/"


def test_list_organization_repos_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, [{"id": "repo1"}]))
    result = plugin.invoke_tool("list_organization_repos", {"org_slug": "my-org"})
    assert result.result is not None
    assert result.result["repos"] == [{"id": "repo1"}]
    assert http.calls[0]["url"] == f"{API_BASE}/organizations/my-org/repos/"


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "code", "retryable"),
    [
        (401, "auth_expired", False),
        (403, "auth_expired", False),
        (404, "not_found", False),
        (409, "conflict", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
        (503, "upstream_unavailable", True),
        (400, "upstream_error", False),
    ],
)
def test_status_mapping(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    code: str,
    retryable: bool,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(status_code, {"detail": "upstream"}))
    result = plugin.invoke_tool("list_projects", {"org_slug": "my-org"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("list_projects", {"org_slug": "my-org"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_projects", {"org_slug": "my-org"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_tool_without_key_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {"org_slug": "my-org"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


# ---------------------------------------------------------------------------
# Argument validation
# ---------------------------------------------------------------------------


def test_missing_required_argument_is_invalid_and_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_issue", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_org", ["../etc", "a/b", "a b", "a#b", "", "   "])
def test_slug_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_org: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {"org_slug": bad_org})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_id", ["abc", "-1", "1/2", "1 2", ""])
def test_issue_id_rejects_non_numeric(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_issue", {"org_slug": "my-org", "issue_id": bad_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_event_id_must_be_32_hex(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "get_issue_event",
        {"org_slug": "my-org", "project_slug": "backend", "event_id": "short"},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_issue_requires_a_field(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("update_issue", {"org_slug": "my-org", "issue_id": "123"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_list_issues_rejects_bad_stats_period(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "list_issues", {"org_slug": "my-org", "statsPeriod": "yesterday"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Environment, timeout and leakage
# ---------------------------------------------------------------------------


def test_base_url_env_override_is_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    monkeypatch.setenv(BASE_URL_ENV, "https://sentry.internal/api/0")
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_organizations", {})
    assert http.calls[0]["url"] == "https://sentry.internal/api/0/organizations/"


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("list_organizations", {})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60


def test_no_token_material_in_results_logs_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    payload = [{"id": "1", "slug": "my-org"}]
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_organizations", {}),
        plugin.invoke_tool("list_projects", {"org_slug": "my-org"}),
        plugin.invoke_tool("list_issues", {"org_slug": "my-org"}),
        plugin.invoke_tool("get_issue", {"org_slug": "my-org", "issue_id": "123"}),
    ]
    serialized = json.dumps(
        [
            {"result": item.result, "error": item.error.message if item.error else None}
            for item in results
        ]
    )
    assert TOKEN not in serialized
    assert TOKEN not in " ".join(message for _, message in logs)
    assert str(storage.values).count(TOKEN) == 0
    assert str(secrets.values).count(TOKEN) == 1


def test_token_absent_from_tool_descriptions_and_schemas(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    blob = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert TOKEN not in blob
