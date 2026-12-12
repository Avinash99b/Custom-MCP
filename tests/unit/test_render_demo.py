"""Unit tests for the ``render`` connector plugin.

The example module is imported directly from ``plugin_examples/render`` and
driven with an in-memory storage/secret context. Every HTTP call is served by a
monkeypatched ``_request`` so nothing touches the network.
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "render"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_RENDER_BASE_URL"
TOKEN = "rnd_test_secret_token_123456"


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
        self, status_code: int, payload: Any = None, *, json_raises: bool = False
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_raises = json_raises

    def json(self) -> Any:
        if self._json_raises:
            raise ValueError("no json body")
        return self._payload


class RecordingHttp:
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
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: Any = None,
        timeout: float = 5.0,
    ) -> FakeResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "params": params,
                "json": json,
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
    spec = importlib.util.spec_from_file_location("render_plugin_under_test", PLUGIN_PATH)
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
def _clear_base_url_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(BASE_URL_ENV, raising=False)


def _make_plugin(
    module: Any, *, key: str | None = None
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if key is not None:
        secrets.set("core.api_key", key)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="render",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/render/oauth/callback",
    )
    return module.RenderPlugin(ctx), storage, secrets, logs


def _install(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    *,
    response: FakeResponse | None = None,
    exc: BaseException | None = None,
) -> RecordingHttp:
    http = RecordingHttp(response=response, exc=exc)
    monkeypatch.setattr(module, "_request", http)
    return http


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "render"
    assert parsed["display_name"] == "Render"
    assert parsed["entry"] == "plugin:RenderPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["version"] == "1.0.0"
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "render"
    assert manifest.display_name == "Render"
    assert manifest.entry_class == "RenderPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


# ---------------------------------------------------------------------------
# Auth and tool surface
# ---------------------------------------------------------------------------


def test_auth_methods_is_api_key_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.API_KEY]


def test_tool_names_are_unique_and_valid(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    names = [tool.name for tool in plugin.list_tools()]
    assert len(names) == len(set(names))
    assert all(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) for name in names)
    assert 18 <= len(names) <= 24


def test_expected_tools_are_present(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    names = {tool.name for tool in plugin.list_tools()}
    expected = {
        "whoami",
        "list_owners",
        "list_services",
        "get_service",
        "update_service",
        "delete_service",
        "deploy_service",
        "list_deploys",
        "get_deploy",
        "rollback_deploy",
        "cancel_deploy",
        "list_env_vars",
        "update_env_vars",
        "list_logs",
        "list_postgres_instances",
        "get_postgres",
        "list_custom_domains",
        "add_custom_domain",
        "delete_custom_domain",
        "list_disks",
        "list_events",
        "list_projects",
        "get_project",
    }
    assert expected <= names


def test_every_schema_is_a_valid_object_schema(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    for tool in plugin.list_tools():
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema["required"], list)
        Draft202012Validator.check_schema(schema)


def test_schemas_are_fresh_objects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    first = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    second = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    for name, schema in first.items():
        assert schema is not second[name]
        assert schema["properties"] is not second[name]["properties"]


def test_schema_rejects_extra_property(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tool = next(t for t in plugin.list_tools() if t.name == "get_service")
    validator = Draft202012Validator(tool.input_schema)
    errors = list(validator.iter_errors({"service_id": "srv-1", "extra": 1}))
    assert errors


def test_destructive_tools_are_marked(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    destructive = (
        "delete_service",
        "rollback_deploy",
        "cancel_deploy",
        "delete_env_var",
        "delete_custom_domain",
    )
    for name in destructive:
        assert "DESTRUCTIVE" in tools[name].description.upper()


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a key")

    monkeypatch.setattr(example, "_request", fail)
    result = plugin.connect()
    assert result.status is Status.NOT_CONNECTED
    assert result.message == "No API key."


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
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(status_code, []))
    assert plugin.connect().status is expected


def test_connect_timeout_is_error(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    assert plugin.connect().status is Status.ERROR


def test_probe_uses_services_limit_one_and_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    assert plugin.ping() is Status.CONNECTED
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://api.render.com/v1/services"
    assert call["params"] == {"limit": 1}
    assert call["timeout"] == example.PROBE_TIMEOUT
    assert 0 < call["timeout"] <= 30


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a key")

    monkeypatch.setattr(example, "_request", fail)
    assert plugin.ping() is Status.NOT_CONNECTED


def test_ping_after_401_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(401))
    assert plugin.ping() is Status.AUTH_EXPIRED


# ---------------------------------------------------------------------------
# Every tool has a success case
# ---------------------------------------------------------------------------

_SUCCESS_CASES: dict[str, tuple[dict[str, Any], Any]] = {
    "list_owners": ({}, [{"owner": {"id": "tea-1"}, "cursor": "c1"}]),
    "list_services": ({}, [{"service": {"id": "srv-1"}, "cursor": "c1"}]),
    "get_service": ({"service_id": "srv-1"}, {"id": "srv-1", "name": "api"}),
    "update_service": (
        {"service_id": "srv-1", "name": "new"},
        {"id": "srv-1", "name": "new"},
    ),
    "delete_service": ({"service_id": "srv-1"}, {}),
    "deploy_service": (
        {"service_id": "srv-1", "clear_cache": True},
        {"id": "dep-1"},
    ),
    "list_deploys": (
        {"service_id": "srv-1"},
        [{"deploy": {"id": "dep-1"}, "cursor": "c1"}],
    ),
    "get_deploy": (
        {"service_id": "srv-1", "deploy_id": "dep-1"},
        {"id": "dep-1"},
    ),
    "rollback_deploy": (
        {"service_id": "srv-1", "deploy_id": "dep-1"},
        {"id": "dep-1"},
    ),
    "cancel_deploy": ({"service_id": "srv-1", "deploy_id": "dep-1"}, {}),
    "list_env_vars": (
        {"service_id": "srv-1"},
        [{"envVar": {"key": "A", "value": "x"}, "cursor": "c1"}],
    ),
    "update_env_vars": (
        {"service_id": "srv-1", "env_vars": [{"key": "A", "value": "b"}]},
        [{"envVar": {"key": "A"}}],
    ),
    "delete_env_var": ({"service_id": "srv-1", "key": "A"}, {}),
    "list_logs": (
        {"owner_id": "tea-1"},
        {"logs": [{"message": "hi"}], "hasMore": False},
    ),
    "list_postgres_instances": (
        {},
        [{"postgres": {"id": "dpg-1"}, "cursor": "c1"}],
    ),
    "get_postgres": ({"postgres_id": "dpg-1"}, {"id": "dpg-1"}),
    "list_custom_domains": (
        {"service_id": "srv-1"},
        [{"customDomain": {"id": "cdm-1"}, "cursor": "c1"}],
    ),
    "add_custom_domain": (
        {"service_id": "srv-1", "name": "www.example.com"},
        {"id": "cdm-1", "name": "www.example.com"},
    ),
    "delete_custom_domain": (
        {"service_id": "srv-1", "domain": "www.example.com"},
        {},
    ),
    "list_disks": (
        {"service_id": "srv-1"},
        [{"disk": {"id": "dsk-1"}, "cursor": "c1"}],
    ),
    "list_events": (
        {"service_id": "srv-1"},
        [{"event": {"id": "evt-1"}, "cursor": "c1"}],
    ),
    "list_projects": ({}, [{"project": {"id": "prj-1"}, "cursor": "c1"}]),
    "get_project": ({"project_id": "prj-1"}, {"id": "prj-1"}),
}


@pytest.mark.parametrize("tool_name", sorted(_SUCCESS_CASES))
def test_each_tool_success(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    args, payload = _SUCCESS_CASES[tool_name]
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is True, result.error
    assert isinstance(result.result, dict)


def test_whoami_reports_presence_without_key_value(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result == {
        "mode": "api_key",
        "connected": False,
        "credential_present": True,
    }
    assert TOKEN not in json.dumps(result.result)


def test_whoami_without_key(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("whoami", {})
    assert result.result == {
        "mode": "api_key",
        "connected": False,
        "credential_present": False,
    }


# ---------------------------------------------------------------------------
# List pagination and response shaping
# ---------------------------------------------------------------------------


def test_list_services_passes_limit_cursor_and_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "list_services",
        {
            "limit": 5,
            "cursor": "cur-1",
            "type": "web_service",
            "name": "api",
        },
    )
    assert result.ok is True
    assert http.calls[0]["params"] == {
        "limit": 5,
        "cursor": "cur-1",
        "type": "web_service",
        "name": "api",
    }


def test_list_extracts_wrapped_items_and_next_cursor(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = [
        {"service": {"id": "srv-1"}, "cursor": "c1"},
        {"service": {"id": "srv-2"}, "cursor": "c2"},
    ]
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_services", {})
    assert result.result is not None
    assert [item["id"] for item in result.result["services"]] == ["srv-1", "srv-2"]
    assert result.result["count"] == 2
    assert result.result["next_cursor"] == "c2"


def test_limit_is_clamped_to_100(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_owners", {"limit": 500})
    assert result.ok is True
    assert http.calls[0]["params"]["limit"] == 100


def test_limit_below_one_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_owners", {"limit": 0})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "code", "retryable"),
    [
        (401, "auth_expired", False),
        (403, "auth_expired", False),
        (404, "not_found", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
        (503, "upstream_unavailable", True),
    ],
)
def test_tool_status_mapping(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    code: str,
    retryable: bool,
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(status_code))
    result = plugin.invoke_tool("list_owners", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


def test_tool_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("list_owners", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_owners", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"


def test_tool_without_key_is_auth_expired(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("list_owners", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


# ---------------------------------------------------------------------------
# Defensive validation (no HTTP on a rejected call)
# ---------------------------------------------------------------------------


def test_missing_required_service_id_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_service", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_service_requires_a_field(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("update_service", {"service_id": "srv-1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_id",
    ["../services", "srv/../../x", "srv-1?x=1", "srv 1", "", "a" * 129],
)
def test_invalid_path_ids_are_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_service", {"service_id": bad_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_valid_id_is_used_in_the_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "srv-a_1"}))
    result = plugin.invoke_tool("get_service", {"service_id": "srv-a_1"})
    assert result.ok is True
    assert http.calls[0]["url"] == "https://api.render.com/v1/services/srv-a_1"


# ---------------------------------------------------------------------------
# Base URL override and headers
# ---------------------------------------------------------------------------


def test_base_url_comes_from_environment_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    monkeypatch.setenv(BASE_URL_ENV, "https://render.test/v1/")
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_owners", {})
    assert result.ok is True
    assert http.calls[0]["url"] == "https://render.test/v1/owners"


def test_authorization_and_accept_headers(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_owners", {})
    headers = http.calls[0]["headers"]
    assert headers is not None
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Accept"] == "application/json"


def test_every_tool_request_has_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_owners", {})
    timeout = http.calls[0]["timeout"]
    assert isinstance(timeout, (int, float))
    assert 0 < timeout <= 30
    assert timeout == example.HTTP_TIMEOUT


# ---------------------------------------------------------------------------
# Env vars and logs shaping
# ---------------------------------------------------------------------------


def test_list_env_vars_hides_values_by_default(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = [{"envVar": {"key": "SECRET", "value": "super-sensitive"}, "cursor": "c1"}]
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_env_vars", {"service_id": "srv-1"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["env_vars"][0] == {"key": "SECRET", "has_value": True}
    assert result.result["next_cursor"] == "c1"
    assert "super-sensitive" not in json.dumps(result.result)


def test_list_env_vars_can_include_values(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = [{"envVar": {"key": "SECRET", "value": "super-sensitive"}}]
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "list_env_vars", {"service_id": "srv-1", "include_values": True}
    )
    assert result.result["env_vars"][0]["value"] == "super-sensitive"


def test_update_env_vars_builds_replacement_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = [{"envVar": {"key": "FOO"}}, {"envVar": {"key": "BAZ"}}]
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "update_env_vars",
        {
            "service_id": "srv-1",
            "env_vars": [
                {"key": "FOO", "value": "bar"},
                {"key": "BAZ", "generate_value": True},
            ],
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"].endswith("/services/srv-1/env-vars")
    assert call["json"] == [
        {"key": "FOO", "value": "bar"},
        {"key": "BAZ", "generateValue": True},
    ]


def test_update_env_vars_rejects_bad_item_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "update_env_vars",
        {"service_id": "srv-1", "env_vars": [{"key": "1BAD", "value": "x"}]},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_list_logs_passes_filters_and_shapes_result(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = {
        "logs": [{"message": "boom"}],
        "hasMore": True,
        "nextStartTime": "2026-01-02T03:04:05Z",
        "nextEndTime": "2026-01-02T03:09:05Z",
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "list_logs",
        {
            "owner_id": "tea-1",
            "resource": "srv-1",
            "start_time": "2026-01-02T03:04:05Z",
            "end_time": "2026-01-02T03:09:05Z",
            "limit": 5,
            "text": "boom",
        },
    )
    assert result.ok is True
    assert http.calls[0]["params"] == {
        "ownerId": "tea-1",
        "limit": 5,
        "resource": "srv-1",
        "startTime": "2026-01-02T03:04:05Z",
        "endTime": "2026-01-02T03:09:05Z",
        "text": "boom",
    }
    assert result.result["logs"] == [{"message": "boom"}]
    assert result.result["has_more"] is True


def test_list_logs_rejects_bad_timestamp_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "list_logs", {"owner_id": "tea-1", "start_time": "not-a-date"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# No credential leakage
# ---------------------------------------------------------------------------


def test_no_api_key_in_results_tools_storage_or_logs(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, _, logs = _make_plugin(example, key=TOKEN)

    _install(monkeypatch, example, response=FakeResponse(200, []))
    results = [plugin.invoke_tool("whoami", {}), plugin.invoke_tool("list_owners", {})]

    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"id": "srv-1", "name": "api"}),
    )
    results.append(plugin.invoke_tool("get_service", {"service_id": "srv-1"}))

    tools = [
        {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
        for tool in plugin.list_tools()
    ]
    serialized = json.dumps(
        {
            "results": [result.result for result in results],
            "errors": [
                result.error.message if result.error is not None else None
                for result in results
            ],
            "tools": tools,
            "storage": storage.values,
        }
    )
    assert TOKEN not in serialized
    assert TOKEN not in " ".join(message for _, message in logs)


def test_list_disks_uses_global_endpoint_with_service_filter(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_disks", {"service_id": "srv-1"})
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"].endswith("/disks")
    assert "/services/" not in call["url"]
    assert call["params"]["serviceId"] == "srv-1"


def test_list_events_targets_the_service_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_events", {"service_id": "srv-1"})
    assert result.ok is True
    call = http.calls[0]
    assert call["url"].endswith("/services/srv-1/events")
    assert "resourceId" not in call["params"]


def test_deploy_service_maps_clear_cache_to_enum(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"deploy": {"id": "dep-1"}})
    )
    plugin.invoke_tool("deploy_service", {"service_id": "srv-1", "clear_cache": True})
    assert http.calls[0]["json"]["clearCache"] == "clear"
    plugin.invoke_tool("deploy_service", {"service_id": "srv-1", "clear_cache": False})
    assert http.calls[1]["json"]["clearCache"] == "do_not_clear"


def test_update_service_maps_auto_deploy_to_enum(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"service": {"id": "srv-1"}})
    )
    plugin.invoke_tool("update_service", {"service_id": "srv-1", "auto_deploy": False})
    assert http.calls[0]["json"]["autoDeploy"] == "no"
    plugin.invoke_tool("update_service", {"service_id": "srv-1", "auto_deploy": True})
    assert http.calls[1]["json"]["autoDeploy"] == "yes"
