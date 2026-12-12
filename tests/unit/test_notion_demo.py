"""Unit tests for the ``notion`` connector plugin.

The example module is imported directly from ``plugin_examples/notion`` and
driven with an in-memory storage/secret context. Every HTTP call is served by a
monkeypatched ``_request``, so nothing touches the network.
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "notion"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_NOTION_BASE_URL"
API_BASE = "https://notion.test/v1"
TOKEN = "ntn_test_token_1234567890"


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
    spec = importlib.util.spec_from_file_location("notion_plugin_under_test", PLUGIN_PATH)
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
        slug="notion",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/notion/oauth/callback",
    )
    return module.NotionPlugin(ctx), storage, secrets, logs


def _install(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    *,
    response: FakeResponse | None = None,
    exc: BaseException | None = None,
) -> RecordingHttp:
    http = RecordingHttp(response, exc)
    monkeypatch.setattr(module, "_request", http)
    return http


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "notion"
    assert parsed["display_name"] == "Notion"
    assert parsed["entry"] == "plugin:NotionPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "notion"
    assert manifest.entry_class == "NotionPlugin"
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
    assert 18 <= len(names) <= 22
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert {
        "whoami",
        "search",
        "get_page",
        "create_page",
        "update_page",
        "get_block_children",
        "append_block_children",
        "delete_block",
        "get_database",
        "query_database",
        "create_database_entry",
        "update_database_entry",
        "list_users",
        "get_user",
        "create_comment",
        "get_comments",
        "retrieve_page_property",
        "create_database",
        "update_database",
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


def test_delete_block_is_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" in tools["delete_block"].description.upper()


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
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert call["headers"]["Notion-Version"] == example.NOTION_VERSION
    assert 0 < call["timeout"] < 60


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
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
    _install(monkeypatch, example, response=FakeResponse(status_code, {}))
    assert plugin.ping() is expected


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    assert plugin.ping() is Status.NOT_CONNECTED
    assert http.calls == []


@pytest.mark.parametrize("exc", [requests.Timeout("slow"), requests.ConnectionError("down")])
def test_connect_network_error_is_error(
    example: Any, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=exc)
    assert plugin.connect().status is Status.ERROR
    assert plugin.ping() is Status.ERROR


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_whoami_returns_user_without_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "object": "user",
        "id": "u1",
        "name": "Alice",
        "type": "person",
        "person": {"email": "alice@example.com"},
        "avatar_url": None,
        "bot": False,
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["mode"] == "api_key"
    assert result.result["user"]["email"] == "alice@example.com"
    assert TOKEN not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/users/me"
    assert http.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_search_builds_request_and_returns_results(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "object": "list",
        "results": [{"id": "p1", "object": "page"}],
        "has_more": False,
        "next_cursor": None,
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "search", {"query": "roadmap", "object_type": "page", "page_size": 50}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["results"] == [{"id": "p1", "object": "page"}]
    assert result.result["has_more"] is False
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/search"
    assert call["json"] == {
        "query": "roadmap",
        "filter": {"property": "object", "value": "page"},
        "page_size": 50,
    }


def test_search_clamps_page_size(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"results": [], "has_more": False}),
    )
    plugin.invoke_tool("search", {"page_size": 10_000})
    assert http.calls[0]["json"]["page_size"] == example.MAX_PAGE_SIZE


def test_get_page_uses_quoted_id(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"id": "abc", "object": "page"})
    )
    page_id = "12345678-1234-1234-1234-123456789abc"
    result = plugin.invoke_tool("get_page", {"page_id": page_id})
    assert result.ok is True
    assert result.result is not None
    assert result.result["page"]["id"] == "abc"
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == f"{API_BASE}/pages/{page_id}"


def test_create_page_posts_database_parent(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "p1"}))
    result = plugin.invoke_tool(
        "create_page",
        {
            "parent_id": "db1",
            "parent_type": "database",
            "properties": {"Name": {"title": []}},
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/pages"
    assert call["json"]["parent"] == {"database_id": "db1"}
    assert call["json"]["properties"] == {"Name": {"title": []}}


def test_append_block_children_patches_children(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"results": [{"id": "b2"}], "has_more": False}),
    )
    children = [{"object": "block", "type": "paragraph", "paragraph": {"rich_text": []}}]
    result = plugin.invoke_tool(
        "append_block_children", {"block_id": "b1", "children": children}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["results"] == [{"id": "b2"}]
    call = http.calls[0]
    assert call["method"] == "PATCH"
    assert call["url"] == f"{API_BASE}/blocks/b1/children"
    assert call["json"] == {"children": children}


def test_query_database_posts_filter_and_sorts(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"results": [], "has_more": True, "next_cursor": "c2"}),
    )
    result = plugin.invoke_tool(
        "query_database",
        {
            "database_id": "db1",
            "filter": {"property": "Done", "checkbox": {"equals": False}},
            "sorts": [{"property": "Name", "direction": "ascending"}],
            "page_size": 10,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["next_cursor"] == "c2"
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/databases/db1/query"
    assert call["json"]["page_size"] == 10
    assert call["json"]["sorts"] == [{"property": "Name", "direction": "ascending"}]
    assert call["json"]["filter"] == {"property": "Done", "checkbox": {"equals": False}}


def test_retrieve_page_property_quotes_property_name(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"object": "property_item"}))
    result = plugin.invoke_tool(
        "retrieve_page_property", {"page_id": "p1", "property_id": "My Property"}
    )
    assert result.ok is True
    assert http.calls[0]["url"] == f"{API_BASE}/pages/p1/properties/My%20Property"


def test_list_users_returns_bounded_page(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, {"results": [{"id": "u1", "name": "Alice"}], "has_more": False}
        ),
    )
    result = plugin.invoke_tool("list_users", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["results"] == [{"id": "u1", "name": "Alice"}]
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/users"
    assert call["params"] == {"page_size": example.DEFAULT_PAGE_SIZE}


def test_create_comment_builds_rich_text(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "c1"}))
    result = plugin.invoke_tool(
        "create_comment", {"page_id": "p1", "text": "Looks good"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["comment"]["id"] == "c1"
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/comments"
    assert call["json"] == {
        "parent": {"page_id": "p1"},
        "rich_text": [{"type": "text", "text": {"content": "Looks good"}}],
    }


def test_get_comments_passes_block_id(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"results": [], "has_more": False}),
    )
    plugin.invoke_tool("get_comments", {"block_id": "b1", "page_size": 20})
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/comments"
    assert call["params"] == {"block_id": "b1", "page_size": 20}


@pytest.mark.parametrize(
    ("name", "args", "method", "suffix"),
    [
        ("get_block", {"block_id": "b1"}, "GET", "/blocks/b1"),
        (
            "get_block_children",
            {"block_id": "b1", "page_size": 5},
            "GET",
            "/blocks/b1/children",
        ),
        (
            "update_block",
            {"block_id": "b1", "block": {"archived": True}},
            "PATCH",
            "/blocks/b1",
        ),
        ("delete_block", {"block_id": "b1"}, "DELETE", "/blocks/b1"),
        ("get_database", {"database_id": "db1"}, "GET", "/databases/db1"),
        (
            "create_database",
            {
                "parent_page_id": "p1",
                "title": "DB",
                "properties": {"Name": {"title": {}}},
            },
            "POST",
            "/databases",
        ),
        (
            "update_database",
            {"database_id": "db1", "title": "Renamed"},
            "PATCH",
            "/databases/db1",
        ),
        (
            "create_database_entry",
            {"database_id": "db1", "properties": {"Name": {"title": []}}},
            "POST",
            "/pages",
        ),
        (
            "update_database_entry",
            {"page_id": "p1", "properties": {"Name": {"title": []}}},
            "PATCH",
            "/pages/p1",
        ),
        ("update_page", {"page_id": "p1", "archived": True}, "PATCH", "/pages/p1"),
        ("get_user", {"user_id": "u1"}, "GET", "/users/u1"),
    ],
)
def test_representative_tool_requests(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
    method: str,
    suffix: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"object": "ok", "results": []})
    )
    result = plugin.invoke_tool(name, args)
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == method
    assert call["url"] == f"{API_BASE}{suffix}"
    assert call["headers"]["Notion-Version"] == example.NOTION_VERSION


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
        response=FakeResponse(status_code, {"message": "upstream detail"}),
    )
    result = plugin.invoke_tool("get_page", {"page_id": "p1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("search", {"query": "x"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_users", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_tool_without_token_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("search", {})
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
    result = plugin.invoke_tool("get_page", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_page_requires_properties(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("create_page", {"parent_id": "p1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_page_requires_a_field(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("update_page", {"page_id": "p1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_comment_requires_one_parent(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("create_comment", {"text": "hi"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_id",
    ["../users", "a/b", "a?b", "a#b", "a b", "a" * 65, "", "   "],
)
def test_get_page_rejects_ids_that_would_reshape_the_url(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_page", {"page_id": bad_id})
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
    monkeypatch.setenv(BASE_URL_ENV, "https://proxy.test/v1/")
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"results": [], "has_more": False})
    )
    plugin.invoke_tool("list_users", {})
    assert http.calls[0]["url"] == "https://proxy.test/v1/users"


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"results": [], "has_more": False})
    )
    plugin.connect()
    plugin.invoke_tool("search", {})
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
        response=FakeResponse(
            200, {"id": "u1", "name": "Alice", "results": [], "has_more": False}
        ),
    )
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("search", {}),
        plugin.invoke_tool("list_users", {}),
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
            {
                "name": tool.name,
                "description": tool.description,
                "schema": tool.input_schema,
            }
            for tool in plugin.list_tools()
        ]
    )
    assert TOKEN not in blob
