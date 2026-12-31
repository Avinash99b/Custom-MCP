"""Unit tests for the ``airtable`` connector plugin.

The example module is imported directly from ``plugin_examples/airtable`` and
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "airtable"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"
README_PATH = EXAMPLE_DIR / "README.md"

BASE_URL_ENV = "CUSTOM_MCP_AIRTABLE_BASE_URL"
API_BASE = "https://airtable.test/v0"
TOKEN = "pat_test_1234567890abcdef"

BASE_ID = "appAbCdEfGhIjKlMn"
RECORD_ID = "rec" + "a" * 14
RECORD_ID_2 = "rec" + "b" * 14
TABLE = "Tasks"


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


@pytest.fixture(scope="module")
def example() -> Any:
    """Import the example plugin module directly from its source file."""
    spec = importlib.util.spec_from_file_location("airtable_plugin_under_test", PLUGIN_PATH)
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
        slug="airtable",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/airtable/oauth/callback",
    )
    return module.AirtablePlugin(ctx), storage, secrets, logs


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


def _record(record_id: str = RECORD_ID, fields: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": record_id,
        "createdTime": "2026-01-02T03:04:05.000Z",
        "fields": fields if fields is not None else {"Name": "Task", "Done": False},
    }


# ---------------------------------------------------------------------------
# Manifest and tool surface
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "airtable"
    assert parsed["display_name"] == "Airtable"
    assert parsed["entry"] == "plugin:AirtablePlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "airtable"
    assert manifest.entry_class == "AirtablePlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


def test_auth_methods_is_api_key_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.API_KEY]


def test_tool_names_are_unique_valid_and_complete(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    names = [tool.name for tool in plugin.list_tools()]
    assert len(names) == len(set(names))
    assert len(names) == 11
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert {
        "whoami",
        "list_bases",
        "get_base_schema",
        "list_records",
        "get_record",
        "create_record",
        "create_records",
        "update_record",
        "update_records",
        "delete_record",
        "delete_records",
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


def test_every_required_name_exists_in_properties(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    for tool in plugin.list_tools():
        for required in tool.input_schema.get("required", []):
            assert required in tool.input_schema["properties"]


def test_delete_tools_are_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" in tools["delete_record"].description.upper()
    assert "DESTRUCTIVE" in tools["delete_records"].description.upper()


def test_side_effect_tools_are_described_as_side_effects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in ("create_record", "create_records", "update_record", "update_records"):
        assert "side effect" in tools[name].description.lower()


def test_plugin_caches_no_account_specific_state(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"bases": []}))
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("whoami", {})
    plugin.invoke_tool("list_bases", {})
    assert set(vars(plugin)) == {"ctx"}


def test_schema_boundaries(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    validators = {
        tool.name: Draft202012Validator(tool.input_schema)
        for tool in plugin.list_tools()
    }

    def is_valid(name: str, args: dict[str, Any]) -> bool:
        return bool(validators[name].is_valid(args))

    assert not is_valid("list_records", {})
    assert not is_valid("list_records", {"base_id": 123, "table": TABLE})
    assert not is_valid("list_records", {"base_id": BASE_ID, "table": TABLE, "pageSize": 0})
    assert not is_valid("list_records", {"base_id": BASE_ID, "table": TABLE, "pageSize": 101})
    assert not is_valid(
        "list_records", {"base_id": BASE_ID, "table": TABLE, "extra": True}
    )
    assert not is_valid(
        "create_record", {"base_id": BASE_ID, "table": TABLE, "fields": ["bad"]}
    )
    assert not is_valid(
        "update_record",
        {"base_id": BASE_ID, "table": TABLE, "record_id": RECORD_ID, "fields": {}},
    )
    assert not is_valid(
        "delete_records",
        {"base_id": BASE_ID, "table": TABLE, "record_ids": []},
    )
    assert not is_valid(
        "delete_records",
        {"base_id": BASE_ID, "table": TABLE, "record_ids": [RECORD_ID] * 11},
    )
    assert not is_valid(
        "delete_records",
        {"base_id": BASE_ID, "table": TABLE, "record_ids": ["not-a-record"]},
    )
    assert is_valid("list_records", {"base_id": BASE_ID, "table": TABLE})
    assert is_valid(
        "delete_records",
        {"base_id": BASE_ID, "table": TABLE, "record_ids": [RECORD_ID]},
    )
    for name, validator in validators.items():
        assert not validator.is_valid({"unexpected_property": 1}), name


# ---------------------------------------------------------------------------
# connect() / ping() / whoami
# ---------------------------------------------------------------------------


def test_connect_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"bases": []}))
    result = plugin.connect()
    assert result.status is Status.NOT_CONNECTED
    assert http.calls == []


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (204, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (403, Status.AUTH_EXPIRED),
        (422, Status.ERROR),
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
    http = _install(monkeypatch, example, response=FakeResponse(status_code, {"bases": []}))
    assert plugin.connect().status is expected
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/meta/bases"
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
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
    _install(monkeypatch, example, response=FakeResponse(status_code, {"bases": []}))
    assert plugin.ping() is expected


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"bases": []}))
    assert plugin.ping() is Status.NOT_CONNECTED
    assert http.calls == []


@pytest.mark.parametrize(
    "exc", [requests.Timeout("slow"), requests.ConnectionError("down")]
)
def test_connect_and_ping_network_error_is_error(
    example: Any, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=exc)
    assert plugin.connect().status is Status.ERROR
    assert plugin.ping() is Status.ERROR


def test_whoami_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"bases": []}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["mode"] == "api_key"
    assert result.result["credential_present"] is False
    assert result.result["connected"] is False
    assert result.result["status"] == "not_connected"
    assert result.result["base_url"] == API_BASE
    assert http.calls == []


def test_whoami_probes_with_key_and_never_returns_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"bases": []}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["credential_present"] is True
    assert result.result["connected"] is True
    assert result.result["status"] == "connected"
    assert TOKEN not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/meta/bases"


@pytest.mark.parametrize(
    ("status_code", "status_value"),
    [(401, "auth_expired"), (403, "auth_expired"), (500, "error")],
)
def test_whoami_reports_rejected_token_or_error(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    status_value: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(status_code, {}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["credential_present"] is True
    assert result.result["connected"] is False
    assert result.result["status"] == status_value


def test_whoami_network_error_reports_error(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["connected"] is False
    assert result.result["status"] == "error"


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_list_bases_returns_bases_and_offset(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "bases": [
            {"id": BASE_ID, "name": "My Base", "permissionLevel": "create"}
        ],
        "offset": "itr123",
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_bases", {})
    assert result.ok is True
    assert result.result == {
        "bases": payload["bases"],
        "count": 1,
        "offset": "itr123",
    }
    assert http.calls[0]["url"] == f"{API_BASE}/meta/bases"
    assert http.calls[0]["params"] is None


def test_list_bases_passes_offset(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"bases": []}))
    result = plugin.invoke_tool("list_bases", {"offset": "itr123"})
    assert result.result is not None
    assert result.result["offset"] is None
    assert http.calls[0]["params"] == {"offset": "itr123"}


def test_get_base_schema_path_and_result(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tables = [{"id": "tbl1", "name": "Tasks", "fields": [], "views": []}]
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"tables": tables})
    )
    result = plugin.invoke_tool("get_base_schema", {"base_id": BASE_ID})
    assert result.ok is True
    assert result.result == {"base_id": BASE_ID, "tables": tables, "count": 1}
    assert http.calls[0]["url"] == f"{API_BASE}/meta/bases/{BASE_ID}/tables"


def test_list_records_defaults_and_sanitizes(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    raw = dict(_record())
    raw["extra"] = "dropped"
    payload = {"records": [raw], "offset": "recOffset123"}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_records", {"base_id": BASE_ID, "table": TABLE})
    assert result.ok is True
    assert result.result is not None
    assert result.result["records"] == [_record()]
    assert result.result["count"] == 1
    assert result.result["pageSize"] == example.DEFAULT_PAGE_SIZE
    assert result.result["offset"] == "recOffset123"
    assert http.calls[0]["url"] == f"{API_BASE}/{BASE_ID}/{TABLE}"
    assert http.calls[0]["params"] == {"pageSize": example.DEFAULT_PAGE_SIZE}


def test_list_records_forwards_filters_sort_and_quotes_table(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"records": []})
    )
    result = plugin.invoke_tool(
        "list_records",
        {
            "base_id": BASE_ID,
            "table": "My Table/1",
            "view": "Grid view",
            "filterByFormula": "{Status}='Open'",
            "maxRecords": 25,
            "pageSize": 50,
            "offset": "itrNext",
            "sort_field": "Created",
            "sort_direction": "desc",
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/{BASE_ID}/My%20Table%2F1"
    assert call["params"] == {
        "pageSize": 50,
        "maxRecords": 25,
        "view": "Grid view",
        "filterByFormula": "{Status}='Open'",
        "offset": "itrNext",
        "sort[0][field]": "Created",
        "sort[0][direction]": "desc",
    }


def test_list_records_sort_defaults_to_asc(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    result = plugin.invoke_tool(
        "list_records",
        {"base_id": BASE_ID, "table": TABLE, "sort_field": "Name"},
    )
    assert result.ok is True
    assert http.calls[0]["params"]["sort[0][direction]"] == "asc"


@pytest.mark.parametrize(("provided", "clamped"), [(0, 1), (-5, 1), (500, 100)])
def test_list_records_clamps_page_size(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    provided: int,
    clamped: int,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    result = plugin.invoke_tool(
        "list_records",
        {"base_id": BASE_ID, "table": TABLE, "pageSize": provided},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["pageSize"] == clamped
    assert http.calls[0]["params"]["pageSize"] == clamped


@pytest.mark.parametrize(("provided", "clamped"), [(0, 1), (500, 100)])
def test_list_records_clamps_max_records(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    provided: int,
    clamped: int,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    result = plugin.invoke_tool(
        "list_records",
        {"base_id": BASE_ID, "table": TABLE, "maxRecords": provided},
    )
    assert result.ok is True
    assert http.calls[0]["params"]["maxRecords"] == clamped


def test_list_records_treats_oversized_offset_as_absent(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    long_offset = "x" * (example.MAX_OFFSET_CHARS + 1)
    _install(
        monkeypatch, example, response=FakeResponse(200, {"records": [], "offset": long_offset})
    )
    result = plugin.invoke_tool("list_records", {"base_id": BASE_ID, "table": TABLE})
    assert result.ok is True
    assert result.result is not None
    assert result.result["offset"] is None


def test_get_record_path_and_sanitization(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    raw = dict(_record())
    raw["extra"] = "dropped"
    http = _install(monkeypatch, example, response=FakeResponse(200, raw))
    result = plugin.invoke_tool(
        "get_record",
        {"base_id": BASE_ID, "table": "My Table", "record_id": RECORD_ID},
    )
    assert result.ok is True
    assert result.result == {"record": _record()}
    assert http.calls[0]["url"] == f"{API_BASE}/{BASE_ID}/My%20Table/{RECORD_ID}"


def test_create_record_builds_body_and_returns_record(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, _record(fields={"Name": "New"}))
    )
    result = plugin.invoke_tool(
        "create_record",
        {
            "base_id": BASE_ID,
            "table": TABLE,
            "fields": {"Name": "New", "Count": 3},
            "typecast": True,
        },
    )
    assert result.ok is True
    assert result.result == {"record": _record(fields={"Name": "New"})}
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/{BASE_ID}/{TABLE}"
    assert call["json"] == {
        "fields": {"Name": "New", "Count": 3},
        "typecast": True,
    }


def test_create_record_omits_typecast_when_absent(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _record()))
    plugin.invoke_tool(
        "create_record",
        {"base_id": BASE_ID, "table": TABLE, "fields": {"Name": "New"}},
    )
    assert http.calls[0]["json"] == {"fields": {"Name": "New"}}


def test_create_records_builds_batch_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"records": [_record(), _record(RECORD_ID_2, {"Name": "Second"})]}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "create_records",
        {
            "base_id": BASE_ID,
            "table": TABLE,
            "records": [{"fields": {"Name": "One"}}, {"fields": {"Name": "Two"}}],
            "typecast": False,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["records"] == payload["records"]
    assert result.result["count"] == 2
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/{BASE_ID}/{TABLE}"
    assert call["json"] == {
        "records": [{"fields": {"Name": "One"}}, {"fields": {"Name": "Two"}}],
        "typecast": False,
    }


def test_update_record_patch_body_and_result(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = _record(fields={"Name": "Updated"})
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "update_record",
        {
            "base_id": BASE_ID,
            "table": TABLE,
            "record_id": RECORD_ID,
            "fields": {"Name": "Updated"},
            "typecast": True,
        },
    )
    assert result.ok is True
    assert result.result == {"record": payload}
    call = http.calls[0]
    assert call["method"] == "PATCH"
    assert call["url"] == f"{API_BASE}/{BASE_ID}/{TABLE}/{RECORD_ID}"
    assert call["json"] == {
        "fields": {"Name": "Updated"},
        "typecast": True,
    }


def test_update_records_patch_batch_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"records": [_record(fields={"Name": "Updated"})]}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "update_records",
        {
            "base_id": BASE_ID,
            "table": TABLE,
            "records": [{"id": RECORD_ID, "fields": {"Name": "Updated"}}],
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["records"] == payload["records"]
    assert result.result["count"] == 1
    call = http.calls[0]
    assert call["method"] == "PATCH"
    assert call["url"] == f"{API_BASE}/{BASE_ID}/{TABLE}"
    assert call["json"] == {
        "records": [{"id": RECORD_ID, "fields": {"Name": "Updated"}}]
    }


def test_delete_record_sends_delete(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"deleted": True, "id": RECORD_ID}),
    )
    result = plugin.invoke_tool(
        "delete_record",
        {"base_id": BASE_ID, "table": TABLE, "record_id": RECORD_ID},
    )
    assert result.ok is True
    assert result.result == {"deleted": True, "id": RECORD_ID}
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/{BASE_ID}/{TABLE}/{RECORD_ID}"


def test_delete_records_sends_records_query_params(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "records": [
            {"id": RECORD_ID, "deleted": True},
            {"id": RECORD_ID_2, "deleted": True},
        ]
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "delete_records",
        {
            "base_id": BASE_ID,
            "table": TABLE,
            "record_ids": [RECORD_ID, RECORD_ID_2],
        },
    )
    assert result.ok is True
    assert result.result == {"records": payload["records"], "count": 2}
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/{BASE_ID}/{TABLE}"
    assert call["params"] == {"records[]": [RECORD_ID, RECORD_ID_2]}


# ---------------------------------------------------------------------------
# Error mapping and malformed responses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "code", "retryable"),
    [
        (400, "upstream_error", False),
        (401, "auth_expired", False),
        (403, "auth_expired", False),
        (404, "not_found", False),
        (405, "upstream_error", False),
        (409, "upstream_error", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
        (503, "upstream_unavailable", True),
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
        response=FakeResponse(status_code, {"error": {"type": "SOME_CODE", "message": "raw"}}),
    )
    result = plugin.invoke_tool("list_bases", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    assert "raw" not in result.error.message


def test_422_includes_only_safe_error_type_code(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            422,
            {
                "error": {
                    "type": "INVALID_REQUEST_UNKNOWN",
                    "message": "SECRET_UPSTREAM_BODY_MARKER",
                }
            },
        ),
    )
    result = plugin.invoke_tool(
        "create_record",
        {"base_id": BASE_ID, "table": TABLE, "fields": {"Name": "x"}},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert result.error.retryable is False
    assert "INVALID_REQUEST_UNKNOWN" in result.error.message
    assert "SECRET_UPSTREAM_BODY_MARKER" not in result.error.message


def test_422_with_unsafe_error_type_omits_it(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            422,
            {"error": {"type": "bad type with spaces", "message": "raw body"}},
        ),
    )
    result = plugin.invoke_tool("list_bases", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert "bad type" not in result.error.message
    assert "raw body" not in result.error.message
    assert "422" in result.error.message


def test_422_string_error_type_is_validated(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(422, {"error": "INVALID_VALUE"}))
    result = plugin.invoke_tool("list_bases", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert "INVALID_VALUE" in result.error.message


def test_422_malformed_error_body_uses_status_only(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(422, json_raises=True))
    result = plugin.invoke_tool("list_bases", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert "422" in result.error.message


@pytest.mark.parametrize(
    "exc", [requests.Timeout("slow"), requests.ConnectionError("down")]
)
def test_network_errors_map_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=exc)
    result = plugin.invoke_tool("list_bases", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_bases", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(
    ("tool", "args", "payload"),
    [
        ("list_bases", {}, ["not", "a", "dict"]),
        ("list_bases", {}, {"bases": "not-a-list"}),
        ("get_base_schema", {"base_id": BASE_ID}, {"tables": "not-a-list"}),
        (
            "list_records",
            {"base_id": BASE_ID, "table": TABLE},
            {"records": "not-a-list"},
        ),
        (
            "list_records",
            {"base_id": BASE_ID, "table": TABLE},
            {"records": ["not-a-dict"]},
        ),
        (
            "get_record",
            {"base_id": BASE_ID, "table": TABLE, "record_id": RECORD_ID},
            ["not", "a", "dict"],
        ),
        (
            "create_record",
            {"base_id": BASE_ID, "table": TABLE, "fields": {"Name": "x"}},
            {"not": "a record"},
        ),
        (
            "update_records",
            {
                "base_id": BASE_ID,
                "table": TABLE,
                "records": [{"id": RECORD_ID, "fields": {"Name": "x"}}],
            },
            {"records": "not-a-list"},
        ),
        (
            "delete_record",
            {"base_id": BASE_ID, "table": TABLE, "record_id": RECORD_ID},
            ["not", "a", "dict"],
        ),
        (
            "delete_records",
            {"base_id": BASE_ID, "table": TABLE, "record_ids": [RECORD_ID]},
            {"records": ["not-a-dict"]},
        ),
    ],
)
def test_malformed_response_shapes_map_to_upstream_unavailable(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    args: dict[str, Any],
    payload: Any,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(tool, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_tool_without_key_is_auth_expired_and_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"bases": []}))
    result = plugin.invoke_tool("list_bases", {})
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


def test_non_dict_args_returns_invalid_arguments(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    bad_args: Any = []
    result = plugin.invoke_tool("whoami", bad_args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"


# ---------------------------------------------------------------------------
# Defensive argument validation
# ---------------------------------------------------------------------------


def test_missing_required_argument_is_invalid_and_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_record", {"base_id": BASE_ID, "table": TABLE})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_base",
    [
        "",
        "   ",
        "app",
        "appshort",
        "app" + "a" * 40,
        "app/evil",
        "app with space",
        "APP" + "a" * 14,
        "../appAAAAAAAAAAAAAA",
    ],
)
def test_base_id_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_base: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_base_schema", {"base_id": bad_base})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_record",
    ["", "   ", "rec", "recshort", "rec/evil", "rec with space", "REC" + "a" * 14],
)
def test_record_id_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_record: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "get_record",
        {"base_id": BASE_ID, "table": TABLE, "record_id": bad_record},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_table",
    ["", "   ", "bad\nname", "bad\rname", "bad\x00name", "bad\x7fname", "x" * 256],
)
def test_table_rejects_blank_control_and_oversized_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_table: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    result = plugin.invoke_tool(
        "list_records", {"base_id": BASE_ID, "table": bad_table}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_fields", [[], "not-an-object", None, 42])
def test_fields_must_be_json_object(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    bad_fields: Any,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _record()))
    result = plugin.invoke_tool(
        "create_record",
        {"base_id": BASE_ID, "table": TABLE, "fields": bad_fields},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_fields_rejects_non_json_values_control_keys_and_oversized(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _record()))
    bad_payloads = [
        {"Count": float("nan")},
        {"Count": float("inf")},
        {"Bad\nKey": "x"},
        {"": "x"},
        {"Name": "x" * 100_001},
        {1: "x"},
    ]
    for fields in bad_payloads:
        result = plugin.invoke_tool(
            "create_record",
            {"base_id": BASE_ID, "table": TABLE, "fields": fields},
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_record_requires_non_empty_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _record()))
    result = plugin.invoke_tool(
        "update_record",
        {
            "base_id": BASE_ID,
            "table": TABLE,
            "record_id": RECORD_ID,
            "fields": {},
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_records",
    [
        [],
        [{"fields": {}}] * 11,
        ["not-an-object"],
        [{"not_fields": {}}],
        [{"fields": {"Name": "x"}, "id": RECORD_ID}],
        [{"fields": "not-an-object"}],
    ],
)
def test_create_records_validates_batch(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    bad_records: list[Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    result = plugin.invoke_tool(
        "create_records",
        {"base_id": BASE_ID, "table": TABLE, "records": bad_records},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_records",
    [
        [],
        [{"id": RECORD_ID, "fields": {"Name": "x"}}] * 11,
        [{"fields": {"Name": "x"}}],
        [{"id": "not-a-record", "fields": {"Name": "x"}}],
        [{"id": RECORD_ID, "fields": {}}],
        [{"id": RECORD_ID, "fields": {"Name": "x"}, "extra": True}],
        ["not-an-object"],
    ],
)
def test_update_records_validates_batch(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    bad_records: list[Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    result = plugin.invoke_tool(
        "update_records",
        {"base_id": BASE_ID, "table": TABLE, "records": bad_records},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_ids",
    [[], [RECORD_ID] * 11, ["not-a-record"], [123], [""]],
)
def test_delete_records_validates_record_ids(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    bad_ids: list[Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    result = plugin.invoke_tool(
        "delete_records",
        {"base_id": BASE_ID, "table": TABLE, "record_ids": bad_ids},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_page_size", [True, False, "10", 1.5, None])
def test_page_size_rejects_non_integers(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_page_size: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    result = plugin.invoke_tool(
        "list_records",
        {"base_id": BASE_ID, "table": TABLE, "pageSize": bad_page_size},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_max_records", [True, "10", 1.5, None])
def test_max_records_rejects_non_integers_when_provided(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    bad_max_records: Any,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    result = plugin.invoke_tool(
        "list_records",
        {"base_id": BASE_ID, "table": TABLE, "maxRecords": bad_max_records},
    )
    # ``None`` means omitted for an optional argument; other values are rejected.
    if bad_max_records is None:
        assert result.ok is True
    else:
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert len(http.calls) <= 1


def test_typecast_rejects_non_booleans(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _record()))
    result = plugin.invoke_tool(
        "create_record",
        {
            "base_id": BASE_ID,
            "table": TABLE,
            "fields": {"Name": "x"},
            "typecast": "yes",
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "extra_args",
    [
        {"offset": "x" * 1001},
        {"offset": 123},
        {"view": 123},
        {"view": "bad\nview"},
        {"filterByFormula": 123},
        {"filterByFormula": "bad\nformula"},
        {"filterByFormula": "x" * 10001},
        {"sort_direction": "sideways"},
        {"sort_direction": "asc"},
        {"sort_field": "bad\nfield"},
        {"sort_field": 123},
    ],
)
def test_list_records_rejects_bad_optional_arguments(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"records": []}))
    args: dict[str, Any] = {"base_id": BASE_ID, "table": TABLE, **extra_args}
    result = plugin.invoke_tool("list_records", args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_list_bases_rejects_bad_offset(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"bases": []}))
    result = plugin.invoke_tool("list_bases", {"offset": "bad\noffset"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Environment, timeouts, leakage, packaging
# ---------------------------------------------------------------------------


def test_base_url_env_override_is_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    monkeypatch.setenv(BASE_URL_ENV, "https://airtable.internal/v0/")
    http = _install(monkeypatch, example, response=FakeResponse(200, {"bases": []}))
    plugin.invoke_tool("list_bases", {})
    assert http.calls[0]["url"] == "https://airtable.internal/v0/meta/bases"


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"bases": [], "records": []})
    )
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("whoami", {})
    plugin.invoke_tool("list_bases", {})
    plugin.invoke_tool("list_records", {"base_id": BASE_ID, "table": TABLE})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60


def test_http_helper_uses_finite_default_timeout(example: Any) -> None:
    import inspect

    signature = inspect.signature(example._request)
    default = signature.parameters["timeout"].default
    assert isinstance(default, (int, float))
    assert 0 < default < 60


def test_no_token_material_in_results_descriptions_schemas_logs_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"bases": [], "records": [_record()]}),
    )
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_bases", {}),
        plugin.invoke_tool("list_records", {"base_id": BASE_ID, "table": TABLE}),
        plugin.invoke_tool("get_record", {
            "base_id": BASE_ID,
            "table": TABLE,
            "record_id": RECORD_ID,
        }),
    ]
    # Also exercise a failure path whose message is built from upstream content.
    _install(
        monkeypatch,
        example,
        response=FakeResponse(422, {"error": {"type": "INVALID_REQUEST_UNKNOWN"}}),
    )
    results.append(plugin.invoke_tool("list_bases", {}))
    assert http.calls
    serialized = json.dumps(
        [
            {
                "result": item.result,
                "error_code": item.error.code if item.error else None,
                "error_message": item.error.message if item.error else None,
            }
            for item in results
        ]
    )
    assert TOKEN not in serialized
    assert TOKEN not in " ".join(message for _, message in logs)
    assert TOKEN not in str(storage.values)
    assert TOKEN not in str(secrets.list_keys())
    assert str(secrets.values).count(TOKEN) == 1
    tool_blob = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert TOKEN not in tool_blob


def test_large_results_are_bounded(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    big_fields = {"Blob": "x" * 200_000}
    payload = {"records": [_record(fields=big_fields)]}
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_records", {"base_id": BASE_ID, "table": TABLE})
    assert result.ok is True
    assert result.result is not None
    assert result.result["truncated"] is True
    assert result.result["original_size_chars"] > example.MAX_OUTPUT_CHARS
    assert len(result.result["preview"]) == example.MAX_OUTPUT_CHARS
    assert len(repr(result.result)) < example.MAX_OUTPUT_CHARS + 500


def test_package_zip_validates_without_warnings() -> None:
    from custom_mcp.plugins.packaging import validate_package

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in (MANIFEST_PATH, PLUGIN_PATH, README_PATH):
            archive.write(path, path.name)
    validated = validate_package(
        buffer.getvalue(), max_size_bytes=20 * 1024 * 1024
    )
    assert validated.manifest.name == "airtable"
    assert validated.manifest.entry_class == "AirtablePlugin"
    assert validated.warnings == ()
    assert {entry.path for entry in validated.entries} == {
        "manifest.json",
        "plugin.py",
        "README.md",
    }
