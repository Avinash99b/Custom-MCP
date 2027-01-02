"""Unit tests for the ``discord`` connector plugin.

The example module is imported directly from ``plugin_examples/discord`` and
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "discord"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"
README_PATH = EXAMPLE_DIR / "README.md"

BASE_URL_ENV = "CUSTOM_MCP_DISCORD_BASE_URL"
API_BASE = "https://discord.test/api/v10"
TOKEN = "discord_bot_token_1234567890abcdef"

GUILD_ID = "123456789012345678"
CHANNEL_ID = "234567890123456789"
MESSAGE_ID = "345678901234567890"
USER_ID = "456789012345678901"

EXPECTED_TOOLS = {
    "whoami",
    "list_guilds",
    "get_guild",
    "list_guild_channels",
    "get_channel",
    "list_guild_members",
    "get_guild_member",
    "list_guild_roles",
    "list_channel_messages",
    "get_channel_message",
    "send_message",
    "edit_message",
    "delete_message",
    "add_reaction",
}

VALID_ARGS: dict[str, dict[str, Any]] = {
    "whoami": {},
    "list_guilds": {},
    "get_guild": {"guild_id": GUILD_ID},
    "list_guild_channels": {"guild_id": GUILD_ID},
    "get_channel": {"channel_id": CHANNEL_ID},
    "list_guild_members": {"guild_id": GUILD_ID},
    "get_guild_member": {"guild_id": GUILD_ID, "user_id": USER_ID},
    "list_guild_roles": {"guild_id": GUILD_ID},
    "list_channel_messages": {"channel_id": CHANNEL_ID},
    "get_channel_message": {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID},
    "send_message": {"channel_id": CHANNEL_ID, "content": "hello"},
    "edit_message": {
        "channel_id": CHANNEL_ID,
        "message_id": MESSAGE_ID,
        "content": "edited",
    },
    "delete_message": {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID},
    "add_reaction": {
        "channel_id": CHANNEL_ID,
        "message_id": MESSAGE_ID,
        "emoji": "👍",
    },
}

SUCCESS_PAYLOADS: dict[str, Any] = {
    "whoami": {"id": USER_ID, "username": "bot", "bot": True},
    "list_guilds": [{"id": GUILD_ID, "name": "Test Guild"}],
    "get_guild": {"id": GUILD_ID, "name": "Test Guild"},
    "list_guild_channels": [{"id": CHANNEL_ID, "name": "general", "type": 0}],
    "get_channel": {"id": CHANNEL_ID, "name": "general", "type": 0},
    "list_guild_members": [
        {"user": {"id": USER_ID, "username": "alice"}, "nick": "Alice"}
    ],
    "get_guild_member": {"user": {"id": USER_ID, "username": "alice"}, "nick": "Alice"},
    "list_guild_roles": [{"id": GUILD_ID, "name": "@everyone", "position": 0}],
    "list_channel_messages": [
        {
            "id": MESSAGE_ID,
            "channel_id": CHANNEL_ID,
            "content": "hi",
            "author": {"id": USER_ID, "username": "alice"},
        }
    ],
    "get_channel_message": {
        "id": MESSAGE_ID,
        "channel_id": CHANNEL_ID,
        "content": "hi",
        "author": {"id": USER_ID, "username": "alice"},
    },
    "send_message": {
        "id": MESSAGE_ID,
        "channel_id": CHANNEL_ID,
        "content": "hello",
        "author": {"id": USER_ID, "username": "bot"},
    },
    "edit_message": {
        "id": MESSAGE_ID,
        "channel_id": CHANNEL_ID,
        "content": "edited",
        "author": {"id": USER_ID, "username": "bot"},
    },
    "delete_message": None,
    "add_reaction": None,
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
    spec = importlib.util.spec_from_file_location("discord_plugin_under_test", PLUGIN_PATH)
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
        slug="discord",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/discord/oauth/callback",
    )
    return module.DiscordPlugin(ctx), storage, secrets, logs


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


def _ok_response(tool_name: str) -> FakeResponse:
    payload = SUCCESS_PAYLOADS[tool_name]
    if payload is None:
        return FakeResponse(204, None, json_raises=True)
    return FakeResponse(200, payload)


# ---------------------------------------------------------------------------
# Manifest and packaging
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "discord"
    assert parsed["display_name"] == "Discord"
    assert parsed["entry"] == "plugin:DiscordPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "discord"
    assert manifest.entry_class == "DiscordPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


def test_package_validates_with_no_lint_warnings() -> None:
    from custom_mcp.plugins.packaging import validate_package

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(MANIFEST_PATH, "manifest.json")
        archive.write(PLUGIN_PATH, "plugin.py")
        archive.write(README_PATH, "README.md")
    validated = validate_package(buffer.getvalue(), max_size_bytes=20 * 1024 * 1024)
    assert validated.manifest.name == "discord"
    assert validated.manifest.entry_class == "DiscordPlugin"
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
    assert len(names) == 14
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert set(names) == EXPECTED_TOOLS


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


def test_delete_message_is_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    description = tools["delete_message"].description
    assert "DESTRUCTIVE" in description.upper()
    assert "cannot be undone" in description.lower()


def test_side_effect_tools_are_described_as_side_effects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in ("send_message", "edit_message", "add_reaction"):
        assert "side effect" in tools[name].description.lower(), name


def test_descriptions_mention_intents_and_permissions(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "MESSAGE CONTENT" in tools["list_channel_messages"].description
    assert "MESSAGE CONTENT" in tools["get_channel_message"].description
    assert "GUILD_MEMBERS" in tools["list_guild_members"].description
    assert "GUILD_MEMBERS" in tools["get_guild_member"].description
    assert "SEND_MESSAGES" in tools["send_message"].description
    assert "MANAGE_MESSAGES" in tools["delete_message"].description
    assert "ADD_REACTIONS" in tools["add_reaction"].description


def test_tool_listing_is_credential_agnostic(example: Any) -> None:
    plugin_no_key, _, _, _ = _make_plugin(example, key=None)
    plugin, _, _, _ = _make_plugin(example)
    assert [t.name for t in plugin_no_key.list_tools()] == [
        t.name for t in plugin.list_tools()
    ]


# ---------------------------------------------------------------------------
# Schema boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool_name", sorted(EXPECTED_TOOLS))
def test_schema_accepts_valid_arguments_and_rejects_extra(
    example: Any, tool_name: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    schema = {tool.name: tool.input_schema for tool in plugin.list_tools()}[tool_name]
    validator = Draft202012Validator(schema)
    assert list(validator.iter_errors(VALID_ARGS[tool_name])) == []
    extra = {**VALID_ARGS[tool_name], "unexpected": True}
    assert list(validator.iter_errors(extra)) != []


@pytest.mark.parametrize("tool_name", sorted(EXPECTED_TOOLS))
def test_schema_rejects_missing_required_fields(example: Any, tool_name: str) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tool = {tool.name: tool for tool in plugin.list_tools()}[tool_name]
    validator = Draft202012Validator(tool.input_schema)
    for required in tool.input_schema.get("required", []):
        args = dict(VALID_ARGS[tool_name])
        del args[required]
        assert list(validator.iter_errors(args)) != [], required


def test_schema_boundaries_for_snowflakes_content_limits_and_nonce(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    schemas = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    get_guild = Draft202012Validator(schemas["get_guild"])
    assert list(get_guild.iter_errors({"guild_id": "abc"})) != []
    assert list(get_guild.iter_errors({"guild_id": "1" * 33})) != []
    assert list(get_guild.iter_errors({"guild_id": GUILD_ID, "with_counts": "yes"})) != []

    send = Draft202012Validator(schemas["send_message"])
    assert list(send.iter_errors({"channel_id": CHANNEL_ID, "content": "a" * 2001})) != []
    assert list(send.iter_errors({"channel_id": CHANNEL_ID, "content": "a" * 2000})) == []
    assert list(send.iter_errors({"channel_id": CHANNEL_ID, "content": ""})) != []
    assert list(
        send.iter_errors({"channel_id": CHANNEL_ID, "content": "hi", "nonce": "n" * 26})
    ) != []
    assert list(
        send.iter_errors({"channel_id": CHANNEL_ID, "content": "hi", "nonce": "n" * 25})
    ) == []
    assert list(send.iter_errors({"channel_id": CHANNEL_ID, "content": "hi", "tts": 1})) != []

    list_guilds = Draft202012Validator(schemas["list_guilds"])
    assert list(list_guilds.iter_errors({"limit": 201})) != []
    assert list(list_guilds.iter_errors({"limit": 200})) == []
    assert list(list_guilds.iter_errors({"limit": 0})) != []
    assert list(list_guilds.iter_errors({"before": "not-a-snowflake"})) != []

    list_members = Draft202012Validator(schemas["list_guild_members"])
    assert list(list_members.iter_errors({"guild_id": GUILD_ID, "limit": 1001})) != []
    assert list(list_members.iter_errors({"guild_id": GUILD_ID, "limit": 1000})) == []

    list_messages = Draft202012Validator(schemas["list_channel_messages"])
    assert list(
        list_messages.iter_errors({"channel_id": CHANNEL_ID, "limit": 101})
    ) != []
    assert list(
        list_messages.iter_errors({"channel_id": CHANNEL_ID, "limit": 100})
    ) == []


# ---------------------------------------------------------------------------
# connect() / ping() and auth hooks
# ---------------------------------------------------------------------------


def test_connect_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.connect()
    assert result.status is Status.NOT_CONNECTED
    assert http.calls == []


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    assert plugin.ping() is Status.NOT_CONNECTED
    assert http.calls == []


@pytest.mark.parametrize("bad_token", ["", "   ", f"{TOKEN}\r\nX-Injected: 1", f"{TOKEN}\n"])
def test_invalid_token_with_crlf_or_empty_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_token: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=bad_token)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    assert plugin.connect().status is Status.NOT_CONNECTED
    assert plugin.ping() is Status.NOT_CONNECTED
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


def test_on_api_key_set_logs_safely_without_token(example: Any) -> None:
    plugin, _, secrets, logs = _make_plugin(example, key=None)
    secrets.set("core.api_key", TOKEN)
    plugin.on_api_key_set(TOKEN)
    plugin.on_api_key_set(f"{TOKEN}\r\n")
    messages = " ".join(message for _, message in logs)
    assert TOKEN not in messages
    assert any(level == "info" for level, _ in logs)
    assert any(level == "warning" for level, _ in logs)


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
    assert call["url"] == f"{API_BASE}/users/@me"
    assert call["headers"]["Authorization"] == f"Bot {TOKEN}"
    assert call["timeout"] == example.PROBE_TIMEOUT
    assert 0 < call["timeout"] < 60


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (403, Status.AUTH_EXPIRED),
        (500, Status.ERROR),
        (429, Status.ERROR),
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


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_whoami_returns_curated_user_without_extra_or_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "id": USER_ID,
        "username": "mybot",
        "global_name": "My Bot",
        "discriminator": "0",
        "bot": True,
        "verified": True,
        "locale": "en-US",
        "email": "secret@example.com",
        "token": TOKEN,
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result == {
        "id": USER_ID,
        "username": "mybot",
        "global_name": "My Bot",
        "discriminator": "0",
        "bot": True,
        "verified": True,
        "locale": "en-US",
    }
    assert TOKEN not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/users/@me"


def test_list_guilds_defaults_limit_and_forwards_pagination(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, [{"id": GUILD_ID, "name": "Test Guild", "extra": 1}]),
    )
    result = plugin.invoke_tool(
        "list_guilds", {"before": "111", "after": "222"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["limit"] == example.DEFAULT_GUILD_LIMIT
    assert result.result["guilds"][0]["id"] == GUILD_ID
    assert "extra" not in result.result["guilds"][0]
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/users/@me/guilds"
    assert call["params"] == {"limit": 100, "before": "111", "after": "222"}


def test_list_guilds_clamps_limit_to_max(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_guilds", {"limit": 999})
    assert result.result is not None
    assert result.result["limit"] == example.MAX_GUILD_LIMIT
    assert http.calls[0]["params"]["limit"] == example.MAX_GUILD_LIMIT


def test_get_guild_with_counts_param(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {
                "id": GUILD_ID,
                "name": "Test Guild",
                "approximate_member_count": 10,
                "approximate_presence_count": 3,
            },
        ),
    )
    result = plugin.invoke_tool(
        "get_guild", {"guild_id": GUILD_ID, "with_counts": True}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["guild"]["id"] == GUILD_ID
    assert result.result["guild"]["approximate_member_count"] == 10
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/guilds/{GUILD_ID}"
    assert call["params"] == {"with_counts": "true"}


def test_get_guild_with_counts_false(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": GUILD_ID}))
    plugin.invoke_tool("get_guild", {"guild_id": GUILD_ID, "with_counts": False})
    assert http.calls[0]["params"] == {"with_counts": "false"}


def test_list_guild_channels_path_and_curation(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, [{"id": CHANNEL_ID, "name": "general", "raw": "x"}]),
    )
    result = plugin.invoke_tool("list_guild_channels", {"guild_id": GUILD_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["channels"][0]["id"] == CHANNEL_ID
    assert "raw" not in result.result["channels"][0]
    assert http.calls[0]["url"] == f"{API_BASE}/guilds/{GUILD_ID}/channels"


def test_get_channel_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"id": CHANNEL_ID, "name": "gen"})
    )
    result = plugin.invoke_tool("get_channel", {"channel_id": CHANNEL_ID})
    assert result.result == {
        "channel": example._curate_channel({"id": CHANNEL_ID, "name": "gen"})
    }
    assert http.calls[0]["url"] == f"{API_BASE}/channels/{CHANNEL_ID}"


def test_list_guild_members_defaults_and_after(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            [{"user": {"id": USER_ID, "username": "alice"}, "nick": "Alice", "extra": 1}],
        ),
    )
    result = plugin.invoke_tool(
        "list_guild_members", {"guild_id": GUILD_ID, "after": "999"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["limit"] == example.DEFAULT_MEMBER_LIMIT
    member = result.result["members"][0]
    assert member["user"]["id"] == USER_ID
    assert member["nick"] == "Alice"
    assert "extra" not in member
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/guilds/{GUILD_ID}/members"
    assert call["params"] == {"limit": 100, "after": "999"}


def test_list_guild_members_clamps_limit(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "list_guild_members", {"guild_id": GUILD_ID, "limit": 5000}
    )
    assert result.result is not None
    assert result.result["limit"] == example.MAX_MEMBER_LIMIT
    assert http.calls[0]["params"]["limit"] == example.MAX_MEMBER_LIMIT


def test_get_guild_member_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"user": {"id": USER_ID, "username": "alice"}}),
    )
    result = plugin.invoke_tool(
        "get_guild_member", {"guild_id": GUILD_ID, "user_id": USER_ID}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["member"]["user"]["id"] == USER_ID
    assert http.calls[0]["url"] == f"{API_BASE}/guilds/{GUILD_ID}/members/{USER_ID}"


def test_list_guild_roles_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, [{"id": GUILD_ID, "name": "@everyone", "position": 0}]),
    )
    result = plugin.invoke_tool("list_guild_roles", {"guild_id": GUILD_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["roles"][0]["name"] == "@everyone"
    assert http.calls[0]["url"] == f"{API_BASE}/guilds/{GUILD_ID}/roles"


def test_list_channel_messages_defaults_and_curates(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = [
        {
            "id": MESSAGE_ID,
            "channel_id": CHANNEL_ID,
            "guild_id": GUILD_ID,
            "content": "hi",
            "author": {
                "id": USER_ID,
                "username": "alice",
                "email": "alice@example.com",
            },
            "mentions": [{"id": USER_ID, "username": "alice"}],
            "mention_roles": [GUILD_ID],
            "attachments": [
                {"id": "1", "filename": "a.txt", "url": "https://cdn.example/a.txt", "bogus": 1}
            ],
            "embeds": [{"title": "t", "description": "d", "token": TOKEN}],
            "raw_secret": TOKEN,
        }
    ]
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_channel_messages", {"channel_id": CHANNEL_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["limit"] == example.DEFAULT_MESSAGE_LIMIT
    assert result.result["count"] == 1
    message = result.result["messages"][0]
    assert message["id"] == MESSAGE_ID
    assert message["content"] == "hi"
    assert message["author"]["id"] == USER_ID
    assert "email" not in message["author"]
    assert message["mentions"] == [
        dict.fromkeys(example._USER_FIELDS) | {"id": USER_ID, "username": "alice"}
    ]
    assert message["attachments"][0]["filename"] == "a.txt"
    assert "bogus" not in message["attachments"][0]
    assert message["embeds"][0]["title"] == "t"
    assert "token" not in message["embeds"][0]
    assert "raw_secret" not in message
    assert TOKEN not in json.dumps(result.result)
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/channels/{CHANNEL_ID}/messages"
    assert call["params"] == {"limit": 50}


@pytest.mark.parametrize("cursor_name", ["before", "after", "around"])
def test_list_channel_messages_single_cursor_param(
    example: Any, monkeypatch: pytest.MonkeyPatch, cursor_name: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "list_channel_messages",
        {"channel_id": CHANNEL_ID, cursor_name: MESSAGE_ID, "limit": 10},
    )
    assert result.ok is True
    assert http.calls[0]["params"] == {"limit": 10, cursor_name: MESSAGE_ID}


def test_list_channel_messages_clamps_limit(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "list_channel_messages", {"channel_id": CHANNEL_ID, "limit": 1000}
    )
    assert result.result is not None
    assert result.result["limit"] == example.MAX_MESSAGE_LIMIT
    assert http.calls[0]["params"]["limit"] == example.MAX_MESSAGE_LIMIT


def test_get_channel_message_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {
                "id": MESSAGE_ID,
                "channel_id": CHANNEL_ID,
                "content": "hi",
                "author": {"id": USER_ID, "username": "alice"},
            },
        ),
    )
    result = plugin.invoke_tool(
        "get_channel_message", {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["message"]["id"] == MESSAGE_ID
    assert http.calls[0]["url"] == (
        f"{API_BASE}/channels/{CHANNEL_ID}/messages/{MESSAGE_ID}"
    )


def test_send_message_posts_body_and_returns_curated_message(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {
                "id": MESSAGE_ID,
                "channel_id": CHANNEL_ID,
                "content": "hello",
                "author": {"id": USER_ID, "username": "bot"},
                "token": TOKEN,
            },
        ),
    )
    result = plugin.invoke_tool(
        "send_message",
        {
            "channel_id": CHANNEL_ID,
            "content": "hello",
            "tts": True,
            "nonce": "abc123",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["message"]["id"] == MESSAGE_ID
    assert "token" not in result.result["message"]
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/channels/{CHANNEL_ID}/messages"
    assert call["json"] == {"content": "hello", "tts": True, "nonce": "abc123"}


def test_send_message_minimal_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": MESSAGE_ID}))
    plugin.invoke_tool("send_message", {"channel_id": CHANNEL_ID, "content": "hello"})
    assert http.calls[0]["json"] == {"content": "hello"}


def test_edit_message_patches_content(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {
                "id": MESSAGE_ID,
                "channel_id": CHANNEL_ID,
                "content": "edited",
                "author": {"id": USER_ID, "username": "bot"},
            },
        ),
    )
    result = plugin.invoke_tool(
        "edit_message",
        {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID, "content": "edited"},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["message"]["content"] == "edited"
    call = http.calls[0]
    assert call["method"] == "PATCH"
    assert call["url"] == f"{API_BASE}/channels/{CHANNEL_ID}/messages/{MESSAGE_ID}"
    assert call["json"] == {"content": "edited"}


def test_delete_message_handles_204_without_parsing_json(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(204, None, json_raises=True)
    )
    result = plugin.invoke_tool(
        "delete_message", {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID}
    )
    assert result.ok is True
    assert result.result == {
        "deleted": True,
        "channel_id": CHANNEL_ID,
        "message_id": MESSAGE_ID,
    }
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/channels/{CHANNEL_ID}/messages/{MESSAGE_ID}"


def test_add_reaction_encodes_emoji_and_handles_204(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(204, None, json_raises=True)
    )
    result = plugin.invoke_tool(
        "add_reaction",
        {
            "channel_id": CHANNEL_ID,
            "message_id": MESSAGE_ID,
            "emoji": "custom:123/abc",
        },
    )
    assert result.ok is True
    assert result.result == {
        "added": True,
        "channel_id": CHANNEL_ID,
        "message_id": MESSAGE_ID,
        "emoji": "custom:123/abc",
    }
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == (
        f"{API_BASE}/channels/{CHANNEL_ID}/messages/{MESSAGE_ID}"
        "/reactions/custom%3A123%2Fabc/@me"
    )


def test_add_reaction_unicode_emoji_is_percent_encoded(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    plugin.invoke_tool(
        "add_reaction",
        {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID, "emoji": "👍"},
    )
    assert "%F0%9F%91%8D" in http.calls[0]["url"]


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
        (422, "upstream_error", False),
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
            status_code, {"message": f"raw upstream body {TOKEN}", "code": 50035}
        ),
    )
    result = plugin.invoke_tool("list_guilds", {})
    assert result.ok is False
    assert result.result is None
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    assert TOKEN not in result.error.message
    assert "raw upstream body" not in result.error.message


@pytest.mark.parametrize("tool_name", sorted(EXPECTED_TOOLS))
def test_every_tool_maps_upstream_404_and_500_without_leaking_body(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    for status_code, expected_code, retryable in (
        (404, "not_found", False),
        (500, "upstream_unavailable", True),
    ):
        http = _install(
            monkeypatch,
            example,
            response=FakeResponse(status_code, {"message": f"body {TOKEN}"}),
        )
        result = plugin.invoke_tool(tool_name, dict(VALID_ARGS[tool_name]))
        assert result.ok is False, tool_name
        assert result.result is None
        assert result.error is not None
        assert result.error.code == expected_code, tool_name
        assert result.error.retryable is retryable, tool_name
        assert TOKEN not in result.error.message
        assert len(http.calls) == 1


@pytest.mark.parametrize(
    "exc",
    [
        requests.Timeout("slow"),
        requests.ConnectionError("down"),
        requests.RequestException("broken"),
    ],
)
def test_network_errors_map_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=exc)
    result = plugin.invoke_tool("get_channel", {"channel_id": CHANNEL_ID})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(
    "tool_name",
    ["whoami", "list_guilds", "get_guild", "list_channel_messages", "send_message"],
)
def test_malformed_json_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch, example, response=FakeResponse(200, None, json_raises=True)
    )
    result = plugin.invoke_tool(tool_name, dict(VALID_ARGS[tool_name]))
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(
    "tool_name",
    ["whoami", "list_guilds", "list_channel_messages", "get_guild_member"],
)
def test_unexpected_json_shape_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    wrong_payload: Any = [] if tool_name == "whoami" else {"not": "a list"}
    if tool_name in ("list_channel_messages",):
        wrong_payload = {"not": "a list"}
    if tool_name == "get_guild_member":
        wrong_payload = "not a dict"
    _install(monkeypatch, example, response=FakeResponse(200, wrong_payload))
    result = plugin.invoke_tool(tool_name, dict(VALID_ARGS[tool_name]))
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize("tool_name", sorted(EXPECTED_TOOLS))
def test_every_tool_without_key_is_auth_expired_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(tool_name, dict(VALID_ARGS[tool_name]))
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


def test_non_object_arguments_return_invalid_arguments(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("whoami", [])
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"


# ---------------------------------------------------------------------------
# Defensive argument validation (must make no HTTP request)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("get_guild", {"guild_id": "abc"}),
        ("get_guild", {"guild_id": ""}),
        ("get_guild", {"guild_id": "1" * 33}),
        ("get_guild", {"guild_id": "-1"}),
        ("get_guild", {"guild_id": "1/2"}),
        ("get_guild", {"guild_id": "1 2"}),
        ("get_guild", {"guild_id": "1\n2"}),
        ("get_guild", {"guild_id": 123}),
        ("get_guild", {"guild_id": GUILD_ID, "with_counts": "true"}),
        ("list_guild_channels", {"guild_id": "../etc"}),
        ("get_channel", {"channel_id": "abc"}),
        ("list_guild_members", {"guild_id": GUILD_ID, "limit": 0}),
        ("list_guild_members", {"guild_id": GUILD_ID, "limit": -5}),
        ("list_guild_members", {"guild_id": GUILD_ID, "limit": True}),
        ("list_guild_members", {"guild_id": GUILD_ID, "limit": "10"}),
        ("list_guild_members", {"guild_id": GUILD_ID, "after": "abc"}),
        ("get_guild_member", {"guild_id": GUILD_ID, "user_id": "abc"}),
        ("list_guild_roles", {"guild_id": "x/y"}),
        ("list_guilds", {"limit": 0}),
        ("list_guilds", {"limit": "10"}),
        ("list_guilds", {"before": "abc"}),
        ("list_guilds", {"after": "a" * 40}),
        ("list_channel_messages", {"channel_id": CHANNEL_ID, "limit": 0}),
        ("list_channel_messages", {"channel_id": CHANNEL_ID, "before": "abc"}),
        ("get_channel_message", {"channel_id": CHANNEL_ID, "message_id": "abc"}),
        ("get_channel_message", {"channel_id": "bad", "message_id": MESSAGE_ID}),
        ("send_message", {"channel_id": CHANNEL_ID}),
        ("send_message", {"channel_id": CHANNEL_ID, "content": ""}),
        ("send_message", {"channel_id": CHANNEL_ID, "content": "   "}),
        ("send_message", {"channel_id": CHANNEL_ID, "content": 123}),
        ("send_message", {"channel_id": CHANNEL_ID, "content": "a" * 2001}),
        ("send_message", {"channel_id": CHANNEL_ID, "content": "hi", "tts": "yes"}),
        ("send_message", {"channel_id": CHANNEL_ID, "content": "hi", "nonce": ""}),
        ("send_message", {"channel_id": CHANNEL_ID, "content": "hi", "nonce": "n" * 26}),
        (
            "send_message",
            {"channel_id": CHANNEL_ID, "content": "hi", "nonce": "a\nb"},
        ),
        ("edit_message", {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID}),
        (
            "edit_message",
            {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID, "content": " "},
        ),
        (
            "edit_message",
            {
                "channel_id": CHANNEL_ID,
                "message_id": MESSAGE_ID,
                "content": "a" * 2001,
            },
        ),
        ("delete_message", {"channel_id": CHANNEL_ID, "message_id": "abc"}),
        ("add_reaction", {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID}),
        (
            "add_reaction",
            {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID, "emoji": ""},
        ),
        (
            "add_reaction",
            {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID, "emoji": "   "},
        ),
        (
            "add_reaction",
            {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID, "emoji": "a\nb"},
        ),
        (
            "add_reaction",
            {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID, "emoji": "a\x00b"},
        ),
        (
            "add_reaction",
            {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID, "emoji": "a" * 201},
        ),
        (
            "add_reaction",
            {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID, "emoji": 123},
        ),
    ],
)
def test_defensive_validation_rejects_and_makes_no_request(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is False
    assert result.result is None
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "cursors",
    [
        {"before": MESSAGE_ID, "after": MESSAGE_ID},
        {"before": MESSAGE_ID, "around": MESSAGE_ID},
        {"after": MESSAGE_ID, "around": MESSAGE_ID},
        {"before": MESSAGE_ID, "after": MESSAGE_ID, "around": MESSAGE_ID},
    ],
)
def test_list_channel_messages_rejects_multiple_cursors(
    example: Any, monkeypatch: pytest.MonkeyPatch, cursors: dict[str, str]
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "list_channel_messages", {"channel_id": CHANNEL_ID, **cursors}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_content_max_boundary_of_2000_is_accepted(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": MESSAGE_ID}))
    content = "a" * 2000
    result = plugin.invoke_tool(
        "send_message", {"channel_id": CHANNEL_ID, "content": content}
    )
    assert result.ok is True
    assert http.calls[0]["json"]["content"] == content


def test_nonce_max_boundary_of_25_is_accepted(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": MESSAGE_ID}))
    nonce = "n" * 25
    result = plugin.invoke_tool(
        "send_message",
        {"channel_id": CHANNEL_ID, "content": "hi", "nonce": nonce},
    )
    assert result.ok is True
    assert http.calls[0]["json"]["nonce"] == nonce


def test_path_segments_are_percent_encoded(example: Any) -> None:
    assert example._seg("a/b c") == "a%2Fb%20c"
    assert example._seg("x?y#z") == "x%3Fy%23z"


# ---------------------------------------------------------------------------
# Response bounding, env overrides, timeouts, leakage
# ---------------------------------------------------------------------------


def test_oversized_output_is_truncated(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = [
        {
            "id": MESSAGE_ID,
            "channel_id": CHANNEL_ID,
            "content": "x" * 200_000,
            "author": {"id": USER_ID, "username": "alice"},
        }
    ]
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_channel_messages", {"channel_id": CHANNEL_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["truncated"] is True
    assert result.result["original_size_chars"] > example.MAX_OUTPUT_CHARS
    assert len(result.result["preview"]) <= example.MAX_OUTPUT_CHARS
    assert "hint" in result.result


def test_default_base_url_and_env_override_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(BASE_URL_ENV, raising=False)
    assert example._base_url() == "https://discord.com/api/v10"
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_guilds", {})
    assert http.calls[0]["url"] == "https://discord.com/api/v10/users/@me/guilds"

    monkeypatch.setenv(BASE_URL_ENV, "https://discord.internal/api/v10/")
    assert example._base_url() == "https://discord.internal/api/v10"
    plugin.invoke_tool("list_guilds", {})
    assert http.calls[1]["url"] == "https://discord.internal/api/v10/users/@me/guilds"


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, [{"id": GUILD_ID, "name": "Test Guild"}]),
    )
    plugin.connect()
    plugin.ping()
    for tool_name in sorted(EXPECTED_TOOLS):
        payload = SUCCESS_PAYLOADS[tool_name]
        if tool_name in ("whoami", "get_guild", "get_channel", "get_guild_member",
                         "get_channel_message", "send_message", "edit_message"):
            http.response = FakeResponse(
                200,
                payload if isinstance(payload, dict) else {"id": MESSAGE_ID},
            )
        elif tool_name in ("delete_message", "add_reaction"):
            http.response = FakeResponse(204, None, json_raises=True)
        elif isinstance(payload, list):
            http.response = FakeResponse(200, payload)
        plugin.invoke_tool(tool_name, dict(VALID_ARGS[tool_name]))
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60
    probe_calls = [
        call
        for call in http.calls
        if call["url"].endswith("/users/@me")
        and call["timeout"] == example.PROBE_TIMEOUT
    ]
    assert len(probe_calls) == 2
    whoami_calls = [
        call
        for call in http.calls
        if call["url"].endswith("/users/@me") and call not in probe_calls
    ]
    assert len(whoami_calls) == 1
    assert whoami_calls[0]["timeout"] == example.HTTP_TIMEOUT


def test_no_token_material_in_results_errors_schemas_data_logs(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    payloads: list[dict[str, Any]] = []
    for tool_name in sorted(EXPECTED_TOOLS):
        _install(monkeypatch, example, response=_ok_response(tool_name))
        result = plugin.invoke_tool(tool_name, dict(VALID_ARGS[tool_name]))
        assert result.ok is True
        payloads.append(result.result or {})
    _install(
        monkeypatch,
        example,
        response=FakeResponse(400, {"message": f"leaked {TOKEN}"}),
    )
    failed = plugin.invoke_tool("list_guilds", {})
    assert failed.error is not None
    serialized = json.dumps([*payloads, {"error": failed.error.message}])
    assert TOKEN not in serialized
    assert TOKEN not in failed.error.message
    blob = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert TOKEN not in blob
    assert TOKEN not in " ".join(message for _, message in logs)
    assert str(storage.values).count(TOKEN) == 0
    assert str(secrets.values).count(TOKEN) == 1
    plugin.on_api_key_set(TOKEN)
    assert TOKEN not in " ".join(message for _, message in logs)


def test_connect_ping_and_tool_never_log_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, logs = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"id": USER_ID}))
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("whoami", {})
    assert logs == []
