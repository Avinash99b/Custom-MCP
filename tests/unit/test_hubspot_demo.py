"""Unit tests for the ``hubspot`` connector plugin.

The example module is imported directly from ``plugin_examples/hubspot`` and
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "hubspot"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_HUBSPOT_BASE_URL"
API_BASE = "https://hubspot.test"
TOKEN = "pat-na1-test-1234567890abcdef"

OBJECT_CASES = [
    ("contacts", "contact", "contacts", "contact_id", "contact"),
    ("companies", "company", "companies", "company_id", "company"),
    ("deals", "deal", "deals", "deal_id", "deal"),
]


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


class SequenceRequest:
    """A monkeypatched ``_request`` that returns queued responses in order."""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = list(responses)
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
        return self.responses.pop(0)


@pytest.fixture(scope="module")
def example() -> Any:
    """Import the example plugin module directly from its source file."""
    spec = importlib.util.spec_from_file_location("hubspot_plugin_under_test", PLUGIN_PATH)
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
        slug="hubspot",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/hubspot/oauth/callback",
    )
    return module.HubSpotPlugin(ctx), storage, secrets, logs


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


def _paging(after: str) -> dict[str, Any]:
    return {
        "next": {
            "after": after,
            "link": f"{API_BASE}/crm/v3/objects/contacts?after={after}",
        }
    }


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "hubspot"
    assert parsed["display_name"] == "HubSpot"
    assert parsed["entry"] == "plugin:HubSpotPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "hubspot"
    assert manifest.display_name == "HubSpot"
    assert manifest.entry_class == "HubSpotPlugin"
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
    assert len(names) == 19
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert {
        "whoami",
        "list_contacts",
        "get_contact",
        "create_contact",
        "update_contact",
        "delete_contact",
        "search_contacts",
        "list_companies",
        "get_company",
        "create_company",
        "update_company",
        "delete_company",
        "list_deals",
        "get_deal",
        "create_deal",
        "update_deal",
        "delete_deal",
        "list_pipelines",
        "list_owners",
    } == set(names)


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
        for prop_name, prop in schema["properties"].items():
            assert prop is not second[name]["properties"][prop_name]


def test_every_required_name_exists_in_properties(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    for tool in plugin.list_tools():
        for required in tool.input_schema.get("required", []):
            assert required in tool.input_schema["properties"]


def test_delete_tools_are_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in ("delete_contact", "delete_company", "delete_deal"):
        assert "DESTRUCTIVE" in tools[name].description.upper()
        assert "cannot be undone" in tools[name].description.lower()


def test_side_effect_tools_are_described_as_side_effects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in (
        "create_contact",
        "update_contact",
        "create_company",
        "update_company",
        "create_deal",
        "update_deal",
    ):
        assert "side effect" in tools[name].description.lower()


def test_plugin_has_no_account_state_on_self(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert set(vars(plugin)) == {"ctx"}


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.connect()
    assert result.status is Status.NOT_CONNECTED
    assert http.calls == []


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (403, Status.AUTH_EXPIRED),
        (404, Status.ERROR),
        (429, Status.ERROR),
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
    assert call["url"] == f"{API_BASE}/crm/v3/objects/contacts"
    assert call["params"] == {"limit": 1}
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert call["timeout"] == example.PROBE_TIMEOUT
    assert 0 < call["timeout"] < 60


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (403, Status.AUTH_EXPIRED),
        (500, Status.ERROR),
    ],
)
def test_ping_status_matrix(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    expected: Status,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(status_code, {}))
    assert plugin.ping() is expected
    assert http.calls[0]["timeout"] == example.PROBE_TIMEOUT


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


@pytest.mark.parametrize("bad_token", ["", "   ", "bad\r\nInjected: 1", "bad\nToken"])
def test_invalid_token_is_rejected_without_network(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_token: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=bad_token)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    assert plugin.connect().status is Status.NOT_CONNECTED
    assert plugin.ping() is Status.NOT_CONNECTED
    failure = plugin.invoke_tool("list_contacts", {})
    assert failure.ok is False
    assert failure.error is not None
    assert failure.error.code == "auth_expired"
    assert http.calls == []


# ---------------------------------------------------------------------------
# whoami
# ---------------------------------------------------------------------------


def test_whoami_reports_presence_and_probe_without_token_value(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result == {
        "credential_present": True,
        "connected": True,
        "base_url": API_BASE,
    }
    assert set(result.result) == {"credential_present", "connected", "base_url"}
    assert TOKEN not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/crm/v3/objects/contacts"
    assert http.calls[0]["params"] == {"limit": 1}
    assert http.calls[0]["timeout"] == example.PROBE_TIMEOUT


def test_whoami_rejected_token_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(401, {"message": TOKEN}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result == {
        "credential_present": True,
        "connected": False,
        "base_url": API_BASE,
    }
    assert TOKEN not in json.dumps(result.result)


def test_whoami_without_key_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result == {
        "credential_present": False,
        "connected": False,
        "base_url": API_BASE,
    }
    assert http.calls == []


# ---------------------------------------------------------------------------
# Object CRUD success cases
# ---------------------------------------------------------------------------


def _object_payload() -> dict[str, Any]:
    return {
        "id": "123",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "archived": False,
        "properties": {"email": "a@example.com", "firstname": "Ada"},
        "url": "https://app.hubspot.com/contacts/123",
        "associations": {"companies": {"results": []}},
    }


def _curated_expected() -> dict[str, Any]:
    return {
        "id": "123",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "archived": False,
        "properties": {"email": "a@example.com", "firstname": "Ada"},
    }


@pytest.mark.parametrize(
    ("object_type", "singular", "list_key", "id_key", "result_key"), OBJECT_CASES
)
def test_list_objects_success_and_curation(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    object_type: str,
    singular: str,
    list_key: str,
    id_key: str,
    result_key: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"results": [_object_payload(), "not-a-dict"], "paging": _paging("abc")}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(f"list_{object_type}", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result[list_key] == [_curated_expected()]
    assert result.result["count"] == 1
    assert result.result["limit"] == example.DEFAULT_LIMIT
    assert result.result["next_after"] == "abc"
    assert "url" not in json.dumps(result.result)
    assert f"{API_BASE}/crm/v3/objects/contacts?after=abc" not in json.dumps(result.result)
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/crm/v3/objects/{object_type}"
    assert call["params"] == {"limit": example.DEFAULT_LIMIT}
    assert call["timeout"] == example.HTTP_TIMEOUT


@pytest.mark.parametrize(
    ("object_type", "singular", "list_key", "id_key", "result_key"), OBJECT_CASES
)
def test_list_objects_forwards_filters(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    object_type: str,
    singular: str,
    list_key: str,
    id_key: str,
    result_key: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"results": [], "paging": {"next": {"after": "n"}}}),
    )
    result = plugin.invoke_tool(
        f"list_{object_type}",
        {
            "limit": 1000,
            "after": "cursor-1",
            "properties": ["email", "firstname"],
            "archived": True,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["limit"] == example.MAX_LIMIT
    assert result.result["next_after"] == "n"
    call = http.calls[0]
    assert call["params"] == {
        "limit": example.MAX_LIMIT,
        "after": "cursor-1",
        "properties": "email,firstname",
        "archived": "true",
    }


@pytest.mark.parametrize(
    ("object_type", "singular", "list_key", "id_key", "result_key"), OBJECT_CASES
)
def test_get_object_success(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    object_type: str,
    singular: str,
    list_key: str,
    id_key: str,
    result_key: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _object_payload()))
    result = plugin.invoke_tool(f"get_{singular}", {id_key: "123"})
    assert result.ok is True
    assert result.result == {result_key: _curated_expected()}
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/crm/v3/objects/{object_type}/123"
    assert call["params"] is None


@pytest.mark.parametrize(
    ("object_type", "singular", "list_key", "id_key", "result_key"), OBJECT_CASES
)
def test_get_object_forwards_properties_and_archived(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    object_type: str,
    singular: str,
    list_key: str,
    id_key: str,
    result_key: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _object_payload()))
    result = plugin.invoke_tool(
        f"get_{singular}",
        {id_key: "123", "properties": ["email"], "archived": True},
    )
    assert result.ok is True
    assert http.calls[0]["params"] == {"properties": "email", "archived": "true"}


@pytest.mark.parametrize(
    ("object_type", "singular", "list_key", "id_key", "result_key"), OBJECT_CASES
)
def test_create_object_success(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    object_type: str,
    singular: str,
    list_key: str,
    id_key: str,
    result_key: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(201, _object_payload())
    )
    result = plugin.invoke_tool(
        f"create_{singular}",
        {"properties": {"email": "a@example.com", "count": 3}},
    )
    assert result.ok is True
    assert result.result == {result_key: _curated_expected()}
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/crm/v3/objects/{object_type}"
    assert call["json"] == {"properties": {"email": "a@example.com", "count": 3}}
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    ("object_type", "singular", "list_key", "id_key", "result_key"), OBJECT_CASES
)
def test_update_object_success(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    object_type: str,
    singular: str,
    list_key: str,
    id_key: str,
    result_key: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _object_payload()))
    result = plugin.invoke_tool(
        f"update_{singular}",
        {id_key: "123", "properties": {"firstname": "Grace"}},
    )
    assert result.ok is True
    assert result.result == {result_key: _curated_expected()}
    call = http.calls[0]
    assert call["method"] == "PATCH"
    assert call["url"] == f"{API_BASE}/crm/v3/objects/{object_type}/123"
    assert call["json"] == {"properties": {"firstname": "Grace"}}


@pytest.mark.parametrize(
    ("object_type", "singular", "list_key", "id_key", "result_key"), OBJECT_CASES
)
def test_delete_object_handles_204_without_json(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    object_type: str,
    singular: str,
    list_key: str,
    id_key: str,
    result_key: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(204, None, json_raises=True),
    )
    result = plugin.invoke_tool(f"delete_{singular}", {id_key: "123"})
    assert result.ok is True
    assert result.result == {"deleted": True, "id": "123"}
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/crm/v3/objects/{object_type}/123"
    assert call["timeout"] == example.HTTP_TIMEOUT


# ---------------------------------------------------------------------------
# Search, pipelines, owners
# ---------------------------------------------------------------------------


def test_search_contacts_builds_body_and_curates(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "results": [_object_payload()],
        "paging": _paging("next-search-cursor"),
        "total": 1,
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "search_contacts",
        {
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": "email",
                            "operator": "EQ",
                            "value": "a@example.com",
                        },
                        {
                            "propertyName": "lifecyclestage",
                            "operator": "IN",
                            "values": ["lead", "customer"],
                        },
                    ]
                }
            ],
            "sorts": [{"propertyName": "createdate", "direction": "DESCENDING"}],
            "properties": ["email", "firstname"],
            "limit": 50,
            "after": "cursor-0",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["results"] == [_curated_expected()]
    assert result.result["count"] == 1
    assert result.result["limit"] == 50
    assert result.result["next_after"] == "next-search-cursor"
    serialized = json.dumps(result.result)
    assert "paging" not in serialized
    assert f"{API_BASE}/crm/v3/objects/contacts?after=next-search-cursor" not in serialized
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/crm/v3/objects/contacts/search"
    assert call["json"] == {
        "limit": 50,
        "filterGroups": [
            {
                "filters": [
                    {
                        "propertyName": "email",
                        "operator": "EQ",
                        "value": "a@example.com",
                    },
                    {
                        "propertyName": "lifecyclestage",
                        "operator": "IN",
                        "values": ["lead", "customer"],
                    },
                ]
            }
        ],
        "sorts": [{"propertyName": "createdate", "direction": "DESCENDING"}],
        "properties": ["email", "firstname"],
        "after": "cursor-0",
    }


def test_search_contacts_defaults(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("search_contacts", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["results"] == []
    assert result.result["next_after"] is None
    assert http.calls[0]["json"] == {"limit": example.DEFAULT_LIMIT}


def test_search_contacts_handles_missing_paging(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("search_contacts", {})
    assert result.result is not None
    assert result.result["next_after"] is None


def test_list_pipelines_returns_curated_pipelines_and_stages(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "results": [
            {
                "id": "default",
                "label": "Sales Pipeline",
                "displayOrder": 0,
                "archived": False,
                "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-02T00:00:00Z",
                "unexpected": "strip-me",
                "stages": [
                    {
                        "id": "appointmentscheduled",
                        "label": "Appointment Scheduled",
                        "displayOrder": 0,
                        "archived": False,
                        "metadata": {"probability": "0.2", "isClosed": "false"},
                        "unexpected": {"nested": True},
                    },
                    "not-a-stage",
                ],
            },
            "not-a-pipeline",
        ]
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_pipelines", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    pipeline = result.result["pipelines"][0]
    assert pipeline["id"] == "default"
    assert pipeline["label"] == "Sales Pipeline"
    assert pipeline["stages"][0]["id"] == "appointmentscheduled"
    assert pipeline["stages"][0]["metadata"] == {
        "probability": "0.2",
        "isClosed": "false",
    }
    serialized = json.dumps(result.result)
    assert "strip-me" not in serialized
    assert "unexpected" not in serialized
    assert http.calls[0]["url"] == f"{API_BASE}/crm/v3/pipelines/deals"
    assert http.calls[0]["method"] == "GET"


def test_list_owners_defaults_and_curates(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "results": [
            {
                "id": "42",
                "email": "owner@example.com",
                "firstName": "Ada",
                "lastName": "Lovelace",
                "userId": 7,
                "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-02T00:00:00Z",
                "archived": False,
                "teams": [{"id": "9", "name": "Sales", "primary": True, "extra": "x"}],
                "unexpected": "strip-me",
            }
        ],
        "paging": _paging("owners-next"),
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_owners", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["limit"] == example.DEFAULT_OWNER_LIMIT
    assert result.result["next_after"] == "owners-next"
    owner = result.result["owners"][0]
    assert owner["id"] == "42"
    assert owner["email"] == "owner@example.com"
    assert owner["teams"] == [{"id": "9", "name": "Sales", "primary": True}]
    assert "unexpected" not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/crm/v3/owners"
    assert http.calls[0]["params"] == {"limit": example.DEFAULT_OWNER_LIMIT}


def test_list_owners_forwards_limit_and_after(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("list_owners", {"limit": 500, "after": "owner-cursor"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["limit"] == example.MAX_LIMIT
    assert http.calls[0]["params"] == {
        "limit": example.MAX_LIMIT,
        "after": "owner-cursor",
    }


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
        (422, "upstream_error", False),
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
    _install(
        monkeypatch,
        example,
        response=FakeResponse(status_code, {"message": f"raw body {TOKEN}", "detail": "x"}),
    )
    result = plugin.invoke_tool("list_contacts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    assert TOKEN not in result.error.message
    assert "raw body" not in result.error.message
    assert "detail" not in result.error.message


@pytest.mark.parametrize(
    "exc", [requests.Timeout("slow"), requests.ConnectionError("down")]
)
def test_network_error_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=exc)
    result = plugin.invoke_tool("list_contacts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True
    assert TOKEN not in result.error.message


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_contacts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_write_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(204, None, json_raises=True),
    )
    result = plugin.invoke_tool("create_contact", {"properties": {"email": "a@b.com"}})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(
    "payload",
    [
        {"results": "not-a-list"},
        {"other": []},
        [1, 2, 3],
    ],
)
def test_malformed_list_body_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch, payload: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_contacts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_malformed_pipelines_body_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"results": "bad"}))
    result = plugin.invoke_tool("list_pipelines", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_malformed_get_body_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, [1, 2]))
    result = plugin.invoke_tool("get_contact", {"contact_id": "123"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_tool_without_key_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("list_contacts", {})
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


def test_non_object_args_returns_invalid_arguments(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("list_contacts", ["not", "an", "object"])
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Defensive argument validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_contact", {}),
        ("update_contact", {"properties": {"email": "a@b.com"}}),
        ("delete_contact", {}),
        ("get_company", {}),
        ("update_company", {"properties": {"name": "Acme"}}),
        ("delete_company", {}),
        ("get_deal", {}),
        ("update_deal", {"properties": {"dealname": "Big"}}),
        ("delete_deal", {}),
    ],
)
def test_missing_id_is_invalid_and_makes_no_request(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(tool, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    ("tool", "id_key"),
    [
        ("get_contact", "contact_id"),
        ("update_contact", "contact_id"),
        ("delete_contact", "contact_id"),
        ("get_company", "company_id"),
        ("delete_company", "company_id"),
        ("get_deal", "deal_id"),
        ("delete_deal", "deal_id"),
        ("get_contact", "contact_id"),
    ],
)
@pytest.mark.parametrize("bad_id", ["abc", "-1", "1/2", "1 2", "", "1" * 33, "12\n3"])
def test_object_ids_must_be_numeric(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    id_key: str,
    bad_id: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    args: dict[str, Any] = {id_key: bad_id}
    if tool.startswith("update_"):
        args["properties"] = {"email": "a@b.com"}
    result = plugin.invoke_tool(tool, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_limit", [0, -1, True, "20", 1.5])
def test_limit_rejects_invalid_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_limit: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("list_contacts", {"limit": bad_limit})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_limit_is_clamped_to_max(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("list_contacts", {"limit": 1000})
    assert result.ok is True
    assert result.result is not None
    assert result.result["limit"] == example.MAX_LIMIT
    assert http.calls[0]["params"]["limit"] == example.MAX_LIMIT


@pytest.mark.parametrize(
    "bad_after",
    [123, "x" * 513, "bad\r\nafter", "bad\nafter", "bad\x00after", ["x"]],
)
def test_after_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_after: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("list_contacts", {"after": bad_after})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_after_accepts_512_characters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    cursor = "a" * 512
    result = plugin.invoke_tool("list_contacts", {"after": cursor})
    assert result.ok is True
    assert http.calls[0]["params"]["after"] == cursor


@pytest.mark.parametrize(
    "bad_properties",
    [
        "email",
        {"email": "a@b.com"},
        [123],
        [""],
        ["   "],
        ["email\r\nX"],
        ["x" * 257],
        ["p" + str(i) for i in range(51)],
    ],
)
def test_properties_list_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_properties: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("list_contacts", {"properties": bad_properties})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_archived", ["true", 1, None])
def test_archived_must_be_boolean(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_archived: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("list_contacts", {"archived": bad_archived})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    ("tool", "base_args"),
    [
        ("create_contact", {}),
        ("create_contact", {"properties": []}),
        ("create_contact", {"properties": {}}),
        ("create_contact", {"properties": "email"}),
        ("create_contact", {"properties": {1: "x"}}),
        ("create_contact", {"properties": {"email\r\n": "x"}}),
        ("create_contact", {"properties": {"email": object()}}),
        ("create_contact", {"properties": {"email": float("nan")}}),
        ("create_contact", {"properties": {"email": "x" * 70000}}),
        ("create_contact", {"properties": {f"p{i}": "x" for i in range(501)}}),
        ("create_contact", {"properties": {"email": {"a": {"b": {"c": {"d": 1}}}}}}),
        ("update_contact", {"contact_id": "123"}),
        ("update_contact", {"contact_id": "123", "properties": {}}),
        ("update_contact", {"contact_id": "123", "properties": []}),
        ("update_contact", {"contact_id": "123", "properties": {"email": object()}}),
        ("create_company", {"properties": {}}),
        ("create_deal", {"properties": {}}),
    ],
)
def test_properties_object_rejects_invalid_values_without_network(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    base_args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(tool, base_args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_properties_object_serialized_size_boundary(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(201, _object_payload())
    )
    # Large but within the 65536-byte serialized limit.
    value = "x" * 60000
    ok = plugin.invoke_tool("create_contact", {"properties": {"notes": value}})
    assert ok.ok is True
    assert http.calls[0]["json"] == {"properties": {"notes": value}}

    too_big = "x" * 66000
    rejected = plugin.invoke_tool("create_contact", {"properties": {"notes": too_big}})
    assert rejected.ok is False
    assert rejected.error is not None
    assert rejected.error.code == "invalid_arguments"
    assert len(http.calls) == 1


def _valid_filter_group() -> dict[str, Any]:
    return {
        "filters": [
            {"propertyName": "email", "operator": "EQ", "value": "a@example.com"}
        ]
    }


@pytest.mark.parametrize(
    "filter_groups",
    [
        "not-a-list",
        [_valid_filter_group() for _ in range(11)],
        ["not-a-dict"],
        [{"filters": [], "extra": 1}],
        [{"filters": []}],
        [{"filters": "not-a-list"}],
        [{"filters": [{"propertyName": "email", "operator": "EQ"}] * 51}],
        [{"filters": ["not-a-dict"]}],
        [{"filters": [{"propertyName": "email", "operator": "EQ", "extra": 1}]}],
        [{"filters": [{"propertyName": "", "operator": "EQ"}]}],
        [{"filters": [{"propertyName": "email\n", "operator": "EQ"}]}],
        [{"filters": [{"propertyName": "email"}]}],
        [{"filters": [{"propertyName": "email", "operator": "eq"}]}],
        [{"filters": [{"propertyName": "email", "operator": "EQ; DROP"}]}],
        [{"filters": [{"propertyName": "email", "operator": "EQ", "value": {"x": 1}}]}],
        [{"filters": [{"propertyName": "email", "operator": "IN", "values": "x"}]}],
        [
            {
                "filters": [
                    {"propertyName": "email", "operator": "IN", "values": ["x"] * 101}
                ]
            }
        ],
    ],
)
def test_search_filter_groups_validation(
    example: Any, monkeypatch: pytest.MonkeyPatch, filter_groups: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("search_contacts", {"filterGroups": filter_groups})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "sorts",
    [
        "not-a-list",
        [{"propertyName": "createdate", "direction": "DESCENDING"}] * 11,
        ["not-a-dict"],
        [{"propertyName": "createdate", "direction": "DESCENDING", "extra": 1}],
        [{"propertyName": "", "direction": "DESCENDING"}],
        [{"propertyName": "createdate\n", "direction": "DESCENDING"}],
        [{"propertyName": "createdate"}],
        [{"propertyName": "createdate", "direction": "SIDEWAYS"}],
        [{"direction": "DESCENDING"}],
    ],
)
def test_search_sorts_validation(
    example: Any, monkeypatch: pytest.MonkeyPatch, sorts: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool("search_contacts", {"sorts": sorts})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_search_rejects_oversized_serialized_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    filters = [
        {"propertyName": f"prop{i}", "operator": "EQ", "value": "x" * 10000}
        for i in range(7)
    ]
    result = plugin.invoke_tool("search_contacts", {"filterGroups": [{"filters": filters}]})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("search_contacts", {"limit": 0}),
        ("search_contacts", {"after": "x" * 513}),
        ("search_contacts", {"properties": ["email"] * 51}),
        ("list_owners", {"limit": 0}),
        ("list_owners", {"after": "x" * 513}),
    ],
)
def test_search_and_owner_boundaries_reject_before_network(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    result = plugin.invoke_tool(tool, args)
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
    monkeypatch.setenv(BASE_URL_ENV, "https://hubspot.internal/")
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    plugin.invoke_tool("list_contacts", {})
    assert http.calls[0]["url"] == "https://hubspot.internal/crm/v3/objects/contacts"


def test_default_base_url_used_when_env_absent(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    monkeypatch.delenv(BASE_URL_ENV, raising=False)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    plugin.invoke_tool("list_contacts", {})
    assert http.calls[0]["url"] == "https://api.hubapi.com/crm/v3/objects/contacts"


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"results": []}))
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("whoami", {})
    plugin.invoke_tool("list_contacts", {})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] <= example.HTTP_TIMEOUT
    assert http.calls[0]["timeout"] == example.PROBE_TIMEOUT
    assert http.calls[-1]["timeout"] == example.HTTP_TIMEOUT
    assert example.PROBE_TIMEOUT < example.HTTP_TIMEOUT


def test_no_token_material_in_results_logs_descriptions_schemas_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    sequence = SequenceRequest(
        [
            FakeResponse(200, {"results": []}),
            FakeResponse(200, {"results": [_object_payload()]}),
            FakeResponse(200, _object_payload()),
            FakeResponse(201, _object_payload()),
            FakeResponse(200, _object_payload()),
            FakeResponse(204, None, json_raises=True),
            FakeResponse(200, {"results": [_object_payload()], "paging": _paging("n")}),
            FakeResponse(200, {"results": []}),
        ]
    )
    monkeypatch.setattr(example, "_request", sequence)
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_contacts", {}),
        plugin.invoke_tool("get_contact", {"contact_id": "123"}),
        plugin.invoke_tool("create_contact", {"properties": {"email": "a@b.com"}}),
        plugin.invoke_tool(
            "update_contact",
            {"contact_id": "123", "properties": {"firstname": "Grace"}},
        ),
        plugin.invoke_tool("delete_contact", {"contact_id": "123"}),
        plugin.invoke_tool("search_contacts", {}),
        plugin.invoke_tool("list_pipelines", {}),
    ]
    serialized = json.dumps(
        [
            {"result": item.result, "error": item.error.message if item.error else None}
            for item in results
        ]
    )
    assert TOKEN not in serialized
    assert TOKEN not in " ".join(message for _, message in logs)
    assert TOKEN not in json.dumps(storage.values)
    assert str(storage.values).count(TOKEN) == 0
    assert str(secrets.values).count(TOKEN) == 1
    tools_blob = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert TOKEN not in tools_blob


def test_upstream_error_body_not_echoed_anywhere(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(500, {"message": f"upstream saw {TOKEN}", "raw": "secret"}),
    )
    result = plugin.invoke_tool("list_contacts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True
    assert TOKEN not in result.error.message
    assert "upstream saw" not in result.error.message
    assert "secret" not in result.error.message
    assert TOKEN not in json.dumps([logs, storage.values])
    assert str(secrets.values).count(TOKEN) == 1
