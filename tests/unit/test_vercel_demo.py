"""Unit tests for the ``vercel`` connector plugin.

The example module is imported directly from ``plugin_examples/vercel`` and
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "vercel"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_VERCEL_BASE_URL"
TOKEN = "vercel_test_secret_token_123456"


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
    spec = importlib.util.spec_from_file_location("vercel_plugin_under_test", PLUGIN_PATH)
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
        slug="vercel",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/vercel/oauth/callback",
    )
    return module.VercelPlugin(ctx), storage, secrets, logs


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
    assert parsed["name"] == "vercel"
    assert parsed["display_name"] == "Vercel"
    assert parsed["entry"] == "plugin:VercelPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["version"] == "1.0.0"
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "vercel"
    assert manifest.display_name == "Vercel"
    assert manifest.entry_class == "VercelPlugin"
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
        "list_teams",
        "get_team",
        "list_projects",
        "get_project",
        "create_project",
        "update_project",
        "delete_project",
        "list_deployments",
        "get_deployment",
        "create_deployment",
        "cancel_deployment",
        "delete_deployment",
        "get_deployment_events",
        "list_env_vars",
        "create_env_var",
        "update_env_var",
        "delete_env_var",
        "list_domains",
        "get_domain",
        "list_project_domains",
        "add_project_domain",
        "list_aliases",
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
    tool = next(t for t in plugin.list_tools() if t.name == "get_project")
    validator = Draft202012Validator(tool.input_schema)
    errors = list(validator.iter_errors({"project_id": "prj-1", "extra": 1}))
    assert errors


def test_destructive_tools_are_marked(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    destructive = (
        "delete_project",
        "create_deployment",
        "delete_deployment",
        "delete_env_var",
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
    assert result.message == "No access token."


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (201, Status.CONNECTED),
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
    _install(monkeypatch, example, response=FakeResponse(status_code, {}))
    assert plugin.connect().status is expected


def test_connect_timeout_is_error(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    assert plugin.connect().status is Status.ERROR


def test_probe_uses_user_endpoint_and_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"user": {}}))
    assert plugin.ping() is Status.CONNECTED
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://api.vercel.com/v2/user"
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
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
    "list_teams": ({}, {"teams": [{"id": "team_1"}], "pagination": {"count": 1}}),
    "get_team": ({"team_id": "team_1"}, {"id": "team_1", "slug": "acme"}),
    "list_projects": (
        {},
        {"projects": [{"id": "prj_1", "name": "web"}], "pagination": {"count": 1}},
    ),
    "get_project": ({"project_id": "prj_1"}, {"id": "prj_1", "name": "web"}),
    "create_project": ({"name": "web"}, {"id": "prj_1", "name": "web"}),
    "update_project": ({"project_id": "prj_1", "name": "new"}, {"id": "prj_1"}),
    "delete_project": ({"project_id": "prj_1"}, {}),
    "list_deployments": (
        {},
        {"deployments": [{"uid": "dpl_1"}], "pagination": {"count": 1}},
    ),
    "get_deployment": ({"deployment_id": "dpl_1"}, {"id": "dpl_1", "readyState": "READY"}),
    "create_deployment": ({"project": "web"}, {"id": "dpl_1"}),
    "cancel_deployment": ({"deployment_id": "dpl_1"}, {"id": "dpl_1"}),
    "delete_deployment": ({"deployment_id": "dpl_1"}, {}),
    "get_deployment_events": ({"deployment_id": "dpl_1"}, {"events": [{"text": "build"}]}),
    "list_env_vars": ({"project_id": "prj_1"}, {"envs": [{"id": "env_1", "key": "A"}]}),
    "create_env_var": (
        {"project_id": "prj_1", "key": "API_KEY", "value": "x"},
        {"id": "env_1", "key": "API_KEY"},
    ),
    "update_env_var": (
        {"project_id": "prj_1", "env_id": "env_1", "value": "y"},
        {"id": "env_1"},
    ),
    "delete_env_var": ({"project_id": "prj_1", "env_id": "env_1"}, {}),
    "list_domains": ({}, {"domains": [{"name": "example.com"}]}),
    "get_domain": ({"domain": "example.com"}, {"name": "example.com"}),
    "list_project_domains": ({"project_id": "prj_1"}, {"domains": [{"name": "a.com"}]}),
    "add_project_domain": (
        {"project_id": "prj_1", "name": "example.com"},
        {"name": "example.com"},
    ),
    "list_aliases": ({}, {"aliases": [{"uid": "ali_1"}]}),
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
        "base_url": "https://api.vercel.com",
    }
    assert TOKEN not in json.dumps(result.result)


def test_whoami_without_key(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("whoami", {})
    assert result.result is not None
    assert result.result["credential_present"] is False
    assert result.result["connected"] is False


# ---------------------------------------------------------------------------
# Team scoping, pagination and response shaping
# ---------------------------------------------------------------------------


def test_team_id_is_passed_as_query_parameter(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {"team_id": "team_abc", "limit": 5})
    assert result.ok is True
    call = http.calls[0]
    assert call["params"]["teamId"] == "team_abc"
    assert call["params"]["limit"] == 5
    # The access token must never be placed in a query string.
    assert TOKEN not in json.dumps(call["params"])


def test_team_id_may_be_a_slug(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_deployments", {"team_id": "acme-team"})
    assert http.calls[0]["params"]["teamId"] == "acme-team"


@pytest.mark.parametrize("bad_team", ["team 1", "team/1", "team\n1", "x" * 101])
def test_bad_team_id_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_team: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {"team_id": bad_team})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_list_deployments_passes_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "list_deployments",
        {
            "project_id": "prj_1",
            "state": "READY",
            "target": "production",
            "limit": 10,
            "until": 1700000000000,
        },
    )
    assert result.ok is True
    assert http.calls[0]["params"] == {
        "limit": 10,
        "projectId": "prj_1",
        "state": "READY",
        "target": "production",
        "until": 1700000000000,
    }


def test_list_projects_shapes_wrapped_items_and_pagination(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = {
        "projects": [{"id": "prj_1"}, {"id": "prj_2"}],
        "pagination": {"count": 2, "next": 1700000000000},
    }
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_projects", {})
    assert result.result is not None
    assert [item["id"] for item in result.result["projects"]] == ["prj_1", "prj_2"]
    assert result.result["count"] == 2
    assert result.result["pagination"]["next"] == 1700000000000


def test_limit_is_clamped_to_100(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {"limit": 5000})
    assert result.ok is True
    assert http.calls[0]["params"]["limit"] == 100


def test_limit_below_one_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {"limit": 0})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_quote_encodes_path_segments(example: Any) -> None:
    assert example._quote("a/b c") == "a%2Fb%20c"


# ---------------------------------------------------------------------------
# Body construction
# ---------------------------------------------------------------------------


def test_create_env_var_builds_body(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "env_1"}))
    result = plugin.invoke_tool(
        "create_env_var",
        {
            "project_id": "prj_1",
            "key": "API_KEY",
            "value": "secret-value",
            "type": "encrypted",
            "target": ["production"],
            "git_branch": "main",
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://api.vercel.com/v10/projects/prj_1/env"
    assert call["json"] == {
        "key": "API_KEY",
        "value": "secret-value",
        "type": "encrypted",
        "target": ["production"],
        "gitBranch": "main",
    }


def test_update_env_var_requires_a_field(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "update_env_var", {"project_id": "prj_1", "env_id": "env_1"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_deployment_gets_a_longer_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "dpl_1"}))
    result = plugin.invoke_tool("create_deployment", {"project": "web", "target": "preview"})
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://api.vercel.com/v13/deployments"
    assert call["json"]["project"] == "web"
    assert call["json"]["name"] == "web"
    assert call["json"]["target"] == "preview"
    assert call["timeout"] == example.CREATE_DEPLOYMENT_TIMEOUT
    assert 0 < call["timeout"] <= 30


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
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


def test_tool_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"


def test_tool_without_key_is_auth_expired(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


def test_token_with_newline_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="tok\r\nInjected: 1")
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


# ---------------------------------------------------------------------------
# Defensive validation (no HTTP on a rejected call)
# ---------------------------------------------------------------------------


def test_missing_required_project_id_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_project", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_project_requires_name_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("create_project", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_env_var_requires_value_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "create_env_var", {"project_id": "prj_1", "key": "API_KEY"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_id",
    ["../projects", "prj/../../x", "prj_1?x=1", "prj 1", "prj#frag", "", "a" * 101],
)
def test_invalid_project_ids_are_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_project", {"project_id": bad_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_valid_project_id_is_used_in_the_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "prj-a_1"}))
    result = plugin.invoke_tool("get_project", {"project_id": "prj-a_1"})
    assert result.ok is True
    assert http.calls[0]["url"] == "https://api.vercel.com/v9/projects/prj-a_1"


# ---------------------------------------------------------------------------
# Base URL override and headers
# ---------------------------------------------------------------------------


def test_base_url_comes_from_environment_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    monkeypatch.setenv(BASE_URL_ENV, "https://vercel.test/")
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is True
    assert http.calls[0]["url"] == "https://vercel.test/v10/projects"


def test_authorization_and_accept_headers(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_projects", {})
    headers = http.calls[0]["headers"]
    assert headers is not None
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Accept"] == "application/json"


def test_every_tool_request_has_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_projects", {})
    timeout = http.calls[0]["timeout"]
    assert isinstance(timeout, (int, float))
    assert 0 < timeout <= 30
    assert timeout == example.HTTP_TIMEOUT


# ---------------------------------------------------------------------------
# No credential leakage
# ---------------------------------------------------------------------------


def test_no_token_in_results_tools_storage_or_logs(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, _, logs = _make_plugin(example, key=TOKEN)

    _install(monkeypatch, example, response=FakeResponse(200, []))
    results = [plugin.invoke_tool("whoami", {}), plugin.invoke_tool("list_projects", {})]

    _install(monkeypatch, example, response=FakeResponse(200, {"id": "prj_1"}))
    results.append(plugin.invoke_tool("get_project", {"project_id": "prj_1"}))

    _install(monkeypatch, example, response=FakeResponse(200, {"teams": []}))
    results.append(plugin.invoke_tool("list_teams", {}))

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


def test_create_env_var_defaults_type_and_target(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "env_1"}))
    result = plugin.invoke_tool(
        "create_env_var", {"project_id": "prj_1", "key": "K", "value": "v"}
    )
    assert result.ok is True
    body = http.calls[0]["json"]
    assert body["type"] == "encrypted"
    assert body["target"] == ["production", "preview", "development"]


def test_create_project_env_vars_include_target(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "prj_1"}))
    result = plugin.invoke_tool(
        "create_project",
        {"name": "web", "environment_variables": {"K": "v"}},
    )
    assert result.ok is True
    body = http.calls[0]["json"]
    assert body["environmentVariables"] == [
        {"key": "K", "value": "v", "target": ["production", "preview", "development"]}
    ]


def test_list_env_vars_can_return_more_than_100(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = {"envs": [{"id": f"env_{i}", "key": f"K{i}"} for i in range(150)]}
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_env_vars", {"project_id": "prj_1", "limit": 1000})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 150
    assert result.result.get("truncated") is not True
