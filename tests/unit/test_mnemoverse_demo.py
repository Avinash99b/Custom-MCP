"""Unit tests for the ``mnemoverse`` connector plugin.

The example module is imported directly from ``plugin_examples/mnemoverse`` and
driven with an in-memory storage/secret context. Every HTTP call is served by a
monkeypatched ``_request`` helper, so nothing touches the network.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import requests
from jsonschema import Draft202012Validator

from mcp_plugin_sdk import AuthMode, PluginContext, Status

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "mnemoverse"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_MNEMOVERSE_BASE_URL"
API_BASE = "https://mnemoverse.test/api/v1"
API_KEY = "mk_live_test_1234567890abcdef"
UUID1 = "550e8400-e29b-41d4-a716-446655440000"
UUID2 = "550e8400-e29b-41d4-a716-446655440001"
ROOM_ID = "room_01HZX9ABCDEFGHJKMNPQRSTVW"
INVITE_CODE = "mnvr_test_invite_123456"

TOOL_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("memory_write", {"content": "hello memory"}),
    ("memory_write_batch", {"items": [{"content": "hello batch"}]}),
    ("memory_read", {"query": "what happened"}),
    ("memory_list_recent", {}),
    ("memory_feedback", {"atom_ids": [UUID1], "outcome": 0.5}),
    ("memory_stats", {}),
    ("memory_graph", {"seeds": ["alpha"]}),
    ("memory_history", {"atom_id": UUID1}),
    ("memory_get_atom", {"atom_id": UUID1}),
    ("memory_delete_atom", {"atom_id": UUID1}),
    ("memory_list_domains", {}),
    ("memory_delete_domain", {"domain": "user:profile"}),
    ("memory_reset", {}),
    ("memory_create_room", {"name": "Shared room"}),
    ("memory_list_rooms", {}),
    ("memory_invite_to_room", {"room_id": ROOM_ID}),
    ("memory_list_room_invites", {"room_id": ROOM_ID}),
    ("memory_join_room", {"code": INVITE_CODE}),
    ("vault_list", {}),
    ("vault_retire_secret", {"alias": "db.password-1"}),
]

ALL_TOOL_NAMES = {"whoami", *(name for name, _ in TOOL_CALLS)}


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
    spec = importlib.util.spec_from_file_location(
        "mnemoverse_plugin_under_test", PLUGIN_PATH
    )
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
    module: Any, *, key: str | None = API_KEY
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if key is not None:
        secrets.set("core.api_key", key)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="mnemoverse",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/mnemoverse/oauth/callback",
    )
    return module.MnemoversePlugin(ctx), storage, secrets, logs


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
# Manifest, auth and tool surface
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "mnemoverse"
    assert parsed["display_name"] == "Mnemoverse"
    assert parsed["version"] == "1.0.0"
    assert parsed["entry"] == "plugin:MnemoversePlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "mnemoverse"
    assert manifest.display_name == "Mnemoverse"
    assert manifest.entry_class == "MnemoversePlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


def test_auth_methods_is_api_key_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.API_KEY]


def test_tool_names_are_unique_valid_and_complete(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    names = [tool.name for tool in plugin.list_tools()]
    assert len(names) == 21
    assert len(names) == len(set(names))
    assert set(names) == ALL_TOOL_NAMES
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)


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


def test_batch_item_schema_forbids_supersedes_and_enforces_cap(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    items_schema = tools["memory_write_batch"].input_schema["properties"]["items"]
    assert items_schema["maxItems"] == 100
    assert items_schema["minItems"] == 1
    item_schema = items_schema["items"]
    assert "supersedes" not in item_schema["properties"]
    assert item_schema["additionalProperties"] is False
    Draft202012Validator.check_schema(item_schema)


def test_read_schema_uses_openapi_enums(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    props = tools["memory_read"].input_schema["properties"]
    assert props["order_by"]["enum"] == ["relevance", "recency"]
    assert props["strategy"]["enum"] == [
        "auto",
        "precise",
        "multi_hop",
        "temporal",
        "exhaustive",
    ]
    recent_props = tools["memory_list_recent"].input_schema["properties"]
    assert recent_props["time_basis"]["enum"] == ["event", "added"]
    invite_props = tools["memory_invite_to_room"].input_schema["properties"]
    assert invite_props["scope"]["enum"] == ["read", "read_write"]


def test_tool_descriptions_mark_side_effects_and_invite_code(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in (
        "memory_write",
        "memory_write_batch",
        "memory_feedback",
        "memory_create_room",
        "memory_invite_to_room",
        "memory_join_room",
    ):
        assert "side effect" in tools[name].description.lower()
    invite_desc = tools["memory_invite_to_room"].description.lower()
    assert "one-time" in invite_desc
    assert "invite code" in invite_desc
    assert "not the api key" in invite_desc
    vault_desc = tools["vault_list"].description.lower()
    assert "value-free" in vault_desc
    assert "never returns secret values" in vault_desc


def test_destructive_deletion_tools_are_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in (
        "memory_delete_atom",
        "memory_delete_domain",
        "memory_reset",
        "vault_retire_secret",
    ):
        assert "DESTRUCTIVE" in tools[name].description.upper()
    atom_desc = tools["memory_delete_atom"].description.lower()
    assert "irreversible" in atom_desc
    assert "chain" in atom_desc
    domain_desc = tools["memory_delete_domain"].description.lower()
    assert "user%3aprofile" in domain_desc
    assert "skipped_secrets" in domain_desc
    retire_desc = tools["vault_retire_secret"].description.lower()
    assert "never a secret" in retire_desc or "never returns secret values" in retire_desc


def test_schema_validator_rejects_boundary_violations(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}

    def valid(name: str, args: dict[str, Any]) -> bool:
        return Draft202012Validator(tools[name].input_schema).is_valid(args)

    assert not valid("memory_write", {})
    assert not valid("memory_write", {"content": "ok", "extra": True})
    assert not valid("memory_write", {"content": "x" * 10001})
    assert not valid("memory_write", {"content": "ok", "supersedes": []})
    assert not valid("memory_write_batch", {"items": []})
    assert not valid("memory_write_batch", {"items": [{"content": "ok", "supersedes": [UUID1]}]})
    assert not valid(
        "memory_read", {"query": "q", "order_by": "newest"}
    )
    assert not valid("memory_read", {"query": "q", "top_k": 501})
    assert not valid("memory_graph", {"seeds": ["a"] * 21})
    assert not valid("memory_get_atom", {"atom_id": "not-a-uuid"})
    assert not valid("memory_delete_atom", {"atom_id": "not-a-uuid"})
    assert not valid("memory_delete_domain", {})
    assert not valid("memory_delete_domain", {"domain": ""})
    assert not valid("memory_delete_domain", {"domain": "d" * 101})
    assert not valid("memory_delete_domain", {"domain": "bad\ndomain"})
    assert not valid("memory_reset", {"confirm": True})
    assert not valid("vault_retire_secret", {"alias": "bad alias"})
    assert not valid("vault_retire_secret", {"alias": "a" * 201})
    assert not valid("vault_retire_secret", {"alias": ""})
    assert not valid("vault_list", {"include_retired": "yes"})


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
        (204, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (403, Status.AUTH_EXPIRED),
        (500, Status.ERROR),
        (503, Status.ERROR),
        (404, Status.ERROR),
        (429, Status.ERROR),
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
    assert call["url"] == f"{API_BASE}/memory/stats"
    assert call["headers"]["X-Api-Key"] == API_KEY
    assert 0 < call["timeout"] <= 5.0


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


@pytest.mark.parametrize("bad_key", ["", "   ", "mk_live_bad\r\nInjected: yes", "mk_live_bad\nx"])
def test_invalid_stored_key_is_treated_as_missing(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_key: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=bad_key)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    assert plugin.connect().status is Status.NOT_CONNECTED
    assert plugin.ping() is Status.NOT_CONNECTED
    who = plugin.invoke_tool("whoami", {})
    assert who.result is not None
    assert who.result["credential_present"] is False
    assert who.result["connected"] is False
    result = plugin.invoke_tool("memory_stats", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


# ---------------------------------------------------------------------------
# whoami
# ---------------------------------------------------------------------------


def test_whoami_reports_presence_and_live_connection_without_key_value(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"total_atoms": 3}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result == {
        "mode": "api_key",
        "credential_present": True,
        "connected": True,
        "base_url": API_BASE,
    }
    assert API_KEY not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/memory/stats"
    assert http.calls[0]["headers"]["X-Api-Key"] == API_KEY


def test_whoami_connected_false_when_probe_fails(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(401, {"code": "UNAUTHORIZED"}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["credential_present"] is True
    assert result.result["connected"] is False
    assert result.result["base_url"] == API_BASE


def test_whoami_without_key_makes_no_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["credential_present"] is False
    assert result.result["connected"] is False
    assert result.result["mode"] == "api_key"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_memory_write_builds_body_and_returns_safe_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "stored": True,
        "atom_id": UUID1,
        "importance": 0.8,
        "reason": "stored",
        "duplicate_of": None,
        "superseded": [UUID2],
        "secret_value": "UPSTREAM_INTERNAL",
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "memory_write",
        {
            "content": "remember this",
            "concepts": ["alpha", "beta"],
            "domain": "project:z",
            "fingerprint": "fp-1",
            "metadata": {"k": "v"},
            "external_ref": "ref-1",
            "supersedes": [UUID2],
            "occurred_at": "2026-01-02T03:04:05Z",
            "author": {"agent_name": "Test Agent", "is_external": False},
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["stored"] is True
    assert result.result["atom_id"] == UUID1
    assert result.result["importance"] == 0.8
    assert result.result["superseded"] == [UUID2]
    assert "secret_value" not in result.result
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/memory/write"
    assert call["headers"]["X-Api-Key"] == API_KEY
    assert call["json"]["content"] == "remember this"
    assert call["json"]["domain"] == "project:z"
    assert call["json"]["supersedes"] == [UUID2]
    assert call["json"]["author"] == {"agent_name": "Test Agent", "is_external": False}
    assert call["json"]["occurred_at"] == "2026-01-02T03:04:05Z"


def test_memory_write_duplicate_refusal_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {
                "stored": False,
                "atom_id": None,
                "importance": 0.0,
                "reason": "exact_duplicate",
                "duplicate_of": UUID1,
            },
        ),
    )
    result = plugin.invoke_tool("memory_write", {"content": "dup"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["stored"] is False
    assert result.result["reason"] == "exact_duplicate"
    assert result.result["duplicate_of"] == UUID1


def test_memory_write_batch_sends_idempotency_header_and_sanitizes_results(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "total_count": 2,
        "stored_count": 1,
        "results": [
            {
                "index": 0,
                "stored": True,
                "atom_id": UUID1,
                "importance": 0.7,
                "reason": "stored",
                "error": None,
                "duplicate_of": None,
                "sealed_value": "SHOULD_NOT_LEAK",
            },
            {
                "index": 1,
                "stored": False,
                "reason": "exact_duplicate",
                "error": "raw upstream prose should not be echoed",
            },
            "not-a-dict",
        ],
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "memory_write_batch",
        {
            "items": [{"content": "one"}, {"content": "two", "concepts": ["c"]}],
            "idempotency_key": "batch-key_1",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["total_count"] == 2
    assert result.result["stored_count"] == 1
    assert len(result.result["results"]) == 2
    assert result.result["results"][0]["atom_id"] == UUID1
    assert "sealed_value" not in result.result["results"][0]
    assert result.result["results"][1]["error"] is None
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/memory/write-batch"
    assert call["headers"]["Idempotency-Key"] == "batch-key_1"
    assert call["json"] == {"items": [{"content": "one"}, {"content": "two", "concepts": ["c"]}]}


def test_memory_write_batch_keeps_safe_error_code(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {
                "total_count": 1,
                "stored_count": 0,
                "results": [{"index": 0, "stored": False, "error": "VALIDATION_ERROR"}],
            },
        ),
    )
    result = plugin.invoke_tool("memory_write_batch", {"items": [{"content": "x"}]})
    assert result.ok is True
    assert result.result is not None
    assert result.result["results"][0]["error"] == "VALIDATION_ERROR"
    assert "Idempotency-Key" not in http.calls[0]["headers"]


def test_memory_read_defaults_and_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "items": [{"atom_id": UUID1, "content": "hit", "relevance": 0.9}],
        "episodic_hit": False,
        "query_concepts": ["alpha"],
        "expanded_concepts": ["beta"],
        "search_time_ms": 4.2,
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "memory_read",
        {
            "query": "needle",
            "domain": "arc",
            "fingerprint": "fp",
            "concepts": ["alpha"],
            "concept": "alpha",
            "include_history": True,
            "diversity": 0.25,
            "order_by": "recency",
            "since": "2026-01-01T00:00:00Z",
            "until": "2026-01-02T00:00:00Z",
            "exclude_author": "principal-1",
            "strategy": "multi_hop",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"][0]["atom_id"] == UUID1
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/memory/read"
    body = call["json"]
    assert body["query"] == "needle"
    assert body["top_k"] == 10
    assert body["min_relevance"] == 0.3
    assert body["include_associations"] is True
    assert body["include_history"] is True
    assert body["diversity"] == 0.25
    assert body["order_by"] == "recency"
    assert body["domain"] == "arc"
    assert body["fingerprint"] == "fp"
    assert body["concepts"] == ["alpha"]
    assert body["concept"] == "alpha"
    assert body["since"] == "2026-01-01T00:00:00Z"
    assert body["until"] == "2026-01-02T00:00:00Z"
    assert body["exclude_author"] == "principal-1"
    assert body["strategy"] == "multi_hop"


def test_memory_read_clamps_top_k(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"items": []})
    )
    result = plugin.invoke_tool("memory_read", {"query": "q", "top_k": 999})
    assert result.ok is True
    assert http.calls[0]["json"]["top_k"] == example.MAX_TOP_K


def test_memory_list_recent_returns_safe_next_cursor(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "items": [{"atom_id": UUID1, "content": "recent", "domain": "general"}],
        "next_cursor": "abc_123=-",
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "memory_list_recent",
        {
            "domain": "arc",
            "time_basis": "added",
            "limit": 5,
            "cursor": "prev_1",
            "concept": "alpha",
            "include_history": True,
            "since": "2026-01-01T00:00:00+00:00",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["next_cursor"] == "abc_123=-"
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/memory/recent"
    body = call["json"]
    assert body["time_basis"] == "added"
    assert body["limit"] == 5
    assert body["cursor"] == "prev_1"
    assert body["concept"] == "alpha"
    assert body["include_history"] is True
    assert body["domain"] == "arc"
    assert body["since"] == "2026-01-01T00:00:00+00:00"


def test_memory_list_recent_defaults_and_unsafe_cursor_dropped(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"items": [], "next_cursor": "bad cursor!"}),
    )
    result = plugin.invoke_tool("memory_list_recent", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["next_cursor"] is None
    call_http = _install(
        monkeypatch, example, response=FakeResponse(200, {"items": []})
    )
    plugin.invoke_tool("memory_list_recent", {"limit": 500})
    assert call_http.calls[0]["json"]["limit"] == example.MAX_LIST_LIMIT
    assert call_http.calls[0]["json"]["time_basis"] == "event"


def test_memory_feedback_posts_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, {"updated_count": 1, "avg_valence": 0.5, "coactivation_edges": 2}
        ),
    )
    result = plugin.invoke_tool(
        "memory_feedback",
        {
            "atom_ids": [UUID1, UUID2],
            "outcome": -0.25,
            "concepts": ["alpha"],
            "query_concepts": ["beta"],
            "domain": "arc",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["updated_count"] == 1
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/memory/feedback"
    assert call["json"] == {
        "atom_ids": [UUID1, UUID2],
        "outcome": -0.25,
        "concepts": ["alpha"],
        "query_concepts": ["beta"],
        "domain": "arc",
    }


def test_memory_stats_gets_stats(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"total_atoms": 7, "domains": ["general"], "avg_valence": 0.1}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("memory_stats", {})
    assert result.ok is True
    assert result.result == payload
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == f"{API_BASE}/memory/stats"


def test_memory_graph_builds_body(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"nodes": [], "edges": [], "truncated": False, "min_weight_applied": 0.0}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "memory_graph",
        {
            "seeds": ["alpha", "beta"],
            "depth": 2,
            "domain": f"xroom:{ROOM_ID}",
            "min_weight": 0.1,
            "limit": 50,
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/memory/graph"
    assert call["json"] == {
        "seeds": ["alpha", "beta"],
        "depth": 2,
        "domain": f"xroom:{ROOM_ID}",
        "min_weight": 0.1,
        "limit": 50,
    }


def test_memory_graph_defaults_and_limit_clamp(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, {"nodes": [], "edges": [], "truncated": False, "min_weight_applied": 0}
        ),
    )
    result = plugin.invoke_tool("memory_graph", {"seeds": ["alpha"], "limit": 900})
    assert result.ok is True
    assert http.calls[0]["json"]["depth"] == 1
    assert http.calls[0]["json"]["limit"] == example.MAX_GRAPH_LIMIT


def test_memory_history_quotes_and_passes_domain(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"atom_id": UUID1, "revisions": [], "dangling": [], "truncated": False}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "memory_history", {"atom_id": UUID1, "domain": f"xroom:{ROOM_ID}"}
    )
    assert result.ok is True
    assert result.result == payload
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/memory/atoms/{UUID1}/chain"
    assert call["params"] == {"domain": f"xroom:{ROOM_ID}"}


def test_memory_get_atom_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"id": UUID1, "content": "x"})
    )
    result = plugin.invoke_tool("memory_get_atom", {"atom_id": UUID1})
    assert result.ok is True
    assert result.result == {"id": UUID1, "content": "x"}
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == f"{API_BASE}/memory/atoms/{UUID1}"


def test_memory_list_domains_dict_and_list(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"domains": ["arc", "general"]})
    )
    result = plugin.invoke_tool("memory_list_domains", {})
    assert result.ok is True
    assert result.result == {"domains": ["arc", "general"]}
    assert http.calls[0]["url"] == f"{API_BASE}/memory/domains"

    http2 = _install(monkeypatch, example, response=FakeResponse(200, ["a", "b"]))
    result2 = plugin.invoke_tool("memory_list_domains", {})
    assert result2.ok is True
    assert result2.result == {"domains": ["a", "b"], "count": 2}
    assert http2.calls[0]["method"] == "GET"


def test_memory_create_room_posts_name_and_description(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "room_id": ROOM_ID,
        "address": f"xroom:{ROOM_ID}",
        "name": "Team room",
        "next_steps": "write with the address",
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "memory_create_room", {"name": "Team room", "description": "share notes"}
    )
    assert result.ok is True
    assert result.result == payload
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/memory/rooms"
    assert call["json"] == {"name": "Team room", "description": "share notes"}


def test_memory_list_rooms_returns_rooms(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    rooms = [{"room_id": ROOM_ID, "name": "Team room", "role": "owner"}]
    http = _install(monkeypatch, example, response=FakeResponse(200, rooms))
    result = plugin.invoke_tool("memory_list_rooms", {})
    assert result.ok is True
    assert result.result == {"rooms": rooms, "count": 1}
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == f"{API_BASE}/memory/rooms"


def test_memory_invite_to_room_defaults_and_returns_code(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "invite_id": "inv_1",
        "code": INVITE_CODE,
        "room_address": f"xroom:{ROOM_ID}",
        "scope": "read_write",
        "expires_at": "2026-01-09T00:00:00Z",
        "join_url": "https://example.test/join",
        "share_message": "join us",
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("memory_invite_to_room", {"room_id": ROOM_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["code"] == INVITE_CODE
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/memory/rooms/{ROOM_ID}/invites"
    assert call["json"] == {"scope": "read_write", "expires_in_days": 7, "max_uses": 1}


def test_memory_invite_to_room_custom_options(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"code": INVITE_CODE})
    )
    result = plugin.invoke_tool(
        "memory_invite_to_room",
        {
            "room_id": ROOM_ID,
            "scope": "read",
            "expires_in_days": 30,
            "max_uses": 10,
        },
    )
    assert result.ok is True
    assert http.calls[0]["json"] == {
        "scope": "read",
        "expires_in_days": 30,
        "max_uses": 10,
    }


def test_memory_list_room_invites_returns_invites(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    invites = [{"invite_id": "inv_1", "scope": "read", "uses": 0}]
    http = _install(monkeypatch, example, response=FakeResponse(200, invites))
    result = plugin.invoke_tool("memory_list_room_invites", {"room_id": ROOM_ID})
    assert result.ok is True
    assert result.result == {"invites": invites, "count": 1}
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == f"{API_BASE}/memory/rooms/{ROOM_ID}/invites"


def test_memory_join_room_posts_code(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "room_id": ROOM_ID,
        "address": f"xroom:{ROOM_ID}",
        "name": "Team room",
        "scope": "read",
        "already_member": False,
        "next_steps": "use the address",
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("memory_join_room", {"code": INVITE_CODE})
    assert result.ok is True
    assert result.result == payload
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/memory/rooms/join"
    assert call["json"] == {"code": INVITE_CODE}


def test_vault_list_strips_values_and_unknown_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "secrets": [
            {
                "alias": "db-password",
                "context": "postgres login",
                "created_at": "2026-01-01T00:00:00Z",
                "concepts": ["db", 7],
                "retired_at": None,
                "value": "SUPER_SECRET_VALUE",
                "sealed_secret_b64": "SEALED_SECRET_VALUE",
                "sealed_value": "ANOTHER_SECRET",
            },
            "not-a-dict",
        ]
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("vault_list", {"include_retired": True})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["secrets"] == [
        {
            "alias": "db-password",
            "context": "postgres login",
            "created_at": "2026-01-01T00:00:00Z",
            "concepts": ["db"],
            "retired_at": None,
        }
    ]
    serialized = json.dumps(result.result)
    assert "SUPER_SECRET_VALUE" not in serialized
    assert "SEALED_SECRET_VALUE" not in serialized
    assert "ANOTHER_SECRET" not in serialized
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == f"{API_BASE}/vault/secrets"
    assert http.calls[0]["params"] == {"include_retired": True}


def test_vault_list_defaults_include_retired_omitted(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"secrets": []}))
    result = plugin.invoke_tool("vault_list", {})
    assert result.ok is True
    assert result.result == {"secrets": [], "count": 0}
    assert http.calls[0]["params"] is None


# ---------------------------------------------------------------------------
# Destructive deletion tools
# ---------------------------------------------------------------------------


def test_memory_delete_atom_deletes_by_uuid(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "deleted": 1,
        "history_destroyed": True,
        "superseded_predecessors_left_hidden": [UUID2],
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("memory_delete_atom", {"atom_id": UUID1})
    assert result.ok is True
    assert result.result == payload
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/memory/atoms/{UUID1}"
    assert call["headers"]["X-Api-Key"] == API_KEY
    assert call["json"] is None
    assert 0 < call["timeout"] < 60
    assert API_KEY not in json.dumps(result.result)


def test_memory_delete_domain_encodes_colon_in_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "deleted": 5,
        "skipped_secrets": 2,
        "superseded_predecessors_left_hidden_count": 1,
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("memory_delete_domain", {"domain": "user:profile"})
    assert result.ok is True
    assert result.result == payload
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/memory/domain/user%3Aprofile"
    assert call["headers"]["X-Api-Key"] == API_KEY
    assert call["json"] is None
    assert 0 < call["timeout"] < 60


def test_memory_delete_domain_encodes_other_path_characters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"deleted": 0})
    )
    result = plugin.invoke_tool("memory_delete_domain", {"domain": "team/a b"})
    assert result.ok is True
    assert http.calls[0]["url"] == f"{API_BASE}/memory/domain/team%2Fa%20b"


def test_memory_reset_deletes_everything(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"deleted": 12, "links_deleted": 4, "fingerprints_deleted": 2}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("memory_reset", {})
    assert result.ok is True
    assert result.result == payload
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/memory/reset"
    assert call["headers"]["X-Api-Key"] == API_KEY
    assert call["json"] is None
    assert 0 < call["timeout"] < 60


def test_memory_reset_disabled_403_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(403, {"code": "RESET_DISABLED", "message": "disabled"}),
    )
    result = plugin.invoke_tool("memory_reset", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert result.error.retryable is False


def test_vault_retire_secret_returns_only_safe_metadata(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    alias = "db.password_1-test"
    payload = {
        "alias": alias,
        "atom_id": UUID1,
        "retired_at": "2026-01-01T00:00:00Z",
        "value": "SECRET_VALUE_MUST_NOT_LEAK",
        "sealed_secret_b64": "SEALED_SECRET_MUST_NOT_LEAK",
        "sealed_value": "ANOTHER_SECRET",
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("vault_retire_secret", {"alias": alias})
    assert result.ok is True
    assert result.result == {
        "alias": alias,
        "atom_id": UUID1,
        "retired_at": "2026-01-01T00:00:00Z",
    }
    serialized = json.dumps(result.result)
    assert "SECRET_VALUE_MUST_NOT_LEAK" not in serialized
    assert "SEALED_SECRET_MUST_NOT_LEAK" not in serialized
    assert "ANOTHER_SECRET" not in serialized
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/vault/secrets/by-alias/{alias}"
    assert call["headers"]["X-Api-Key"] == API_KEY
    assert call["json"] is None
    assert 0 < call["timeout"] < 60


@pytest.mark.parametrize(
    "bad_domain",
    [
        "",
        "   ",
        "d" * 101,
        "bad\r\ndomain",
        "bad\ndomain",
        "bad\x00domain",
        "bad\tdomain",
        "bad\x7fdomain",
    ],
)
def test_memory_delete_domain_rejects_invalid_domains_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_domain: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("memory_delete_domain", {"domain": bad_domain})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_alias",
    [
        "",
        "a" * 201,
        "has space",
        "bad/alias",
        "bad:alias",
        "bad\r\nalias",
        "bad\x00alias",
        "alias%20",
    ],
)
def test_vault_retire_secret_rejects_invalid_alias_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_alias: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("vault_retire_secret", {"alias": bad_alias})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("memory_delete_atom", {"atom_id": UUID1}),
        ("memory_delete_domain", {"domain": "user:profile"}),
        ("memory_reset", {}),
        ("vault_retire_secret", {"alias": "db.password-1"}),
    ],
)
def test_delete_tools_status_branches(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    for status_code, code, retryable in (
        (401, "auth_expired", False),
        (403, "auth_expired", False),
        (404, "not_found", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
    ):
        http = _install(
            monkeypatch,
            example,
            response=FakeResponse(
                status_code,
                {"code": "VALIDATION_ERROR", "message": "UPSTREAM_RAW_PROSE"},
            ),
        )
        result = plugin.invoke_tool(name, args)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == code
        assert result.error.retryable is retryable
        assert "UPSTREAM_RAW_PROSE" not in result.error.message
        call = http.calls[0]
        assert call["method"] == "DELETE"
        assert call["headers"]["X-Api-Key"] == API_KEY
        assert 0 < call["timeout"] < 60


# ---------------------------------------------------------------------------
# Error mapping across every non-whoami tool
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "args"), TOOL_CALLS)
@pytest.mark.parametrize(
    ("status_code", "code", "retryable"),
    [
        (401, "auth_expired", False),
        (403, "auth_expired", False),
        (404, "not_found", False),
        (409, "upstream_error", False),
        (422, "upstream_error", False),
        (400, "upstream_error", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
        (503, "upstream_unavailable", True),
    ],
)
def test_status_mapping_for_every_tool(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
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
            {"code": "VALIDATION_ERROR", "message": "RAW_UPSTREAM_PROSE_SHOULD_NOT_ECHO"},
        ),
    )
    result = plugin.invoke_tool(name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    if status_code in (400, 409, 422):
        assert "VALIDATION_ERROR" in result.error.message
    assert "RAW_UPSTREAM_PROSE_SHOULD_NOT_ECHO" not in result.error.message


@pytest.mark.parametrize(("name", "args"), TOOL_CALLS)
def test_timeout_maps_to_retryable_upstream_unavailable_for_every_tool(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool(name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(("name", "args"), TOOL_CALLS)
def test_connection_error_maps_to_retryable_upstream_unavailable_for_every_tool(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.ConnectionError("down"))
    result = plugin.invoke_tool(name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(("name", "args"), TOOL_CALLS)
def test_malformed_json_maps_to_retryable_upstream_unavailable_for_every_tool(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool(name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(("name", "args"), TOOL_CALLS)
def test_valid_tool_call_sends_key_header_and_finite_timeout(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, exc=requests.Timeout("stop"))
    plugin.invoke_tool(name, args)
    assert http.calls
    call = http.calls[0]
    assert call["headers"]["X-Api-Key"] == API_KEY
    assert call["url"].startswith(API_BASE)
    assert API_KEY not in call["url"]
    assert call["params"] is None or API_KEY not in json.dumps(call["params"])
    assert isinstance(call["timeout"], (int, float))
    assert 0 < call["timeout"] < 60


def test_tool_without_key_is_auth_expired_and_makes_no_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, args in TOOL_CALLS:
        plugin, _, _, _ = _make_plugin(example, key=None)
        http = _install(monkeypatch, example, response=FakeResponse(200, {}))
        result = plugin.invoke_tool(name, args)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "auth_expired"
        assert http.calls == []


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("missing_tool", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


def test_invalid_args_container_returns_invalid_arguments(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    bad_args: Any = "not-a-dict"
    result = plugin.invoke_tool("memory_stats", bad_args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"


# ---------------------------------------------------------------------------
# Defensive validation (no network on rejected arguments)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("whoami", {"extra": True}),
        ("memory_write", {"content": "ok", "extra": True}),
        ("memory_read", {"query": "q", "extra": True}),
        ("memory_graph", {"seeds": ["a"], "extra": True}),
        ("memory_get_atom", {"atom_id": UUID1, "extra": True}),
        ("memory_delete_atom", {"atom_id": UUID1, "extra": True}),
        ("memory_delete_domain", {"domain": "arc", "extra": True}),
        ("memory_reset", {"force": True}),
        ("vault_retire_secret", {"alias": "db", "extra": True}),
        ("vault_list", {"extra": True}),
    ],
)
def test_extra_properties_rejected_without_http(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("memory_write", {}),
        ("memory_write_batch", {}),
        ("memory_read", {}),
        ("memory_feedback", {"atom_ids": [UUID1]}),
        ("memory_feedback", {"outcome": 0.5}),
        ("memory_graph", {}),
        ("memory_history", {}),
        ("memory_get_atom", {}),
        ("memory_delete_atom", {}),
        ("memory_delete_domain", {}),
        ("vault_retire_secret", {}),
        ("memory_create_room", {}),
        ("memory_invite_to_room", {}),
        ("memory_list_room_invites", {}),
        ("memory_join_room", {}),
    ],
)
def test_missing_required_arguments_rejected_without_http(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_uuid", ["", "not-a-uuid", "550e8400-e29b-41d4-a716", "../etc/passwd", "1" * 36]
)
@pytest.mark.parametrize(
    "tool", ["memory_get_atom", "memory_history", "memory_delete_atom"]
)
def test_uuid_path_tools_reject_invalid_uuid(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    bad_uuid: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(tool, {"atom_id": bad_uuid})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_room", ["", "../etc", "room/1", "room id", "a" * 129, "-bad"])
@pytest.mark.parametrize("tool", ["memory_invite_to_room", "memory_list_room_invites"])
def test_room_tools_reject_invalid_room_id(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    bad_room: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(tool, {"room_id": bad_room})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_code",
    ["", "   ", "mnvr_x\r\nX-Injected: 1", "mnvr_x\ny", "c" * 201],
)
def test_join_room_rejects_invalid_code(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_code: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("memory_join_room", {"code": bad_code})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_domain", ["", "d" * 101])
def test_memory_write_rejects_invalid_domain(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_domain: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "memory_write", {"content": "ok", "domain": bad_domain}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_supersedes_with_xroom_domain_rejected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "memory_write",
        {
            "content": "ok",
            "domain": f"xroom:{ROOM_ID}",
            "supersedes": [UUID1],
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_supersedes_rejects_duplicates_and_bad_ids_and_length(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    cases = [
        [UUID1, UUID1],
        ["not-a-uuid"],
        [UUID1] * 33,
        [],
    ]
    long_case = [f"550e8400-e29b-41d4-a716-{index:012d}" for index in range(33)]
    cases.append(long_case)
    for supersedes in cases:
        result = plugin.invoke_tool(
            "memory_write", {"content": "ok", "supersedes": supersedes}
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_batch_rejects_supersedes_inside_item(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "memory_write_batch",
        {"items": [{"content": "ok", "supersedes": [UUID1]}]},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_batch_item_count_bounds(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    for items in ([], [{"content": "x"}] * 101, "not-a-list"):
        result = plugin.invoke_tool("memory_write_batch", {"items": items})
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_metadata_size_and_serializability_checked(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    for metadata in (
        {"blob": "x" * 70_000},
        {"bad": float("nan")},
        {"bad": object()},
        ["not", "an", "object"],
    ):
        result = plugin.invoke_tool(
            "memory_write", {"content": "ok", "metadata": metadata}
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_external_ref_secret_namespace_rejected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "memory_write", {"content": "ok", "external_ref": "secret:db-password"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_key",
    [
        "abc\r\nX-Injected: yes",
        "abc\ndef",
        "",
        "k" * 241,
        "has space",
        "bad/key",
    ],
)
def test_idempotency_key_validation_no_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_key: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "memory_write_batch",
        {"items": [{"content": "ok"}], "idempotency_key": bad_key},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_time",
    ["", "yesterday", "2026-13-40T99:00:00Z", "2026-01-01", "2026-01-01 12:00:00Z"],
)
def test_iso_timestamps_rejected_defensively(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_time: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    for name, args in (
        ("memory_write", {"content": "ok", "occurred_at": bad_time}),
        ("memory_read", {"query": "q", "since": bad_time}),
        ("memory_list_recent", {"until": bad_time}),
    ):
        result = plugin.invoke_tool(name, args)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_author_validation_limits_fields_and_types(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    bad_authors: list[Any] = [
        "not-an-object",
        {"principal": "me", "unknown": "x"},
        {"principal": 123},
        {"is_external": "yes"},
        {"agent_name": "a" * 501},
        {"agent_name": "bad\x00name"},
    ]
    for author in bad_authors:
        result = plugin.invoke_tool(
            "memory_write", {"content": "ok", "author": author}
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("memory_write", {"content": ""}),
        ("memory_write", {"content": "x" * 10001}),
        ("memory_write", {"content": "ok", "concepts": "not-a-list"}),
        ("memory_write", {"content": "ok", "concepts": ["c"] * 257}),
        ("memory_write", {"content": "ok", "fingerprint": "f" * 513}),
        ("memory_write", {"content": "ok", "external_ref": "r" * 256}),
        ("memory_read", {"query": ""}),
        ("memory_read", {"query": "x" * 5001}),
        ("memory_read", {"query": "q", "top_k": 0}),
        ("memory_read", {"query": "q", "top_k": True}),
        ("memory_read", {"query": "q", "min_relevance": 1.5}),
        ("memory_read", {"query": "q", "diversity": -0.1}),
        ("memory_read", {"query": "q", "order_by": "newest"}),
        ("memory_read", {"query": "q", "strategy": "magic"}),
        ("memory_read", {"query": "q", "concepts": ["c"] * 51}),
        ("memory_read", {"query": "q", "concept": "   "}),
        ("memory_read", {"query": "q", "concept": "c" * 201}),
        ("memory_read", {"query": "q", "include_associations": "yes"}),
        ("memory_list_recent", {"time_basis": "created"}),
        ("memory_list_recent", {"limit": 0}),
        ("memory_list_recent", {"limit": True}),
        ("memory_list_recent", {"cursor": "bad cursor!"}),
        ("memory_list_recent", {"concept": "   "}),
        ("memory_feedback", {"atom_ids": [], "outcome": 0.5}),
        ("memory_feedback", {"atom_ids": ["bad"], "outcome": 0.5}),
        ("memory_feedback", {"atom_ids": [UUID1], "outcome": 1.1}),
        ("memory_feedback", {"atom_ids": [UUID1], "outcome": -1.1}),
        ("memory_feedback", {"atom_ids": [UUID1], "outcome": "high"}),
        ("memory_feedback", {"atom_ids": [UUID1] * 101, "outcome": 0.5}),
        ("memory_graph", {"seeds": []}),
        ("memory_graph", {"seeds": [""]}),
        ("memory_graph", {"seeds": ["a"] * 21}),
        ("memory_graph", {"seeds": ["a" * 201]}),
        ("memory_graph", {"seeds": ["a"], "depth": 0}),
        ("memory_graph", {"seeds": ["a"], "depth": 4}),
        ("memory_graph", {"seeds": ["a"], "min_weight": -0.1}),
        ("memory_graph", {"seeds": ["a"], "limit": 0}),
        ("memory_create_room", {"name": ""}),
        ("memory_create_room", {"name": "   "}),
        ("memory_create_room", {"name": "n" * 201}),
        ("memory_create_room", {"name": "ok", "description": "d" * 2001}),
        ("memory_invite_to_room", {"room_id": ROOM_ID, "scope": "admin"}),
        ("memory_invite_to_room", {"room_id": ROOM_ID, "expires_in_days": 0}),
        ("memory_invite_to_room", {"room_id": ROOM_ID, "expires_in_days": 91}),
        ("memory_invite_to_room", {"room_id": ROOM_ID, "max_uses": 0}),
        ("memory_invite_to_room", {"room_id": ROOM_ID, "max_uses": 1001}),
        ("memory_invite_to_room", {"room_id": ROOM_ID, "max_uses": True}),
        ("memory_delete_domain", {"domain": "bad\r\ndomain"}),
        ("memory_delete_domain", {"domain": "bad\x7fdomain"}),
        ("vault_retire_secret", {"alias": "bad alias"}),
        ("vault_retire_secret", {"alias": "bad:alias"}),
        ("memory_reset", {"extra": True}),
        ("vault_list", {"include_retired": 1}),
    ],
)
def test_defensive_argument_validation_makes_no_http(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_memory_history_domain_rejects_nul_and_crlf(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    for domain in ("bad\x00domain", "bad\r\ndomain", "d" * 101):
        result = plugin.invoke_tool(
            "memory_history", {"atom_id": UUID1, "domain": domain}
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_unsupported_upstream_error_code_not_echoed(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            400,
            {"code": "not a safe code " + API_KEY, "message": "secret prose " + API_KEY},
        ),
    )
    result = plugin.invoke_tool("memory_stats", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert API_KEY not in result.error.message
    assert "secret prose" not in result.error.message


# ---------------------------------------------------------------------------
# Environment, timeout, lifecycle and leakage
# ---------------------------------------------------------------------------


def test_base_url_env_override_is_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    monkeypatch.setenv(BASE_URL_ENV, "https://mnemoverse.internal/api/v1")
    plugin.invoke_tool("memory_stats", {})
    assert http.calls[0]["url"] == "https://mnemoverse.internal/api/v1/memory/stats"
    monkeypatch.setenv(BASE_URL_ENV, "https://other.internal/api/v1/")
    plugin.invoke_tool("memory_stats", {})
    assert http.calls[1]["url"] == "https://other.internal/api/v1/memory/stats"


def test_base_url_default_when_env_missing(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    monkeypatch.delenv(BASE_URL_ENV, raising=False)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    plugin.invoke_tool("memory_stats", {})
    assert http.calls[0]["url"] == (
        "https://core.mnemoverse.com/api/v1/memory/stats"
    )


def test_all_http_calls_use_finite_timeout_and_key_header(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"items": []}))
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("whoami", {})
    plugin.invoke_tool("memory_stats", {})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60
        assert call["headers"]["X-Api-Key"] == API_KEY
        assert call["method"] in ("GET", "POST")


def test_http_helper_uses_finite_timeout_and_headers(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[dict[str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> FakeResponse:
        captured.append({"method": method, "url": url, **kwargs})
        return FakeResponse(200, {})

    monkeypatch.setattr(example.requests, "request", fake_request)
    response = example._request(
        "GET", "https://example.test/x", headers={"X-Api-Key": "k"}, timeout=7.5
    )
    assert response.status_code == 200
    assert captured[0]["timeout"] == 7.5
    assert captured[0]["headers"] == {"X-Api-Key": "k"}


def test_no_account_state_cached_on_self_and_methods_are_sync(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert set(vars(plugin)) == {"ctx"}
    for method_name in (
        "auth_methods",
        "list_tools",
        "connect",
        "ping",
        "invoke_tool",
    ):
        assert not inspect.iscoroutinefunction(getattr(plugin, method_name))
    for name, _ in TOOL_CALLS:
        handler = getattr(plugin, f"_tool_{name}")
        assert not inspect.iscoroutinefunction(handler)
    assert not inspect.iscoroutinefunction(plugin._probe)
    for attr_name in dir(example):
        attr = getattr(example, attr_name)
        if inspect.isfunction(attr):
            assert not inspect.iscoroutinefunction(attr)


def test_no_async_defs_in_module_source() -> None:
    source = PLUGIN_PATH.read_text(encoding="utf-8")
    assert re.search(r"^\s*async\s+def\b", source, re.MULTILINE) is None


def test_no_api_key_material_in_results_logs_descriptions_schemas_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    payload = {
        "stored": True,
        "atom_id": UUID1,
        "importance": 0.5,
        "reason": "stored",
        "items": [{"atom_id": UUID1, "content": "hello"}],
        "next_cursor": "cursor_1",
        "results": [{"index": 0, "stored": True, "atom_id": UUID1}],
        "total_count": 1,
        "stored_count": 1,
        "updated_count": 1,
        "avg_valence": 0.1,
        "total_atoms": 1,
        "nodes": [],
        "edges": [],
        "truncated": False,
        "min_weight_applied": 0.0,
        "revisions": [],
        "atom_id_chain": UUID1,
        "domains": ["general"],
        "room_id": ROOM_ID,
        "address": f"xroom:{ROOM_ID}",
        "name": "Room",
        "next_steps": "use it",
        "invite_id": "inv_1",
        "code": INVITE_CODE,
        "room_address": f"xroom:{ROOM_ID}",
        "scope": "read_write",
        "expires_at": None,
        "join_url": "https://example.test/join",
        "share_message": "join",
        "already_member": False,
        "secrets": [
            {
                "alias": "a",
                "context": "c",
                "created_at": "2026-01-01T00:00:00Z",
                "concepts": [],
                "retired_at": None,
            }
        ],
        "episodic_hit": False,
        "query_concepts": [],
        "expanded_concepts": [],
        "search_time_ms": 1.0,
    }
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    results = [plugin.invoke_tool("whoami", {})]
    for name, args in TOOL_CALLS:
        results.append(plugin.invoke_tool(name, args))
    serialized_results = json.dumps(
        [
            {
                "result": item.result,
                "error": item.error.message if item.error else None,
            }
            for item in results
        ]
    )
    assert API_KEY not in serialized_results
    tools_blob = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert API_KEY not in tools_blob
    assert API_KEY not in " ".join(message for _, message in logs)
    assert API_KEY not in json.dumps(storage.values)
    assert str(storage.values) == "{}"
    assert storage.values == {}
    assert secrets.values == {"core.api_key": API_KEY}
    assert API_KEY not in json.dumps(results[0].result)


def test_api_key_not_in_schema_or_description_before_storage(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example, key=None)
    _install(monkeypatch, example, response=FakeResponse(200, {}))
    for name, args in TOOL_CALLS:
        plugin.invoke_tool(name, args)
    plugin.list_tools()
    blob = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert API_KEY not in blob
    assert logs == []
    assert storage.values == {}
    assert secrets.values == {}


def test_probe_failure_does_not_leak_upstream_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            500, {"code": "INTERNAL", "message": f"leaked {API_KEY}"}
        ),
    )
    result = plugin.invoke_tool("memory_stats", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True
    assert API_KEY not in result.error.message
    assert "leaked" not in result.error.message
