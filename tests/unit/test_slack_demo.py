"""Unit tests for the ``slack`` connector plugin.

The module is imported directly from ``plugin_examples/slack`` and driven with an
in-memory storage/secret context. Every HTTP call is served by a monkeypatched
``_request`` helper, so nothing touches the network.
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "slack"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_SLACK_BASE_URL"
BASE_URL = "https://slack.test/api"

TOOL_NAME_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")

EXPECTED_TOOLS = {
    "whoami",
    "post_message",
    "reply_in_thread",
    "update_message",
    "delete_message",
    "list_channels",
    "get_channel",
    "create_channel",
    "get_channel_history",
    "get_thread_replies",
    "list_users",
    "get_user",
    "get_user_profile",
    "open_conversation",
    "add_reaction",
    "remove_reaction",
    "list_files",
    "get_file_info",
    "get_permalink",
    "set_channel_topic",
    "invite_user",
    "list_usergroups",
}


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

    def __init__(self, status_code: int, payload: Any = None, *, json_raises: bool = False) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_raises = json_raises

    def json(self) -> Any:
        if self._json_raises:
            raise ValueError("no json body")
        return self._payload


class RecordingHttp:
    """A monkeypatched ``_request`` that records every Slack call."""

    def __init__(
        self, response: FakeResponse | None = None, exc: BaseException | None = None
    ) -> None:
        self.response = response
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        method_name: str,
        payload: dict[str, Any],
        *,
        token: str,
        timeout: float = 20.0,
    ) -> FakeResponse:
        self.calls.append(
            {
                "method": method_name,
                "payload": payload,
                "token": token,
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
    spec = importlib.util.spec_from_file_location("slack_plugin_under_test", PLUGIN_PATH)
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
def _base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BASE_URL_ENV, BASE_URL)


def _make_plugin(
    module: Any, *, token: str | None = None
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if token is not None:
        secrets.set("core.api_key", token)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="slack",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/slack/oauth/callback",
    )
    return module.SlackPlugin(ctx), storage, secrets, logs


def _tools(module: Any) -> dict[str, Any]:
    plugin, _, _, _ = _make_plugin(module)
    return {tool.name: tool for tool in plugin.list_tools()}


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "slack"
    assert parsed["display_name"] == "Slack"
    assert parsed["entry"] == "plugin:SlackPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "slack"
    assert manifest.entry_class == "SlackPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


# ---------------------------------------------------------------------------
# Auth methods and tool surface
# ---------------------------------------------------------------------------


def test_auth_methods_is_api_key_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.API_KEY]


def test_expected_tools_present_and_count_is_coherent(example: Any) -> None:
    tools = _tools(example)
    assert set(tools) >= EXPECTED_TOOLS
    assert 18 <= len(tools) <= 24


def test_tool_names_are_unique_and_match_the_regex(example: Any) -> None:
    names = [tool.name for tool in _make_plugin(example)[0].list_tools()]
    assert len(names) == len(set(names))
    assert all(TOOL_NAME_RE.fullmatch(name) for name in names)


def test_every_tool_has_a_valid_fresh_object_schema(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    first = plugin.list_tools()
    second = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    for tool in first:
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)
        assert isinstance(schema["required"], list)
        assert schema["additionalProperties"] is False
        Draft202012Validator.check_schema(schema)
        assert schema is not second[tool.name]


def test_delete_message_description_marks_destructive(example: Any) -> None:
    tools = _tools(example)
    assert "DESTRUCTIVE" in tools["delete_message"].description.upper()


def test_delete_message_schema_requires_channel_and_ts(example: Any) -> None:
    schema = _tools(example)["delete_message"].input_schema
    validator = Draft202012Validator(schema)
    assert list(validator.iter_errors({"channel": "C1"}))
    assert not list(validator.iter_errors({"channel": "C1", "ts": "1700000000.000100"}))


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_token_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a token")

    monkeypatch.setattr(example, "_request", fail)
    result = plugin.connect()
    assert result.status is Status.NOT_CONNECTED
    assert result.message == "No Slack token."


def test_connect_with_ok_true_is_connected(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(
        example, "_request", RecordingHttp(FakeResponse(200, {"ok": True, "team": "T1"}))
    )
    assert plugin.connect().status is Status.CONNECTED


@pytest.mark.parametrize(
    "error",
    ["invalid_auth", "not_authed", "token_revoked", "account_inactive", "missing_scope"],
)
def test_connect_auth_errors_are_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(
        example, "_request", RecordingHttp(FakeResponse(200, {"ok": False, "error": error}))
    )
    assert plugin.connect().status is Status.AUTH_EXPIRED


def test_connect_5xx_is_error(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(503)))
    assert plugin.connect().status is Status.ERROR


def test_connect_network_error_is_error(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(exc=requests.Timeout("slow")))
    assert plugin.connect().status is Status.ERROR


def test_ping_without_token_is_not_connected(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a token")

    monkeypatch.setattr(example, "_request", fail)
    assert plugin.ping() is Status.NOT_CONNECTED


def test_ping_with_ok_true_is_connected(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(200, {"ok": True})))
    assert plugin.ping() is Status.CONNECTED


def test_ping_with_invalid_auth_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(
        example,
        "_request",
        RecordingHttp(FakeResponse(200, {"ok": False, "error": "invalid_auth"})),
    )
    assert plugin.ping() is Status.AUTH_EXPIRED


def test_ping_with_5xx_is_error(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(503)))
    assert plugin.ping() is Status.ERROR


# ---------------------------------------------------------------------------
# Slack ``ok: false`` mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "code", "retryable"),
    [
        ("invalid_auth", "auth_expired", False),
        ("missing_scope", "auth_expired", False),
        ("channel_not_found", "not_found", False),
        ("message_not_found", "not_found", False),
        ("ratelimited", "rate_limited", True),
        ("some_unexpected_error", "upstream_error", False),
    ],
)
def test_slack_error_mapping(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    error: str,
    code: str,
    retryable: bool,
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(
        example, "_request", RecordingHttp(FakeResponse(200, {"ok": False, "error": error}))
    )
    result = plugin.invoke_tool("post_message", {"channel": "C1", "text": "hi"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


# ---------------------------------------------------------------------------
# Success paths
# ---------------------------------------------------------------------------


def test_post_message_success_sends_json_and_returns_ts_string(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "xoxb-super-secret-token"
    plugin, _, _, _ = _make_plugin(example, token=secret)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "ok": True,
                "channel": "C1",
                "ts": "1700000000.000100",
                "message": {
                    "type": "message",
                    "text": "hello",
                    "ts": 1700000000.0001,
                },
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("post_message", {"channel": "C1", "text": "hello"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["channel"] == "C1"
    assert result.result["ts"] == "1700000000.000100"
    assert result.result["message"]["ts"] == "1700000000.0001"

    call = http.calls[0]
    assert call["method"] == "chat.postMessage"
    assert call["payload"] == {"channel": "C1", "text": "hello"}
    assert call["token"] == secret
    assert secret not in json.dumps(result.result)


def test_list_channels_summarizes_and_returns_cursor(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "ok": True,
                "channels": [
                    {"id": "C1", "name": "general", "is_private": False, "num_members": 5}
                ],
                "response_metadata": {"next_cursor": "cursor-2"},
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool(
        "list_channels", {"types": "public_channel,private_channel", "limit": 5000}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["channels"][0]["name"] == "general"
    assert result.result["next_cursor"] == "cursor-2"
    assert http.calls[0]["payload"]["types"] == "public_channel,private_channel"
    assert http.calls[0]["payload"]["limit"] == example.MAX_CHANNEL_LIMIT


def test_history_converts_numeric_timestamps_to_strings(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "ok": True,
                "has_more": False,
                "messages": [
                    {
                        "type": "message",
                        "user": "U1",
                        "text": "hi",
                        "ts": 1700000000,
                        "thread_ts": 1700000001,
                    }
                ],
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("get_channel_history", {"channel": "C1"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["messages"][0]["ts"] == "1700000000"
    assert result.result["messages"][0]["thread_ts"] == "1700000001"
    assert http.calls[0]["payload"]["limit"] == example.DEFAULT_HISTORY_LIMIT


def test_reply_in_thread_passes_thread_ts(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    http = RecordingHttp(
        FakeResponse(
            200,
            {"ok": True, "channel": "C1", "ts": "1700000002.000200", "message": {}},
        )
    )
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool(
        "reply_in_thread",
        {"channel": "C1", "thread_ts": "1700000001.000100", "text": "reply"},
    )
    assert result.ok is True
    assert http.calls[0]["payload"]["thread_ts"] == "1700000001.000100"


# ---------------------------------------------------------------------------
# Validation failures make no request
# ---------------------------------------------------------------------------


def test_missing_required_argument_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    http = RecordingHttp(FakeResponse(200, {"ok": True}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("post_message", {"channel": "C1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_reply_in_thread_requires_thread_ts(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    http = RecordingHttp(FakeResponse(200, {"ok": True}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("reply_in_thread", {"channel": "C1", "text": "hi"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_message_requires_text_or_blocks(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    http = RecordingHttp(FakeResponse(200, {"ok": True, "ts": "1.1", "message": {}}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("update_message", {"channel": "C1", "ts": "1700000000.000100"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_rejects_channel_ids_that_would_reshape_the_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    http = RecordingHttp(FakeResponse(200, {"ok": True}))
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("get_channel", {"channel": "C1\nInjected: yes"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# HTTP plumbing
# ---------------------------------------------------------------------------


def test_request_uses_bearer_header_and_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_get(
        url: str, *, params: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> FakeResponse:
        captured.update(
            {"url": url, "params": params, "headers": headers, "timeout": timeout}
        )
        return FakeResponse(200, {"ok": True})

    # Reads use GET query params: Slack ignores JSON bodies on these methods.
    monkeypatch.setattr(example.requests, "get", fake_get)
    response = example._request("auth.test", {}, token="xoxb-abc", timeout=example.HTTP_TIMEOUT)
    assert response.status_code == 200
    assert captured["url"] == f"{BASE_URL}/auth.test"
    assert captured["headers"]["Authorization"] == "Bearer xoxb-abc"
    assert "xoxb-abc" not in json.dumps(captured["params"])
    assert isinstance(captured["timeout"], float)
    assert 0 < captured["timeout"] <= 30


def test_request_form_encodes_writes(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_post(
        url: str, *, data: dict[str, str], headers: dict[str, str], timeout: float
    ) -> FakeResponse:
        captured.update({"url": url, "data": data, "headers": headers, "timeout": timeout})
        return FakeResponse(200, {"ok": True})

    monkeypatch.setattr(example.requests, "post", fake_post)
    example._request(
        "chat.postMessage",
        {"channel": "C1", "text": "hi", "blocks": [{"type": "section"}]},
        token="xoxb-abc",
    )
    assert captured["data"]["channel"] == "C1"
    assert captured["data"]["text"] == "hi"
    # Structured args must be JSON-encoded inside the form body.
    assert json.loads(captured["data"]["blocks"]) == [{"type": "section"}]
    assert "json" not in captured


def test_every_call_uses_a_finite_timeout(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    http = RecordingHttp(
        FakeResponse(200, {"ok": True, "channel": "C1", "ts": "1.1", "message": {}})
    )
    monkeypatch.setattr(example, "_request", http)

    plugin.connect()
    plugin.invoke_tool("post_message", {"channel": "C1", "text": "hi"})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] <= 30


def test_base_url_override_is_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert example._base_url() == BASE_URL
    monkeypatch.setenv(BASE_URL_ENV, "https://proxy.test/slack/")
    assert example._base_url() == "https://proxy.test/slack"


# ---------------------------------------------------------------------------
# Errors / no leakage
# ---------------------------------------------------------------------------


def test_tool_without_token_is_auth_expired(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("list_channels", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


def test_unknown_tool_is_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(exc=requests.Timeout("slow")))
    result = plugin.invoke_tool("delete_message", {"channel": "C1", "ts": "1.1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-secret")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(200, json_raises=True)))
    result = plugin.invoke_tool("list_usergroups", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"


def test_no_token_in_results_descriptions_schemas_data_or_logs(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "xoxb-very-secret-token"
    plugin, storage, _, logs = _make_plugin(example, token=secret)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "ok": True,
                "channel": "C1",
                "ts": "1700000000.000100",
                "message": {"text": "hi", "ts": "1700000000.000100"},
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)

    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("post_message", {"channel": "C1", "text": "hi"}),
    ]
    serialized = json.dumps(
        [{"result": r.result, "error": r.error.message if r.error else None} for r in results]
    )
    assert secret not in serialized

    for tool in plugin.list_tools():
        assert secret not in tool.description
        assert secret not in json.dumps(tool.input_schema)

    assert secret not in " ".join(message for _, message in logs)
    assert secret not in json.dumps(storage.values)


def test_invite_user_sends_users_parameter(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-abc")
    http = RecordingHttp(
        FakeResponse(200, {"ok": True, "channel": {"id": "C1", "name": "general"}})
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool("invite_user", {"channel": "C1", "user": "U1"})
    assert result.ok is True
    assert http.calls[0]["payload"]["users"] == "U1"
    assert "user" not in http.calls[0]["payload"]


def test_list_files_uses_count_and_page(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-abc")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "ok": True,
                "files": [{"id": "F1"}],
                "paging": {"count": 1, "page": 1, "pages": 3},
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool("list_files", {"limit": 1, "page": 1})
    assert result.ok is True
    assert result.result["next_page"] == 2
    payload = http.calls[0]["payload"]
    assert payload["count"] == 1
    assert payload["page"] == 1
    assert "limit" not in payload


def test_probe_uses_a_short_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-abc")
    captured: dict[str, Any] = {}

    def fake_request(
        method: str, payload: dict[str, Any], *, token: str, timeout: float
    ) -> FakeResponse:
        captured["timeout"] = timeout
        return FakeResponse(200, {"ok": True})

    monkeypatch.setattr(example, "_request", fake_request)
    assert plugin.ping() is example.Status.CONNECTED
    assert captured["timeout"] == example.PROBE_TIMEOUT


@pytest.mark.parametrize(
    "error", ["fatal_error", "internal_error", "service_unavailable", "request_timeout"]
)
def test_transient_slack_errors_are_retryable(
    example: Any, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="xoxb-abc")
    monkeypatch.setattr(
        example, "_request", RecordingHttp(FakeResponse(200, {"ok": False, "error": error}))
    )
    result = plugin.invoke_tool("post_message", {"channel": "C1", "text": "hi"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True
