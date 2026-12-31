"""Unit tests for the ``pagerduty`` connector plugin.

The example module is imported directly from ``plugin_examples/pagerduty`` and
driven with an in-memory storage/secret context. Every HTTP call is served by a
monkeypatched ``_request`` helper, so nothing touches the network.
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
import requests
from jsonschema import Draft202012Validator

from mcp_plugin_sdk import AuthMode, PluginContext, Status

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "pagerduty"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_PAGERDUTY_BASE_URL"
API_BASE = "https://pagerduty.test"
TOKEN = "pd_test_1234567890abcdef"
FROM_EMAIL = "ops@example.com"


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
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_raises = json_raises

    def json(self) -> Any:
        if self._json_raises:
            raise ValueError("no json body")
        return self._payload


class RecordingRequest:
    """A monkeypatched ``_request`` that records every call."""

    def __init__(
        self,
        response: FakeResponse | None = None,
        exc: BaseException | None = None,
        responses: list[FakeResponse] | None = None,
    ) -> None:
        self.response = response
        self.exc = exc
        self.responses = responses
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
        if self.responses is not None:
            index = min(len(self.calls) - 1, len(self.responses) - 1)
            return self.responses[index]
        assert self.response is not None
        return self.response


@pytest.fixture(scope="module")
def example() -> Any:
    """Import the example plugin module directly from its source file."""
    spec = importlib.util.spec_from_file_location("pagerduty_plugin_under_test", PLUGIN_PATH)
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
        slug="pagerduty",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/pagerduty/oauth/callback",
    )
    return module.PagerDutyPlugin(ctx), storage, secrets, logs


def _install(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    *,
    response: FakeResponse | None = None,
    exc: BaseException | None = None,
    responses: list[FakeResponse] | None = None,
) -> RecordingRequest:
    http = RecordingRequest(response, exc, responses)
    monkeypatch.setattr(module, "_request", http)
    return http


def _schema_for(plugin: Any, name: str) -> dict[str, Any]:
    tools = {tool.name: tool for tool in plugin.list_tools()}
    schema: dict[str, Any] = tools[name].input_schema
    return schema


def _user_response() -> FakeResponse:
    return FakeResponse(200, {"user": {"id": "PUSER1", "email": FROM_EMAIL}})


# ---------------------------------------------------------------------------
# Manifest and packaging
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "pagerduty"
    assert parsed["display_name"] == "PagerDuty"
    assert parsed["entry"] == "plugin:PagerDutyPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "pagerduty"
    assert manifest.entry_class == "PagerDutyPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


def test_package_validates_with_core_validator() -> None:
    from custom_mcp.plugins.packaging import validate_package

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in ("manifest.json", "plugin.py", "README.md"):
            archive.write(EXAMPLE_DIR / name, name)
    validated = validate_package(buffer.getvalue(), max_size_bytes=20 * 1024 * 1024)
    assert validated.manifest.name == "pagerduty"
    assert validated.warnings == ()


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
    assert len(names) == 16
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert {
        "whoami",
        "list_incidents",
        "get_incident",
        "create_incident",
        "update_incident",
        "acknowledge_incident",
        "resolve_incident",
        "list_services",
        "get_service",
        "list_users",
        "get_user",
        "list_schedules",
        "get_schedule",
        "list_oncalls",
        "list_escalation_policies",
        "list_teams",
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


def test_side_effect_tools_are_described_as_side_effects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in (
        "create_incident",
        "update_incident",
        "acknowledge_incident",
        "resolve_incident",
    ):
        assert "side effect" in tools[name].description.lower()
    for name in (
        "list_incidents",
        "get_incident",
        "list_services",
        "get_service",
        "list_users",
        "get_user",
        "list_schedules",
        "get_schedule",
        "list_oncalls",
        "list_escalation_policies",
        "list_teams",
    ):
        assert "side effect" not in tools[name].description.lower()


def test_write_tool_descriptions_document_from_email(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in (
        "create_incident",
        "update_incident",
        "acknowledge_incident",
        "resolve_incident",
    ):
        assert "From" in tools[name].description
        assert "from_email" in tools[name].description
        assert "from_email" in tools[name].input_schema["properties"]


def test_plugin_has_no_cached_account_state(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert set(vars(plugin)) == {"ctx"}


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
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
    http = _install(monkeypatch, example, response=FakeResponse(status_code, {}))
    assert plugin.connect().status is expected
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/users/me"
    assert call["headers"]["Authorization"] == f"Token token={TOKEN}"
    assert 0 < call["timeout"] < 60


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (403, Status.AUTH_EXPIRED),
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
    _install(monkeypatch, example, response=FakeResponse(status_code, {}))
    assert plugin.ping() is expected


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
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


def test_whoami_returns_current_user_without_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {"user": {"id": "PUSER1", "name": "Ops User", "email": FROM_EMAIL}},
        ),
    )
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["id"] == "PUSER1"
    assert result.result["name"] == "Ops User"
    assert result.result["email"] == FROM_EMAIL
    assert result.result["mode"] == "api_key"
    assert result.result["credential_present"] is True
    assert result.result["base_url"] == API_BASE
    assert TOKEN not in json.dumps(result.result)
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/users/me"
    assert call["headers"]["Authorization"] == f"Token token={TOKEN}"


def test_whoami_without_key_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


def test_whoami_malformed_body_is_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"not_user": {}}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_list_incidents_defaults_and_result_shape(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"incidents": [{"id": "PINC1"}], "more": True, "offset": 0, "limit": 25}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_incidents", {})
    assert result.ok is True
    assert result.result == {
        "incidents": [{"id": "PINC1"}],
        "count": 1,
        "more": True,
        "offset": 0,
    }
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/incidents"
    assert call["params"] == {"limit": 25, "offset": 0}


def test_list_incidents_forwards_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"incidents": [{"id": "PINC1"}], "more": False, "offset": 5}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "list_incidents",
        {
            "statuses": ["triggered", "acknowledged"],
            "urgencies": ["high"],
            "service_ids": ["PSVC1"],
            "team_ids": ["PTEAM1"],
            "since": "2024-01-01T00:00:00Z",
            "until": "2024-01-02T00:00:00Z",
            "limit": 10,
            "offset": 5,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["more"] is False
    assert result.result["offset"] == 5
    params = http.calls[0]["params"]
    assert params == {
        "limit": 10,
        "offset": 5,
        "statuses[]": ["triggered", "acknowledged"],
        "urgencies[]": ["high"],
        "service_ids[]": ["PSVC1"],
        "team_ids[]": ["PTEAM1"],
        "since": "2024-01-01T00:00:00Z",
        "until": "2024-01-02T00:00:00Z",
    }


def test_list_incidents_clamps_limit_and_offset(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"incidents": [], "more": False, "offset": 0}),
    )
    result = plugin.invoke_tool(
        "list_incidents", {"limit": 1000, "offset": 5_000_000}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["offset"] == 0
    assert http.calls[0]["params"]["limit"] == example.MAX_LIMIT
    assert http.calls[0]["params"]["offset"] == example.MAX_OFFSET


def test_list_incidents_malformed_body_is_retryable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"incidents": "nope"}))
    result = plugin.invoke_tool("list_incidents", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_get_incident_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"incident": {"id": "PINC_1", "status": "triggered"}}),
    )
    result = plugin.invoke_tool("get_incident", {"incident_id": "PINC_1"})
    assert result.ok is True
    assert result.result == {"incident": {"id": "PINC_1", "status": "triggered"}}
    assert http.calls[0]["url"] == f"{API_BASE}/incidents/PINC_1"
    assert http.calls[0]["method"] == "GET"


def test_get_incident_missing_entity_is_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"other": {}}))
    result = plugin.invoke_tool("get_incident", {"incident_id": "PINC1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_create_incident_with_explicit_from_email(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(201, {"incident": {"id": "PINC2", "status": "triggered"}}),
    )
    result = plugin.invoke_tool(
        "create_incident",
        {
            "title": "Database outage",
            "service_id": "PSVC1",
            "urgency": "high",
            "priority_id": "PPRI1",
            "details": "Primary DB is down.",
            "from_email": "explicit@example.com",
        },
    )
    assert result.ok is True
    assert result.result == {
        "incident": {"id": "PINC2", "status": "triggered"}
    }
    assert len(http.calls) == 1
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/incidents"
    assert call["headers"]["Authorization"] == f"Token token={TOKEN}"
    assert call["headers"]["From"] == "explicit@example.com"
    assert call["json"] == {
        "incident": {
            "type": "incident",
            "title": "Database outage",
            "service": {"id": "PSVC1", "type": "service_reference"},
            "urgency": "high",
            "priority": {"id": "PPRI1", "type": "priority_reference"},
            "body": {"type": "incident_body", "details": "Primary DB is down."},
        }
    }


def test_create_incident_fetches_from_email_when_omitted(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        responses=[
            _user_response(),
            FakeResponse(201, {"incident": {"id": "PINC3"}}),
        ],
    )
    result = plugin.invoke_tool(
        "create_incident", {"title": "Disk full", "service_id": "PSVC1"}
    )
    assert result.ok is True
    assert result.result == {"incident": {"id": "PINC3"}}
    assert len(http.calls) == 2
    lookup, create = http.calls
    assert lookup["method"] == "GET"
    assert lookup["url"] == f"{API_BASE}/users/me"
    assert "From" not in lookup["headers"]
    assert create["method"] == "POST"
    assert create["url"] == f"{API_BASE}/incidents"
    assert create["headers"]["From"] == FROM_EMAIL
    assert create["json"]["incident"]["title"] == "Disk full"


def test_create_incident_does_not_cache_from_email(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        responses=[
            _user_response(),
            FakeResponse(201, {"incident": {"id": "PINC4"}}),
            _user_response(),
            FakeResponse(201, {"incident": {"id": "PINC5"}}),
        ],
    )
    first = plugin.invoke_tool(
        "create_incident", {"title": "First", "service_id": "PSVC1"}
    )
    second = plugin.invoke_tool(
        "create_incident", {"title": "Second", "service_id": "PSVC1"}
    )
    assert first.ok is True
    assert second.ok is True
    assert len(http.calls) == 4
    assert http.calls[0]["url"] == f"{API_BASE}/users/me"
    assert http.calls[2]["url"] == f"{API_BASE}/users/me"
    assert http.calls[1]["headers"]["From"] == FROM_EMAIL
    assert http.calls[3]["headers"]["From"] == FROM_EMAIL
    assert storage.values == {}


def test_update_incident_sends_all_fields_and_from_header(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"incident": {"id": "PINC1", "status": "acknowledged"}}),
    )
    result = plugin.invoke_tool(
        "update_incident",
        {
            "incident_id": "PINC1",
            "title": "Updated title",
            "status": "acknowledged",
            "urgency": "low",
            "priority_id": "PPRI2",
            "details": "Updated details",
            "from_email": FROM_EMAIL,
        },
    )
    assert result.ok is True
    assert result.result == {
        "incident": {"id": "PINC1", "status": "acknowledged"}
    }
    assert len(http.calls) == 1
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_BASE}/incidents/PINC1"
    assert call["headers"]["From"] == FROM_EMAIL
    assert call["json"] == {
        "incident": {
            "type": "incident_reference",
            "title": "Updated title",
            "status": "acknowledged",
            "urgency": "low",
            "priority": {"id": "PPRI2", "type": "priority_reference"},
            "body": {"type": "incident_body", "details": "Updated details"},
        }
    }


def test_update_incident_requires_a_field(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("update_incident", {"incident_id": "PINC1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_acknowledge_incident_uses_put_incident_reference(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"incident": {"id": "PINC1", "status": "acknowledged"}}),
    )
    result = plugin.invoke_tool(
        "acknowledge_incident",
        {"incident_id": "PINC1", "from_email": FROM_EMAIL},
    )
    assert result.ok is True
    assert result.result == {
        "incident": {"id": "PINC1", "status": "acknowledged"}
    }
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_BASE}/incidents/PINC1"
    assert call["headers"]["From"] == FROM_EMAIL
    assert call["json"] == {
        "incident": {"type": "incident_reference", "status": "acknowledged"}
    }


def test_resolve_incident_fetches_from_email_when_omitted(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        responses=[
            _user_response(),
            FakeResponse(200, {"incident": {"id": "PINC1", "status": "resolved"}}),
        ],
    )
    result = plugin.invoke_tool("resolve_incident", {"incident_id": "PINC1"})
    assert result.ok is True
    assert result.result == {"incident": {"id": "PINC1", "status": "resolved"}}
    assert len(http.calls) == 2
    assert http.calls[0]["url"] == f"{API_BASE}/users/me"
    call = http.calls[1]
    assert call["method"] == "PUT"
    assert call["headers"]["From"] == FROM_EMAIL
    assert call["json"] == {
        "incident": {"type": "incident_reference", "status": "resolved"}
    }


def test_list_services_and_get_service(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        responses=[
            FakeResponse(
                200, {"services": [{"id": "PSVC1"}], "more": False, "offset": 0}
            ),
            FakeResponse(200, {"service": {"id": "PSVC1"}}),
        ],
    )
    listed = plugin.invoke_tool("list_services", {"limit": 5, "offset": 2})
    assert listed.ok is True
    assert listed.result is not None
    assert listed.result["services"] == [{"id": "PSVC1"}]
    assert http.calls[0]["url"] == f"{API_BASE}/services"
    assert http.calls[0]["params"] == {"limit": 5, "offset": 2}
    fetched = plugin.invoke_tool("get_service", {"service_id": "PSVC1"})
    assert fetched.result == {"service": {"id": "PSVC1"}}
    assert http.calls[1]["url"] == f"{API_BASE}/services/PSVC1"


def test_list_users_and_get_user(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        responses=[
            FakeResponse(200, {"users": [{"id": "PUSER1"}], "more": False, "offset": 0}),
            FakeResponse(200, {"user": {"id": "PUSER1"}}),
        ],
    )
    listed = plugin.invoke_tool("list_users", {})
    assert listed.result is not None
    assert listed.result["users"] == [{"id": "PUSER1"}]
    assert http.calls[0]["url"] == f"{API_BASE}/users"
    fetched = plugin.invoke_tool("get_user", {"user_id": "PUSER1"})
    assert fetched.result == {"user": {"id": "PUSER1"}}
    assert http.calls[1]["url"] == f"{API_BASE}/users/PUSER1"


def test_list_schedules_and_get_schedule(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        responses=[
            FakeResponse(
                200, {"schedules": [{"id": "PSCH1"}], "more": False, "offset": 0}
            ),
            FakeResponse(200, {"schedule": {"id": "PSCH1"}}),
        ],
    )
    listed = plugin.invoke_tool("list_schedules", {})
    assert listed.result is not None
    assert listed.result["schedules"] == [{"id": "PSCH1"}]
    assert http.calls[0]["url"] == f"{API_BASE}/schedules"
    fetched = plugin.invoke_tool("get_schedule", {"schedule_id": "PSCH1"})
    assert fetched.result == {"schedule": {"id": "PSCH1"}}
    assert http.calls[1]["url"] == f"{API_BASE}/schedules/PSCH1"


def test_list_oncalls_forwards_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, {"oncalls": [{"user": {"id": "PUSER1"}}], "more": True, "offset": 10}
        ),
    )
    result = plugin.invoke_tool(
        "list_oncalls",
        {
            "schedule_ids": ["PSCH1"],
            "escalation_policy_ids": ["PEP1"],
            "since": "2024-01-01T00:00:00Z",
            "until": "2024-01-02T00:00:00Z",
            "earliest": True,
            "limit": 10,
            "offset": 10,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["oncalls"] == [{"user": {"id": "PUSER1"}}]
    assert result.result["more"] is True
    assert result.result["offset"] == 10
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/oncalls"
    assert call["params"] == {
        "limit": 10,
        "offset": 10,
        "schedule_ids[]": ["PSCH1"],
        "escalation_policy_ids[]": ["PEP1"],
        "since": "2024-01-01T00:00:00Z",
        "until": "2024-01-02T00:00:00Z",
        "earliest": "true",
    }


def test_list_oncalls_earliest_false(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"oncalls": [], "more": False, "offset": 0}),
    )
    plugin.invoke_tool("list_oncalls", {"earliest": False})
    assert http.calls[0]["params"]["earliest"] == "false"


def test_list_escalation_policies_and_teams(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        responses=[
            FakeResponse(
                200,
                {
                    "escalation_policies": [{"id": "PEP1"}],
                    "more": False,
                    "offset": 0,
                },
            ),
            FakeResponse(200, {"teams": [{"id": "PTEAM1"}], "more": False, "offset": 0}),
        ],
    )
    policies = plugin.invoke_tool("list_escalation_policies", {})
    assert policies.result is not None
    assert policies.result["escalation_policies"] == [{"id": "PEP1"}]
    assert http.calls[0]["url"] == f"{API_BASE}/escalation_policies"
    teams = plugin.invoke_tool("list_teams", {})
    assert teams.result is not None
    assert teams.result["teams"] == [{"id": "PTEAM1"}]
    assert http.calls[1]["url"] == f"{API_BASE}/teams"


# ---------------------------------------------------------------------------
# From header failure branches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_email",
    ["not-an-email", "a@b", "", "   ", "a@b.com\r\nX-Injected: 1", "a b@example.com"],
)
def test_invalid_from_email_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_email: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(201, {"incident": {}}))
    result = plugin.invoke_tool(
        "create_incident",
        {"title": "Outage", "service_id": "PSVC1", "from_email": bad_email},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_from_lookup_without_email_fails_clearly_and_skips_write(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"user": {"id": "PUSER1"}}),
    )
    result = plugin.invoke_tool(
        "create_incident", {"title": "Outage", "service_id": "PSVC1"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert result.error.retryable is False
    assert "from_email" in result.error.message
    assert len(http.calls) == 1
    assert http.calls[0]["url"] == f"{API_BASE}/users/me"


def test_from_lookup_permission_denied_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(403, {}))
    result = plugin.invoke_tool(
        "acknowledge_incident", {"incident_id": "PINC1"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert result.error.retryable is False
    assert "from_email" in result.error.message
    assert TOKEN not in result.error.message
    assert len(http.calls) == 1


def test_from_lookup_malformed_body_is_retryable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, json_raises=True)
    )
    result = plugin.invoke_tool("resolve_incident", {"incident_id": "PINC1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True
    assert len(http.calls) == 1


def test_from_lookup_network_error_is_retryable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("update_incident", {"incident_id": "PINC1", "title": "x"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True
    assert len(http.calls) == 1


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
    _install(monkeypatch, example, response=FakeResponse(status_code, {"error": "upstream"}))
    result = plugin.invoke_tool("get_incident", {"incident_id": "PINC1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    assert TOKEN not in result.error.message


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("list_services", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_connection_error_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.ConnectionError("down"))
    result = plugin.invoke_tool("list_services", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("get_incident", {"incident_id": "PINC1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_tool_without_key_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("list_services", {})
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
    result = plugin.invoke_tool("get_incident", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_id", ["../etc", "a/b", "a b", "a#b", "", "   ", "-bad"])
def test_incident_id_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_incident", {"incident_id": bad_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_limit", [0, -1, True, "10", 1.5])
def test_list_limit_rejects_invalid_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_limit: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("list_services", {"limit": bad_limit})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_offset", [-1, True, "0", 1.5])
def test_list_offset_rejects_invalid_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_offset: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("list_services", {"offset": bad_offset})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_args",
    [
        {"statuses": ["bogus"]},
        {"statuses": "triggered"},
        {"urgencies": ["medium"]},
        {"service_ids": ["../etc"]},
        {"team_ids": "PTEAM1"},
        {"since": "2024-01-01\nInjected: 1"},
        {"until": "x" * 65},
    ],
)
def test_list_incidents_rejects_bad_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_args: dict[str, Any]
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("list_incidents", bad_args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_args",
    [
        {"earliest": "yes"},
        {"schedule_ids": ["../etc"]},
        {"escalation_policy_ids": "PEP1"},
        {"since": "bad\nvalue"},
    ],
)
def test_list_oncalls_rejects_bad_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_args: dict[str, Any]
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("list_oncalls", bad_args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_args",
    [
        {"title": "x", "service_id": "bad/id"},
        {"title": "", "service_id": "PSVC1"},
        {"title": "x", "service_id": "PSVC1", "urgency": "medium"},
        {"title": "x", "service_id": "PSVC1", "priority_id": "../p"},
    ],
)
def test_create_incident_rejects_bad_fields_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_args: dict[str, Any]
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(201, {"incident": {}}))
    result = plugin.invoke_tool("create_incident", bad_args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_incident_rejects_bad_status_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "update_incident", {"incident_id": "PINC1", "status": "closed"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Schema boundary validation
# ---------------------------------------------------------------------------


def test_schema_boundaries(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    get_schema = _schema_for(plugin, "get_incident")
    validator = Draft202012Validator(get_schema)
    assert not validator.is_valid({})
    assert not validator.is_valid({"incident_id": 123})
    assert not validator.is_valid({"incident_id": "PINC1", "extra": True})
    assert validator.is_valid({"incident_id": "PINC1"})

    list_schema = _schema_for(plugin, "list_incidents")
    list_validator = Draft202012Validator(list_schema)
    assert not list_validator.is_valid({"limit": 0})
    assert not list_validator.is_valid({"limit": 101})
    assert not list_validator.is_valid({"offset": -1})
    assert not list_validator.is_valid({"statuses": ["bogus"]})
    assert not list_validator.is_valid({"urgencies": ["medium"]})
    assert not list_validator.is_valid({"extra": "nope"})
    assert list_validator.is_valid(
        {
            "statuses": ["triggered"],
            "urgencies": ["high"],
            "limit": 100,
            "offset": 0,
        }
    )

    create_schema = _schema_for(plugin, "create_incident")
    create_validator = Draft202012Validator(create_schema)
    assert not create_validator.is_valid({"title": "Outage"})
    assert not create_validator.is_valid({"title": "Outage", "service_id": "PSVC1", "x": 1})
    assert not create_validator.is_valid(
        {"title": "Outage", "service_id": "PSVC1", "from_email": "not-an-email"}
    )
    assert create_validator.is_valid(
        {
            "title": "Outage",
            "service_id": "PSVC1",
            "from_email": "ops@example.com",
        }
    )

    update_schema = _schema_for(plugin, "update_incident")
    update_validator = Draft202012Validator(update_schema)
    assert not update_validator.is_valid({})
    assert not update_validator.is_valid({"incident_id": "PINC1", "status": "closed"})
    assert update_validator.is_valid({"incident_id": "PINC1", "status": "resolved"})

    oncalls_schema = _schema_for(plugin, "list_oncalls")
    oncalls_validator = Draft202012Validator(oncalls_schema)
    assert not oncalls_validator.is_valid({"earliest": "true"})
    assert not oncalls_validator.is_valid({"schedule_ids": ["../etc"]})
    assert oncalls_validator.is_valid({"earliest": True, "schedule_ids": ["PSCH1"]})


# ---------------------------------------------------------------------------
# Environment, timeout, leakage, and output bounds
# ---------------------------------------------------------------------------


def test_base_url_env_override_is_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    monkeypatch.setenv(BASE_URL_ENV, "https://pagerduty.internal")
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"services": [], "more": False, "offset": 0}),
    )
    plugin.invoke_tool("list_services", {})
    assert http.calls[0]["url"] == "https://pagerduty.internal/services"


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        responses=[
            FakeResponse(200, {"user": {"id": "PUSER1", "email": FROM_EMAIL}}),
            FakeResponse(200, {"user": {"id": "PUSER1", "email": FROM_EMAIL}}),
            FakeResponse(200, {"services": [], "more": False, "offset": 0}),
            _user_response(),
            FakeResponse(201, {"incident": {"id": "PINC1"}}),
        ],
    )
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("list_services", {})
    plugin.invoke_tool("create_incident", {"title": "Outage", "service_id": "PSVC1"})
    assert len(http.calls) == 5
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60


def test_no_token_material_in_results_logs_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        responses=[
            FakeResponse(
                200,
                {"user": {"id": "PUSER1", "name": "Ops User", "email": FROM_EMAIL}},
            ),
            FakeResponse(
                200, {"incidents": [{"id": "PINC1"}], "more": False, "offset": 0}
            ),
            FakeResponse(200, {"incident": {"id": "PINC1"}}),
            FakeResponse(201, {"incident": {"id": "PINC2"}}),
        ],
    )
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_incidents", {}),
        plugin.invoke_tool("get_incident", {"incident_id": "PINC1"}),
        plugin.invoke_tool(
            "create_incident",
            {"title": "Outage", "service_id": "PSVC1", "from_email": FROM_EMAIL},
        ),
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


def test_output_is_bounded(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    huge = {"incidents": [{"id": "PINC1", "details": "x" * 200_000}], "more": False}
    _install(monkeypatch, example, response=FakeResponse(200, huge))
    result = plugin.invoke_tool("list_incidents", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["truncated"] is True
    assert len(result.result["preview"]) <= example.MAX_OUTPUT_CHARS
    assert TOKEN not in json.dumps(result.result)
