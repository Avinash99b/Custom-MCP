"""Unit tests for the ``supabase`` connector plugin.

The example module is imported directly from ``plugin_examples/supabase`` and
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "supabase"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_SUPABASE_BASE_URL"
API_BASE = "https://api.supabase.com/v1"

TOKEN = "sbp_test_secret_token_1234567890"
REF = "abcdefghijklmnopqrst"  # 20 lowercase characters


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
    spec = importlib.util.spec_from_file_location("supabase_plugin_under_test", PLUGIN_PATH)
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
        slug="supabase",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/supabase/oauth/callback",
    )
    return module.SupabasePlugin(ctx), storage, secrets, logs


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
    assert parsed["name"] == "supabase"
    assert parsed["display_name"] == "Supabase"
    assert parsed["entry"] == "plugin:SupabasePlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["version"] == "1.0.0"
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "supabase"
    assert manifest.display_name == "Supabase"
    assert manifest.entry_class == "SupabasePlugin"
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
    assert 18 <= len(names) <= 26


def test_expected_tools_are_present(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    names = {tool.name for tool in plugin.list_tools()}
    expected = {
        "whoami",
        "list_organizations",
        "list_projects",
        "get_project",
        "create_project",
        "delete_project",
        "list_project_api_keys",
        "create_project_api_key",
        "delete_project_api_key",
        "list_project_secrets",
        "create_project_secrets",
        "delete_project_secrets",
        "list_edge_functions",
        "get_edge_function",
        "delete_edge_function",
        "list_database_backups",
        "get_auth_config",
        "update_auth_config",
        "list_organization_members",
        "list_branches",
        "create_branch",
        "delete_branch",
        "get_project_health",
        "list_project_addons",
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
    assert list(validator.iter_errors({"ref": REF, "extra": 1}))


def test_destructive_tools_are_marked(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    destructive = (
        "delete_project",
        "delete_project_api_key",
        "delete_project_secrets",
        "delete_edge_function",
        "delete_branch",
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
    _install(monkeypatch, example, response=FakeResponse(status_code, []))
    assert plugin.connect().status is expected


def test_connect_timeout_is_error(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    assert plugin.connect().status is Status.ERROR


def test_probe_uses_projects_endpoint_and_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    assert plugin.ping() is Status.CONNECTED
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/projects"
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

_KEY_VALUE = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.secret-key-value"
_CREATED_KEY_VALUE = "sbp_created_key_value_do_not_leak"
_SECRET_VALUE = "topsecret-secret-value"
_CREATED_SECRET_VALUE = "created-secret-value"

_SUCCESS_CASES: dict[str, tuple[dict[str, Any], Any]] = {
    "list_organizations": ({}, [{"id": "org-1", "name": "Acme"}]),
    "list_projects": ({}, [{"id": REF, "name": "proj", "region": "us-east-1"}]),
    "get_project": ({"ref": REF}, {"id": REF, "name": "proj"}),
    "create_project": (
        {
            "name": "proj",
            "organization_slug": "org-1",
            "region": "us-east-1",
            "db_pass": "s3cret-db-pass",
        },
        {"id": REF, "name": "proj"},
    ),
    "delete_project": ({"ref": REF}, None),
    "list_project_api_keys": (
        {"ref": REF},
        [{"id": "key-1", "name": "anon", "api_key": _KEY_VALUE, "type": "legacy"}],
    ),
    "create_project_api_key": (
        {"ref": REF, "name": "mine", "type": "secret"},
        {"id": "key-2", "name": "mine", "api_key": _CREATED_KEY_VALUE, "type": "secret"},
    ),
    "delete_project_api_key": ({"ref": REF, "id": "key-1"}, None),
    "list_project_secrets": (
        {"ref": REF},
        [{"name": "FOO", "value": _SECRET_VALUE}],
    ),
    "create_project_secrets": (
        {"ref": REF, "secrets": [{"name": "FOO", "value": _SECRET_VALUE}]},
        [{"name": "FOO", "value": _CREATED_SECRET_VALUE}],
    ),
    "delete_project_secrets": ({"ref": REF, "names": ["FOO"]}, None),
    "list_edge_functions": ({"ref": REF}, [{"slug": "fn-1", "name": "fn-1"}]),
    "get_edge_function": ({"ref": REF, "slug": "fn-1"}, {"slug": "fn-1"}),
    "delete_edge_function": ({"ref": REF, "slug": "fn-1"}, None),
    "list_database_backups": ({"ref": REF}, [{"id": "b1", "status": "COMPLETED"}]),
    "get_auth_config": (
        {"ref": REF},
        {"site_url": "https://x", "external_github_secret": "gh-client-secret"},
    ),
    "update_auth_config": (
        {"ref": REF, "config": {"site_url": "https://y"}},
        {"site_url": "https://y"},
    ),
    "list_organization_members": ({"org_id": "org-1"}, [{"user_id": "u1"}]),
    "list_branches": ({"ref": REF}, [{"id": "br-1", "name": "preview"}]),
    "create_branch": ({"ref": REF, "name": "preview"}, {"id": "br-1", "name": "preview"}),
    "delete_branch": ({"branch_id": "br-1"}, None),
    "get_project_health": (
        {"ref": REF, "services": "db,auth"},
        [{"name": "db", "healthy": True}],
    ),
    "list_project_addons": ({"ref": REF}, [{"id": "addon-1"}]),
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


def test_whoami_reports_presence_without_token_value(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result == {
        "mode": "api_key",
        "connected": False,
        "credential_present": True,
    }
    assert TOKEN not in json.dumps(result.result)


def test_whoami_reports_connected_after_successful_connect(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(200, []))
    assert plugin.connect().status is Status.CONNECTED
    result = plugin.invoke_tool("whoami", {})
    assert result.result == {
        "mode": "api_key",
        "connected": True,
        "credential_present": True,
    }


def test_whoami_without_key(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("whoami", {})
    assert result.result == {
        "mode": "api_key",
        "connected": False,
        "credential_present": False,
    }


# ---------------------------------------------------------------------------
# Secret / key redaction (hard requirement)
# ---------------------------------------------------------------------------


def test_list_project_api_keys_drops_key_value(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = [{"id": "key-1", "name": "anon", "api_key": _KEY_VALUE, "type": "legacy"}]
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_project_api_keys", {"ref": REF})
    assert result.ok is True
    assert result.result is not None
    assert result.result["api_keys"] == [{"id": "key-1", "name": "anon", "type": "legacy"}]
    assert _KEY_VALUE not in json.dumps(result.result)


def test_list_project_secrets_returns_names_only(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = [{"name": "FOO", "value": _SECRET_VALUE}, {"name": "BAR", "value": "x"}]
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_project_secrets", {"ref": REF})
    assert result.ok is True
    assert result.result is not None
    assert [item["name"] for item in result.result["secrets"]] == ["FOO", "BAR"]
    assert all("value" not in item for item in result.result["secrets"])
    assert _SECRET_VALUE not in json.dumps(result.result)


def test_create_project_api_key_does_not_echo_value(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = {"id": "key-2", "name": "mine", "api_key": _CREATED_KEY_VALUE}
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "create_project_api_key", {"ref": REF, "name": "mine", "type": "secret"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["created"] == {"id": "key-2", "name": "mine"}
    assert _CREATED_KEY_VALUE not in json.dumps(result.result)


def test_create_project_secrets_does_not_echo_values(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = [{"name": "FOO", "value": _CREATED_SECRET_VALUE}]
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "create_project_secrets",
        {"ref": REF, "secrets": [{"name": "FOO", "value": _SECRET_VALUE}]},
    )
    assert result.ok is True
    assert result.result == {"created": ["FOO"], "count": 1}
    assert _SECRET_VALUE not in json.dumps(result.result)
    assert _CREATED_SECRET_VALUE not in json.dumps(result.result)


def test_get_auth_config_strips_provider_secrets(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    payload = {
        "site_url": "https://x",
        "external_github_secret": "gh-client-secret",
        "smtp_pass": "smtp-password",
    }
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("get_auth_config", {"ref": REF})
    assert result.ok is True
    assert result.result == {"auth_config": {"site_url": "https://x"}}
    serialized = json.dumps(result.result)
    assert "gh-client-secret" not in serialized
    assert "smtp-password" not in serialized


# ---------------------------------------------------------------------------
# Request shaping
# ---------------------------------------------------------------------------


def test_list_project_api_keys_sends_reveal_false(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_project_api_keys", {"ref": REF})
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/projects/{REF}/api-keys"
    assert call["params"] == {"reveal": "false"}


def test_create_project_sends_expected_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": REF}))
    result = plugin.invoke_tool(
        "create_project",
        {
            "name": "proj",
            "organization_slug": "org-1",
            "region": "us-east-1",
            "db_pass": "s3cret-db-pass",
            "plan": "pro",
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/projects"
    assert call["json"] == {
        "name": "proj",
        "organization_slug": "org-1",
        "region": "us-east-1",
        "db_pass": "s3cret-db-pass",
        "plan": "pro",
    }
    assert "s3cret-db-pass" not in json.dumps(result.result)


def test_create_branch_uses_branch_name(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "br-1"}))
    plugin.invoke_tool("create_branch", {"ref": REF, "name": "preview"})
    assert http.calls[0]["json"] == {"branch_name": "preview"}


def test_delete_project_secrets_sends_name_list(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200))
    plugin.invoke_tool("delete_project_secrets", {"ref": REF, "names": ["FOO", "BAR"]})
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["json"] == ["FOO", "BAR"]


def test_get_project_health_passes_services_param(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("get_project_health", {"ref": REF, "services": "db,auth"})
    assert http.calls[0]["params"] == {"services": "db,auth"}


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


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


# ---------------------------------------------------------------------------
# Defensive validation (no HTTP on a rejected call)
# ---------------------------------------------------------------------------


def test_missing_required_argument_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_project", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_project_requires_db_pass_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "create_project",
        {"name": "p", "organization_slug": "org-1", "region": "us-east-1"},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_ref",
    ["../projects", "short", "ABCDEFGHIJKLMNOPQRST", "abcdefghijklmnopqrs!", "a" * 21, ""],
)
def test_invalid_ref_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_ref: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_project", {"ref": bad_ref})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_project_secrets_rejects_bad_name_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "create_project_secrets",
        {"ref": REF, "secrets": [{"name": "1BAD", "value": "x"}]},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_auth_config_requires_object_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("update_auth_config", {"ref": REF})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Base URL override, headers and timeouts
# ---------------------------------------------------------------------------


def test_base_url_comes_from_environment_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    monkeypatch.setenv(BASE_URL_ENV, "https://supabase.test/v1/")
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is True
    assert http.calls[0]["url"] == "https://supabase.test/v1/projects"


def test_authorization_and_content_type_headers(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_projects", {})
    headers = http.calls[0]["headers"]
    assert headers is not None
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Content-Type"] == "application/json"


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


def test_no_token_or_secret_material_in_results_tools_storage_or_logs(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, _, logs = _make_plugin(example, key=TOKEN)

    results = [plugin.invoke_tool("whoami", {})]

    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            [{"id": "key-1", "name": "anon", "api_key": _KEY_VALUE, "type": "legacy"}],
        ),
    )
    results.append(plugin.invoke_tool("list_project_api_keys", {"ref": REF}))

    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, [{"name": "FOO", "value": _SECRET_VALUE}]),
    )
    results.append(plugin.invoke_tool("list_project_secrets", {"ref": REF}))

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
    for secret in (TOKEN, _KEY_VALUE, _SECRET_VALUE):
        assert secret not in serialized
        assert secret not in " ".join(message for _, message in logs)


def test_auth_config_strips_messagebird_access_key(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    secret = "msgbrd_live_secret_abc123"
    payload = {"site_url": "https://x", "sms_messagebird_access_key": secret}
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("get_auth_config", {"ref": REF})
    assert result.ok is True
    assert result.result is not None
    assert "sms_messagebird_access_key" not in result.result["auth_config"]
    assert secret not in json.dumps(result.result)


def test_delete_branch_uses_global_branch_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200))
    result = plugin.invoke_tool("delete_branch", {"branch_id": "br-1"})
    assert result.ok is True
    assert http.calls[0]["method"] == "DELETE"
    assert http.calls[0]["url"] == f"{API_BASE}/branches/br-1"


def test_list_project_addons_uses_billing_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_project_addons", {"ref": REF})
    assert http.calls[0]["url"] == f"{API_BASE}/projects/{REF}/billing/addons"


@pytest.mark.parametrize(
    "args",
    [
        {"ref": REF, "name": "mine"},
        {"ref": REF, "name": "BadName", "type": "secret"},
        {"ref": REF, "name": "ab", "type": "secret"},
        {"ref": REF, "name": "mine", "type": "anon"},
    ],
)
def test_create_project_api_key_rejects_invalid_input(
    example: Any, monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("create_project_api_key", args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []
