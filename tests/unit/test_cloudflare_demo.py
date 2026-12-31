"""Unit tests for the ``cloudflare`` connector plugin.

The example module is imported directly from ``plugin_examples/cloudflare`` and
driven with an in-memory storage/secret context. Every HTTP call is served by a
monkeypatched ``_request`` helper, so nothing touches the network.
"""

from __future__ import annotations

import importlib.util
import inspect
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "cloudflare"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"
README_PATH = EXAMPLE_DIR / "README.md"

BASE_URL_ENV = "CUSTOM_MCP_CLOUDFLARE_BASE_URL"
API_BASE = "https://cloudflare.test/client/v4"
TOKEN = "cf_test_1234567890abcdefghij"

ZONE_ID = "0123456789abcdef0123456789abcdef"
ACCOUNT_ID = "fedcba9876543210fedcba9876543210"
RECORD_ID = "aaaabbbbccccddddeeeeffff00001111"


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


def _envelope(
    result: Any = None,
    *,
    success: bool = True,
    result_info: dict[str, Any] | None = None,
    errors: list[Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "success": success,
        "errors": errors if errors is not None else [],
        "messages": [],
        "result": result,
    }
    if result_info is not None:
        body["result_info"] = result_info
    return body


@pytest.fixture(scope="module")
def example() -> Any:
    """Import the example plugin module directly from its source file."""
    spec = importlib.util.spec_from_file_location("cloudflare_plugin_under_test", PLUGIN_PATH)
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
def _set_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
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
        slug="cloudflare",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/cloudflare/oauth/callback",
    )
    return module.CloudflarePlugin(ctx), storage, secrets, logs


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


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "cloudflare"
    assert parsed["display_name"] == "Cloudflare"
    assert parsed["entry"] == "plugin:CloudflarePlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "cloudflare"
    assert manifest.entry_class == "CloudflarePlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


def test_package_passes_packaging_validation() -> None:
    from custom_mcp.plugins.packaging import validate_package

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in (MANIFEST_PATH, PLUGIN_PATH, README_PATH):
            archive.write(path, path.name)
    validated = validate_package(
        buffer.getvalue(), max_size_bytes=20 * 1024 * 1024
    )
    assert validated.manifest.name == "cloudflare"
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
    assert len(names) == 13
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert {
        "whoami",
        "list_accounts",
        "list_zones",
        "get_zone",
        "list_dns_records",
        "get_dns_record",
        "create_dns_record",
        "update_dns_record",
        "delete_dns_record",
        "purge_cache",
        "list_zone_settings",
        "get_zone_setting",
        "list_workers",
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
            if isinstance(prop, dict) and isinstance(prop.get("items"), dict):
                assert prop["items"] is not second[name]["properties"][prop_name].get("items")


def test_every_required_name_exists_in_properties(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    for tool in plugin.list_tools():
        for required in tool.input_schema.get("required", []):
            assert required in tool.input_schema["properties"]


def test_destructive_tools_are_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" in tools["delete_dns_record"].description.upper()
    assert "DESTRUCTIVE" in tools["purge_cache"].description.upper()


def test_side_effect_tools_are_described_as_side_effects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "side effect" in tools["create_dns_record"].description.lower()
    assert "side effect" in tools["update_dns_record"].description.lower()


def test_plugin_methods_are_synchronous_and_cache_no_account_state(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    for name in (
        "auth_methods",
        "list_tools",
        "connect",
        "ping",
        "invoke_tool",
        "on_api_key_set",
    ):
        method = getattr(plugin, name)
        assert not inspect.iscoroutinefunction(method)
    assert "async def" not in PLUGIN_PATH.read_text(encoding="utf-8")
    assert list(plugin.__dict__) == ["ctx"]


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope()))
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
        (404, Status.ERROR),
    ],
)
def test_connect_status_matrix(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    expected: Status,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(status_code, _envelope()))
    assert plugin.connect().status is expected
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/user/tokens/verify"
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
    _install(monkeypatch, example, response=FakeResponse(status_code, _envelope()))
    assert plugin.ping() is expected


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope()))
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


def test_token_with_newline_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="bad\ntoken")
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope()))
    assert plugin.connect().status is Status.AUTH_EXPIRED
    result = plugin.invoke_tool("list_accounts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


# ---------------------------------------------------------------------------
# whoami
# ---------------------------------------------------------------------------


def test_whoami_verifies_token_without_returning_value(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, _envelope({"id": "tok-id", "status": "active", "expires_on": None})
        ),
    )
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["mode"] == "api_key"
    assert result.result["credential_present"] is True
    assert result.result["connected"] is True
    assert result.result["token_status"] == "active"
    assert result.result["base_url"] == API_BASE
    assert TOKEN not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/user/tokens/verify"


def test_whoami_without_key_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope()))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["credential_present"] is False
    assert result.result["connected"] is False
    assert result.result["token_status"] is None
    assert http.calls == []


def test_whoami_auth_failure_maps_to_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(403, _envelope(success=False, errors=[{"code": 1000}])),
    )
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


def test_whoami_ignores_non_string_or_unsafe_status(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, _envelope({"status": 5})))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["token_status"] is None


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_list_accounts_returns_items_and_pagination(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    accounts = [{"id": ACCOUNT_ID, "name": "My Account"}]
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            _envelope(
                accounts,
                result_info={
                    "page": 1,
                    "per_page": 25,
                    "count": 1,
                    "total_count": 3,
                    "total_pages": 3,
                },
            ),
        ),
    )
    result = plugin.invoke_tool("list_accounts", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["accounts"] == accounts
    assert result.result["count"] == 1
    assert result.result["next_page"] == 2
    assert result.result["pagination"] == {
        "page": 1,
        "per_page": 25,
        "count": 1,
        "total_count": 3,
        "total_pages": 3,
    }
    assert http.calls[0]["url"] == f"{API_BASE}/accounts"
    assert http.calls[0]["params"] == {"page": 1, "per_page": 25}


def test_list_pagination_last_page_has_no_next_page(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            _envelope(
                [],
                result_info={"page": 3, "per_page": 25, "count": 0, "total_pages": 3},
            ),
        ),
    )
    result = plugin.invoke_tool("list_accounts", {"page": 3})
    assert result.ok is True
    assert result.result is not None
    assert result.result["next_page"] is None


def test_list_pagination_tolerates_missing_or_bad_result_info(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, _envelope([{"id": "1"}], result_info={"page": "1", "total_pages": True})
        ),
    )
    result = plugin.invoke_tool("list_accounts", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["pagination"] == {}
    assert result.result["next_page"] is None


def test_list_per_page_is_clamped(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, _envelope([], result_info={}))
    )
    result = plugin.invoke_tool("list_accounts", {"per_page": 1000})
    assert result.ok is True
    assert http.calls[0]["params"]["per_page"] == example.MAX_PER_PAGE


def test_list_zones_forwards_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    zones = [{"id": ZONE_ID, "name": "example.com"}]
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(zones)))
    result = plugin.invoke_tool(
        "list_zones",
        {"name": "example.com", "account_id": ACCOUNT_ID, "page": 2, "per_page": 10},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["zones"] == zones
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/zones"
    assert call["params"] == {
        "page": 2,
        "per_page": 10,
        "name": "example.com",
        "account.id": ACCOUNT_ID,
    }


def test_get_zone_path_and_result(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    zone = {"id": ZONE_ID, "name": "example.com", "status": "active"}
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(zone)))
    result = plugin.invoke_tool("get_zone", {"zone_id": ZONE_ID})
    assert result.ok is True
    assert result.result == {"zone": zone}
    assert http.calls[0]["url"] == f"{API_BASE}/zones/{ZONE_ID}"


def test_list_dns_records_forwards_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    records = [{"id": RECORD_ID, "type": "A", "name": "www.example.com"}]
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(records)))
    result = plugin.invoke_tool(
        "list_dns_records",
        {"zone_id": ZONE_ID, "type": "A", "name": "www.example.com", "page": 1},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["records"] == records
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/zones/{ZONE_ID}/dns_records"
    assert call["params"] == {
        "page": 1,
        "per_page": example.DEFAULT_PER_PAGE,
        "type": "A",
        "name": "www.example.com",
    }


def test_get_dns_record_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    record = {"id": RECORD_ID, "type": "A", "content": "203.0.113.10"}
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(record)))
    result = plugin.invoke_tool(
        "get_dns_record", {"zone_id": ZONE_ID, "record_id": RECORD_ID}
    )
    assert result.ok is True
    assert result.result == {"record": record}
    assert http.calls[0]["url"] == f"{API_BASE}/zones/{ZONE_ID}/dns_records/{RECORD_ID}"


def test_create_dns_record_builds_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    created = {"id": RECORD_ID, "type": "A", "name": "www.example.com"}
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(created)))
    result = plugin.invoke_tool(
        "create_dns_record",
        {
            "zone_id": ZONE_ID,
            "type": "A",
            "name": "www.example.com",
            "content": "203.0.113.10",
            "ttl": 300,
            "proxied": True,
            "priority": 10,
        },
    )
    assert result.ok is True
    assert result.result == {"record": created}
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/zones/{ZONE_ID}/dns_records"
    assert call["json"] == {
        "type": "A",
        "name": "www.example.com",
        "content": "203.0.113.10",
        "ttl": 300,
        "proxied": True,
        "priority": 10,
    }


def test_create_dns_record_omits_unset_optional_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, _envelope({"id": RECORD_ID}))
    )
    result = plugin.invoke_tool(
        "create_dns_record",
        {
            "zone_id": ZONE_ID,
            "type": "TXT",
            "name": "example.com",
            "content": "v=spf1 -all",
        },
    )
    assert result.ok is True
    assert http.calls[0]["json"] == {
        "type": "TXT",
        "name": "example.com",
        "content": "v=spf1 -all",
    }


def test_update_dns_record_sends_patch(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    updated = {"id": RECORD_ID, "content": "203.0.113.20"}
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(updated)))
    result = plugin.invoke_tool(
        "update_dns_record",
        {
            "zone_id": ZONE_ID,
            "record_id": RECORD_ID,
            "content": "203.0.113.20",
            "ttl": 1,
            "proxied": False,
        },
    )
    assert result.ok is True
    assert result.result == {"record": updated}
    call = http.calls[0]
    assert call["method"] == "PATCH"
    assert call["url"] == f"{API_BASE}/zones/{ZONE_ID}/dns_records/{RECORD_ID}"
    assert call["json"] == {
        "content": "203.0.113.20",
        "ttl": 1,
        "proxied": False,
    }


def test_delete_dns_record_sends_delete(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, _envelope({"id": RECORD_ID}))
    )
    result = plugin.invoke_tool(
        "delete_dns_record", {"zone_id": ZONE_ID, "record_id": RECORD_ID}
    )
    assert result.ok is True
    assert result.result == {
        "deleted": True,
        "zone_id": ZONE_ID,
        "record_id": RECORD_ID,
    }
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/zones/{ZONE_ID}/dns_records/{RECORD_ID}"


def test_delete_dns_record_accepts_empty_204(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(204, json_raises=True),
    )
    result = plugin.invoke_tool(
        "delete_dns_record", {"zone_id": ZONE_ID, "record_id": RECORD_ID}
    )
    assert result.ok is True


@pytest.mark.parametrize(
    ("args", "expected_body", "mode", "count"),
    [
        ({"purge_everything": True}, {"purge_everything": True}, "everything", 0),
        (
            {"files": ["https://example.com/a.css", "https://example.com/b.js"]},
            {"files": ["https://example.com/a.css", "https://example.com/b.js"]},
            "files",
            2,
        ),
        (
            {"tags": ["tag-one"]},
            {"tags": ["tag-one"]},
            "tags",
            1,
        ),
    ],
)
def test_purge_cache_selectors(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    expected_body: dict[str, Any],
    mode: str,
    count: int,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, _envelope({"id": ZONE_ID}))
    )
    result = plugin.invoke_tool("purge_cache", {"zone_id": ZONE_ID, **args})
    assert result.ok is True
    assert result.result == {
        "purged": True,
        "zone_id": ZONE_ID,
        "mode": mode,
        "item_count": count,
    }
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/zones/{ZONE_ID}/purge_cache"
    assert call["json"] == expected_body


def test_list_zone_settings(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    settings = [{"id": "ssl", "value": "full"}]
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(settings)))
    result = plugin.invoke_tool("list_zone_settings", {"zone_id": ZONE_ID})
    assert result.ok is True
    assert result.result == {"settings": settings, "count": 1}
    assert http.calls[0]["url"] == f"{API_BASE}/zones/{ZONE_ID}/settings"


def test_get_zone_setting_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    setting = {"id": "ssl", "value": "full"}
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(setting)))
    result = plugin.invoke_tool(
        "get_zone_setting", {"zone_id": ZONE_ID, "setting_id": "ssl"}
    )
    assert result.ok is True
    assert result.result == {"setting": setting}
    assert http.calls[0]["url"] == f"{API_BASE}/zones/{ZONE_ID}/settings/ssl"


def test_list_workers_path_and_pagination(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    workers = [{"id": "my-worker"}]
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            _envelope(workers, result_info={"page": 2, "per_page": 10, "total_pages": 4}),
        ),
    )
    result = plugin.invoke_tool(
        "list_workers", {"account_id": ACCOUNT_ID, "page": 2, "per_page": 10}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["workers"] == workers
    assert result.result["next_page"] == 3
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/accounts/{ACCOUNT_ID}/workers/scripts"
    assert call["params"] == {"page": 2, "per_page": 10}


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
        (400, "upstream_error", False),
        (409, "upstream_error", False),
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
        response=FakeResponse(
            status_code,
            _envelope(
                success=False,
                errors=[{"code": 1000, "message": f"bad request {TOKEN}"}],
            ),
        ),
    )
    result = plugin.invoke_tool("list_zones", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    assert TOKEN not in result.error.message


def test_non_2xx_includes_only_numeric_error_codes(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            400,
            _envelope(
                success=False,
                errors=[
                    {"code": 1004, "message": f"secret {TOKEN}"},
                    {"code": "not-an-int", "message": TOKEN},
                    {"message": "no code"},
                ],
            ),
        ),
    )
    result = plugin.invoke_tool("list_accounts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert "(code 1004)" in result.error.message
    assert TOKEN not in result.error.message
    assert "secret" not in result.error.message


def test_envelope_success_false_is_upstream_error(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            _envelope(
                success=False,
                errors=[{"code": 81057, "message": f"token {TOKEN} denied"}],
            ),
        ),
    )
    result = plugin.invoke_tool("list_accounts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert result.error.retryable is False
    assert "81057" in result.error.message
    assert TOKEN not in result.error.message


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("list_accounts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_connection_error_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.ConnectionError("down"))
    result = plugin.invoke_tool("get_zone", {"zone_id": ZONE_ID})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, json_raises=True),
    )
    result = plugin.invoke_tool("list_accounts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"result": []},
        {"success": "true", "result": []},
    ],
)
def test_malformed_envelope_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch, payload: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_accounts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(
    "payload",
    [
        _envelope(None),
        _envelope("not-a-list"),
        _envelope({"id": "not-a-list"}),
    ],
)
def test_list_with_non_list_result_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch, payload: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_accounts", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_object_with_non_dict_result_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, _envelope(["nope"])))
    result = plugin.invoke_tool("get_zone", {"zone_id": ZONE_ID})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_tool_without_key_is_auth_expired_and_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    result = plugin.invoke_tool("list_accounts", {})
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


def test_non_object_args_rejected(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("list_accounts", [])
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"


# ---------------------------------------------------------------------------
# Argument validation (defensive, before any network call)
# ---------------------------------------------------------------------------


def test_missing_required_argument_is_invalid_and_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("get_zone", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_id", ["../etc", "a/b", "a b", "a#b", "", "   ", "a" * 65])
def test_id_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("get_zone", {"zone_id": bad_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_id", ["../x", "a/b", "a b", ""])
def test_record_id_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "get_dns_record", {"zone_id": ZONE_ID, "record_id": bad_id}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_seg_quotes_path_segments(example: Any) -> None:
    assert example._seg("a/b c?d") == "a%2Fb%20c%3Fd"


@pytest.mark.parametrize("bad_type", ["BOGUS", "a", "", "A "])
def test_dns_type_must_be_allowed(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_type: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_dns_record",
        {
            "zone_id": ZONE_ID,
            "type": bad_type,
            "name": "www.example.com",
            "content": "203.0.113.10",
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_ttl", [0, 30, 2, 90000])
def test_ttl_out_of_range_rejected(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_ttl: int
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_dns_record",
        {
            "zone_id": ZONE_ID,
            "type": "A",
            "name": "www.example.com",
            "content": "203.0.113.10",
            "ttl": bad_ttl,
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_ttl_wrong_type_rejected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_dns_record",
        {
            "zone_id": ZONE_ID,
            "type": "A",
            "name": "www.example.com",
            "content": "203.0.113.10",
            "ttl": "300",
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_priority", [-1, 70000, True, "10"])
def test_priority_out_of_range_or_wrong_type_rejected(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_priority: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_dns_record",
        {
            "zone_id": ZONE_ID,
            "type": "MX",
            "name": "example.com",
            "content": "mail.example.com",
            "priority": bad_priority,
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_proxied_must_be_bool(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_dns_record",
        {
            "zone_id": ZONE_ID,
            "type": "A",
            "name": "www.example.com",
            "content": "203.0.113.10",
            "proxied": "yes",
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_name", ["line\nbreak", "tab\tname", "bad\x00"])
def test_dns_fields_reject_control_characters(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_dns_record",
        {
            "zone_id": ZONE_ID,
            "type": "A",
            "name": bad_name,
            "content": "203.0.113.10",
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_dns_record_requires_at_least_one_field(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "update_dns_record", {"zone_id": ZONE_ID, "record_id": RECORD_ID}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"purge_everything": False},
        {"purge_everything": True, "files": ["https://example.com/a.css"]},
        {"purge_everything": True, "tags": ["tag"]},
        {"files": ["https://example.com/a.css"], "tags": ["tag"]},
        {"files": []},
        {"tags": []},
        {"files": "https://example.com/a.css"},
        {"files": [123]},
        {"files": [""]},
        {"files": ["bad\nurl"]},
        {"tags": ["x" * 1025]},
        {"files": ["x" * 4097]},
        {"purge_everything": "yes"},
    ],
)
def test_purge_cache_rejects_invalid_selectors_before_network(
    example: Any, monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any]
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    result = plugin.invoke_tool("purge_cache", {"zone_id": ZONE_ID, **extra})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_setting", ["SSL", "ssl/../x", "ssl id", "", "a" * 65])
def test_setting_id_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_setting: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "get_zone_setting", {"zone_id": ZONE_ID, "setting_id": bad_setting}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_page_and_per_page_wrong_type_or_range_rejected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    for args in (
        {"page": 0},
        {"page": "1"},
        {"page": True},
        {"per_page": 0},
        {"per_page": "25"},
        {"per_page": False},
    ):
        result = plugin.invoke_tool("list_accounts", args)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Schema boundary validation
# ---------------------------------------------------------------------------


def _validate(example: Any, tool_name: str, args: dict[str, Any]) -> bool:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    validator = Draft202012Validator(tools[tool_name].input_schema)
    return validator.is_valid(args)


def test_schema_boundaries(example: Any) -> None:
    valid_create = {
        "zone_id": ZONE_ID,
        "type": "A",
        "name": "www.example.com",
        "content": "203.0.113.10",
        "ttl": 300,
        "proxied": True,
        "priority": 10,
    }
    assert _validate(example, "create_dns_record", valid_create)
    assert not _validate(example, "create_dns_record", {"zone_id": ZONE_ID})
    assert not _validate(
        example, "create_dns_record", {**valid_create, "type": "INVALID"}
    )
    assert not _validate(example, "create_dns_record", {**valid_create, "ttl": 0})
    assert not _validate(example, "create_dns_record", {**valid_create, "ttl": 90001})
    assert not _validate(
        example, "create_dns_record", {**valid_create, "priority": -1}
    )
    assert not _validate(
        example, "create_dns_record", {**valid_create, "priority": 70000}
    )
    assert not _validate(example, "create_dns_record", {**valid_create, "proxied": "yes"})
    assert not _validate(example, "create_dns_record", {**valid_create, "extra": 1})
    assert not _validate(example, "create_dns_record", {**valid_create, "zone_id": "a/b"})
    assert not _validate(example, "get_zone", {})
    assert not _validate(example, "get_zone", {"zone_id": 123})
    assert not _validate(example, "list_accounts", {"per_page": 0})
    assert not _validate(example, "list_accounts", {"per_page": 51})
    assert not _validate(example, "list_accounts", {"page": 0})
    assert not _validate(example, "list_accounts", {"extra": True})
    assert _validate(example, "list_accounts", {"per_page": 50})
    assert valid_create and _validate(example, "purge_cache", {"zone_id": ZONE_ID})
    assert _validate(
        example,
        "purge_cache",
        {"zone_id": ZONE_ID, "files": ["https://example.com/a.css"]},
    )
    assert not _validate(
        example,
        "purge_cache",
        {"zone_id": ZONE_ID, "files": []},
    )
    assert not _validate(
        example,
        "purge_cache",
        {"zone_id": ZONE_ID, "tags": [1]},
    )


# ---------------------------------------------------------------------------
# Environment, timeout and leakage
# ---------------------------------------------------------------------------


def test_base_url_env_override_is_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    monkeypatch.setenv(BASE_URL_ENV, "https://cloudflare.internal/client/v4/")
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    plugin.invoke_tool("list_accounts", {})
    assert http.calls[0]["url"] == "https://cloudflare.internal/client/v4/accounts"


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, _envelope([], result_info={"page": 1, "total_pages": 1})),
    )
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("whoami", {})
    plugin.invoke_tool("list_accounts", {})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60


def test_no_token_material_in_results_logs_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    payload = _envelope(
        [{"id": ZONE_ID, "name": "example.com"}],
        result_info={"page": 1, "per_page": 25, "count": 1, "total_pages": 1},
    )
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_accounts", {}),
        plugin.invoke_tool("list_zones", {}),
        plugin.invoke_tool("list_dns_records", {"zone_id": ZONE_ID}),
        plugin.invoke_tool("get_zone", {"zone_id": ZONE_ID}),
        plugin.invoke_tool("list_zone_settings", {"zone_id": ZONE_ID}),
    ]
    serialized = json.dumps(
        [
            {
                "result": item.result,
                "error": item.error.message if item.error else None,
            }
            for item in results
        ]
    )
    assert TOKEN not in serialized
    assert TOKEN not in " ".join(message for _, message in logs)
    assert TOKEN not in str(storage.values)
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
    assert "Bearer" not in blob
