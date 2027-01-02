"""Unit tests for the ``clickup`` connector plugin.

The example module is imported directly from ``plugin_examples/clickup`` and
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "clickup"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"
README_PATH = EXAMPLE_DIR / "README.md"

BASE_URL_ENV = "CUSTOM_MCP_CLICKUP_BASE_URL"
API_BASE = "https://clickup.test/api/v2"
TOKEN = "pk_test_1234567890abcdef"

TEAM_ID = "12345"
SPACE_ID = "space_abc"
FOLDER_ID = "folder_1"
LIST_ID = "list_1"
TASK_ID = "86a1b2c3"
COMMENT_ID = "cmt_1"

USER = {
    "id": 123,
    "username": "alice",
    "email": "alice@example.com",
    "color": "#ff00aa",
    "profilePicture": "https://example.com/avatar.png",
    "timezone": "UTC",
    "secret": "DROP_ME",
}

SPACE = {
    "id": SPACE_ID,
    "name": "Engineering",
    "private": False,
    "status": "active",
    "archived": False,
    "multiple_assignees": True,
    "secret": "DROP_ME",
}
FOLDER = {
    "id": FOLDER_ID,
    "name": "Roadmap",
    "hidden": False,
    "archived": False,
    "task_count": 3,
    "space": {"id": SPACE_ID, "name": "Engineering", "secret": "DROP_ME"},
    "secret": "DROP_ME",
}
LIST_OBJ = {
    "id": LIST_ID,
    "name": "Sprint 1",
    "content": "Tasks for sprint 1",
    "status": {"status": "open", "type": "open", "color": "#00ff00"},
    "priority": {"id": "2", "priority": "high", "color": "#ffaa00"},
    "task_count": 5,
    "due_date": "1700000000000",
    "start_date": None,
    "archived": False,
    "folder": {"id": FOLDER_ID, "name": "Roadmap"},
    "space": {"id": SPACE_ID, "name": "Engineering"},
    "secret": "DROP_ME",
}
TASK = {
    "id": TASK_ID,
    "custom_id": "CUSTOM-1",
    "name": "Fix bug",
    "description": "Some details",
    "text_content": "Some details",
    "status": {"status": "open", "type": "open", "color": "#00ff00"},
    "priority": {"id": "2", "priority": "high", "color": "#ffaa00"},
    "assignees": [
        {
            "id": 123,
            "username": "alice",
            "email": "alice@example.com",
            "secret": "DROP_ME",
        }
    ],
    "creator": {"id": 123, "username": "alice", "email": "alice@example.com"},
    "tags": [{"name": "bug"}, {"name": "urgent"}],
    "due_date": "1700000000000",
    "start_date": None,
    "date_created": "1700000000000",
    "date_updated": "1700000000000",
    "date_closed": None,
    "archived": False,
    "parent": None,
    "url": "https://app.clickup.com/t/86a1b2c3",
    "list": {"id": LIST_ID, "name": "Sprint 1"},
    "folder": {"id": FOLDER_ID, "name": "Roadmap"},
    "space": {"id": SPACE_ID, "name": "Engineering"},
    "secret": "DROP_ME",
}
COMMENT = {
    "id": COMMENT_ID,
    "comment_text": "Looks good",
    "date": "1700000000000",
    "user": {"id": 123, "username": "alice", "email": "alice@example.com"},
    "resolved": False,
    "reply_count": 1,
    "secret": "DROP_ME",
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
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        text: str | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_raises = json_raises
        self.headers = headers or {}
        self.content = content
        self.text = text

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
    spec = importlib.util.spec_from_file_location("clickup_plugin_under_test", PLUGIN_PATH)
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


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected network call")

    monkeypatch.setattr(requests, "request", _deny)


def _make_plugin(
    module: Any, *, key: str | None = TOKEN
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if key is not None:
        secrets.set("core.api_key", key)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="clickup",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/clickup/oauth/callback",
    )
    return module.ClickUpPlugin(ctx), storage, secrets, logs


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


TOOL_CALLS: list[tuple[str, dict[str, Any], Any]] = [
    ("whoami", {}, {"user": USER}),
    (
        "list_workspaces",
        {},
        {
            "teams": [
                {
                    "id": TEAM_ID,
                    "name": "Acme",
                    "color": "#fff",
                    "avatar": "avatar.png",
                    "members": [{"user": USER}, {"user": USER}],
                    "secret": "DROP_ME",
                }
            ]
        },
    ),
    ("list_spaces", {"team_id": TEAM_ID}, {"spaces": [SPACE]}),
    ("get_space", {"space_id": SPACE_ID}, SPACE),
    ("list_folders", {"space_id": SPACE_ID}, {"folders": [FOLDER]}),
    ("list_lists", {"folder_id": FOLDER_ID}, {"lists": [LIST_OBJ]}),
    ("get_list", {"list_id": LIST_ID}, LIST_OBJ),
    ("list_tasks", {"list_id": LIST_ID}, {"tasks": [TASK], "last_page": True}),
    ("get_task", {"task_id": TASK_ID}, TASK),
    ("create_task", {"list_id": LIST_ID, "name": "New task"}, TASK),
    ("update_task", {"task_id": TASK_ID, "name": "Updated"}, TASK),
    ("delete_task", {"task_id": TASK_ID}, {}),
    ("add_comment", {"task_id": TASK_ID, "comment_text": "Hello"}, COMMENT),
    (
        "list_comments",
        {"task_id": TASK_ID},
        {"comments": [COMMENT], "last_page": True},
    ),
]


# ---------------------------------------------------------------------------
# Manifest and tool surface
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "clickup"
    assert parsed["display_name"] == "ClickUp"
    assert parsed["entry"] == "plugin:ClickUpPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "clickup"
    assert manifest.entry_class == "ClickUpPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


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
    assert {
        "whoami",
        "list_workspaces",
        "list_spaces",
        "get_space",
        "list_folders",
        "list_lists",
        "get_list",
        "list_tasks",
        "get_task",
        "create_task",
        "update_task",
        "delete_task",
        "add_comment",
        "list_comments",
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
        for key in schema["properties"]:
            assert schema["properties"][key] is not second[name]["properties"][key]


def test_every_required_name_exists_in_properties(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    for tool in plugin.list_tools():
        for required in tool.input_schema.get("required", []):
            assert required in tool.input_schema["properties"]


def test_list_lists_schema_has_mutually_exclusive_one_of(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    schema = tools["list_lists"].input_schema
    assert "oneOf" in schema
    assert "folder_id" in schema["properties"]
    assert "space_id" in schema["properties"]


def test_delete_task_is_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" in tools["delete_task"].description.upper()


def test_side_effect_tools_are_described_as_side_effects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in ("create_task", "update_task", "add_comment"):
        assert "side effect" in tools[name].description.lower()


def test_plugin_caches_no_account_specific_state(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"user": USER}))
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("whoami", {})
    assert set(vars(plugin)) == {"ctx"}
    _install(monkeypatch, example, response=FakeResponse(200, {"teams": []}))
    plugin.invoke_tool("list_workspaces", {})
    assert set(vars(plugin)) == {"ctx"}


def test_schema_boundaries(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    validators = {
        tool.name: Draft202012Validator(tool.input_schema)
        for tool in plugin.list_tools()
    }

    def is_valid(name: str, args: dict[str, Any]) -> bool:
        return bool(validators[name].is_valid(args))

    assert not is_valid("list_spaces", {})
    assert not is_valid("list_spaces", {"team_id": 123})
    assert not is_valid("list_spaces", {"team_id": "bad/id"})
    assert not is_valid("list_spaces", {"team_id": TEAM_ID, "archived": "yes"})
    assert is_valid("list_spaces", {"team_id": TEAM_ID})

    assert not is_valid("list_lists", {})
    assert not is_valid("list_lists", {"folder_id": FOLDER_ID, "space_id": SPACE_ID})
    assert is_valid("list_lists", {"folder_id": FOLDER_ID})
    assert is_valid("list_lists", {"space_id": SPACE_ID})
    assert not is_valid("list_lists", {"folder_id": "bad/id"})

    assert not is_valid("list_tasks", {"list_id": LIST_ID, "page": -1})
    assert not is_valid("list_tasks", {"list_id": LIST_ID, "page": 101})
    assert is_valid("list_tasks", {"list_id": LIST_ID, "page": 100})
    assert is_valid("list_tasks", {"list_id": LIST_ID, "page": 0})
    assert not is_valid("list_tasks", {"list_id": LIST_ID, "statuses": []})
    assert not is_valid("list_tasks", {"list_id": LIST_ID, "statuses": ["x"] * 51})
    assert not is_valid("list_tasks", {"list_id": LIST_ID, "statuses": [""]})
    assert not is_valid("list_tasks", {"list_id": LIST_ID, "assignees": [0]})
    assert not is_valid("list_tasks", {"list_id": LIST_ID, "assignees": [1] * 51})
    assert not is_valid("list_tasks", {"list_id": LIST_ID, "order_by": "name"})
    assert is_valid("list_tasks", {"list_id": LIST_ID, "order_by": "due_date"})

    assert not is_valid("create_task", {"list_id": LIST_ID})
    assert not is_valid("create_task", {"list_id": LIST_ID, "name": ""})
    assert not is_valid("create_task", {"list_id": LIST_ID, "name": "x" * 256})
    assert not is_valid(
        "create_task", {"list_id": LIST_ID, "name": "x", "description": "x" * 20001}
    )
    assert not is_valid("create_task", {"list_id": LIST_ID, "name": "x", "priority": 0})
    assert not is_valid("create_task", {"list_id": LIST_ID, "name": "x", "priority": 5})
    assert is_valid("create_task", {"list_id": LIST_ID, "name": "x", "priority": 2})
    assert not is_valid(
        "create_task", {"list_id": LIST_ID, "name": "x", "assignees": [0]}
    )
    assert not is_valid(
        "create_task", {"list_id": LIST_ID, "name": "x", "tags": ["t"] * 51}
    )
    assert not is_valid(
        "create_task", {"list_id": LIST_ID, "name": "x", "due_date": -1}
    )
    assert not is_valid(
        "create_task", {"list_id": LIST_ID, "name": "x", "due_date": "abc"}
    )
    assert is_valid(
        "create_task",
        {"list_id": LIST_ID, "name": "x", "due_date": "1700000000000"},
    )
    assert not is_valid(
        "create_task", {"list_id": LIST_ID, "name": "x", "parent": "bad/id"}
    )

    assert not is_valid("update_task", {})
    assert not is_valid("update_task", {"task_id": TASK_ID, "priority": 5})
    assert not is_valid("update_task", {"task_id": TASK_ID, "archived": "no"})
    assert is_valid("update_task", {"task_id": TASK_ID})

    assert not is_valid("add_comment", {"task_id": TASK_ID})
    assert not is_valid("add_comment", {"task_id": TASK_ID, "comment_text": ""})
    assert not is_valid(
        "add_comment", {"task_id": TASK_ID, "comment_text": "x" * 10001}
    )
    assert not is_valid(
        "add_comment",
        {"task_id": TASK_ID, "comment_text": "x", "notify_all": "yes"},
    )
    assert is_valid("add_comment", {"task_id": TASK_ID, "comment_text": "x"})

    assert not is_valid("delete_task", {})
    assert not is_valid("delete_task", {"task_id": "bad/id"})
    assert not is_valid("get_task", {"task_id": "../etc"})

    for name, validator in validators.items():
        assert not validator.is_valid({"unexpected_property": 1}), name


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"user": USER}))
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
    http = _install(monkeypatch, example, response=FakeResponse(status_code, {"user": USER}))
    assert plugin.connect().status is expected
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/user"
    assert call["headers"]["Authorization"] == TOKEN
    assert not call["headers"]["Authorization"].startswith("Bearer ")
    assert call["headers"]["Accept"] == "application/json"
    assert call["timeout"] == example.PROBE_TIMEOUT
    assert 0 < call["timeout"] < 60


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
def test_ping_status_matrix(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    expected: Status,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(status_code, {"user": USER}))
    assert plugin.ping() is expected
    assert http.calls[0]["url"] == f"{API_BASE}/user"


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"user": USER}))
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


@pytest.mark.parametrize("bad_token", ["", "   ", "bad\nToken", "bad\rToken", "bad\x00Token"])
def test_malformed_stored_token_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_token: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=bad_token)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"user": USER}))
    assert plugin.connect().status is Status.NOT_CONNECTED
    assert plugin.ping() is Status.NOT_CONNECTED
    result = plugin.invoke_tool("list_workspaces", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


# ---------------------------------------------------------------------------
# whoami
# ---------------------------------------------------------------------------


def test_whoami_returns_only_safe_user_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"user": USER}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["mode"] == "api_key"
    assert result.result["credential_present"] is True
    assert result.result["base_url"] == API_BASE
    assert result.result["user"] == {
        "id": 123,
        "username": "alice",
        "email": "alice@example.com",
        "color": "#ff00aa",
        "profilePicture": "https://example.com/avatar.png",
        "timezone": "UTC",
    }
    assert "secret" not in json.dumps(result.result)
    assert TOKEN not in json.dumps(result.result)
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/user"
    assert call["headers"]["Authorization"] == TOKEN


def test_whoami_without_key_is_auth_expired_and_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"user": USER}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("tool_name", "args", "payload"), TOOL_CALLS)
def test_every_tool_success(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: dict[str, Any],
    payload: Any,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is True, tool_name
    assert result.result is not None


def test_list_workspaces_curates_and_counts_members(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "teams": [
            {
                "id": TEAM_ID,
                "name": "Acme",
                "color": "#fff",
                "avatar": "avatar.png",
                "members": [{"user": USER}, {"user": USER}],
                "secret": "DROP_ME",
            },
            "not-a-dict",
        ]
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_workspaces", {})
    assert result.ok is True
    assert result.result == {
        "workspaces": [
            {
                "id": TEAM_ID,
                "name": "Acme",
                "color": "#fff",
                "avatar": "avatar.png",
                "member_count": 2,
            }
        ],
        "count": 1,
    }
    assert "DROP_ME" not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/team"


def test_list_spaces_curates_and_forwards_archived(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"spaces": [SPACE]}))
    result = plugin.invoke_tool("list_spaces", {"team_id": TEAM_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["spaces"][0] == {
        "id": SPACE_ID,
        "name": "Engineering",
        "private": False,
        "status": "active",
        "archived": False,
        "multiple_assignees": True,
    }
    assert "DROP_ME" not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/team/{TEAM_ID}/space"
    assert http.calls[0]["params"] == {"archived": "false"}

    plugin.invoke_tool("list_spaces", {"team_id": TEAM_ID, "archived": True})
    assert http.calls[1]["params"] == {"archived": "true"}


def test_get_space_path_and_result(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, SPACE))
    result = plugin.invoke_tool("get_space", {"space_id": SPACE_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["space"]["id"] == SPACE_ID
    assert "DROP_ME" not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/space/{SPACE_ID}"


def test_list_folders_curates_and_forwards_archived(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"folders": [FOLDER]}))
    result = plugin.invoke_tool("list_folders", {"space_id": SPACE_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["folders"][0] == {
        "id": FOLDER_ID,
        "name": "Roadmap",
        "hidden": False,
        "archived": False,
        "task_count": 3,
        "space": {"id": SPACE_ID, "name": "Engineering"},
    }
    assert "DROP_ME" not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/space/{SPACE_ID}/folder"
    assert http.calls[0]["params"] == {"archived": "false"}

    plugin.invoke_tool("list_folders", {"space_id": SPACE_ID, "archived": True})
    assert http.calls[1]["params"] == {"archived": "true"}


def test_list_lists_folder_and_space_paths(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"lists": [LIST_OBJ]}))
    folder_result = plugin.invoke_tool("list_lists", {"folder_id": FOLDER_ID})
    assert folder_result.ok is True
    assert folder_result.result is not None
    assert folder_result.result["count"] == 1
    assert folder_result.result["lists"][0]["id"] == LIST_ID
    assert folder_result.result["lists"][0]["status"] == {
        "status": "open",
        "type": "open",
        "color": "#00ff00",
    }
    assert "DROP_ME" not in json.dumps(folder_result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/folder/{FOLDER_ID}/list"
    assert http.calls[0]["params"] == {"archived": "false"}

    space_result = plugin.invoke_tool(
        "list_lists", {"space_id": SPACE_ID, "archived": True}
    )
    assert space_result.ok is True
    assert http.calls[1]["url"] == f"{API_BASE}/space/{SPACE_ID}/list"
    assert http.calls[1]["params"] == {"archived": "true"}


def test_get_list_path_and_result(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, LIST_OBJ))
    result = plugin.invoke_tool("get_list", {"list_id": LIST_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["list"]["id"] == LIST_ID
    assert "DROP_ME" not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/list/{LIST_ID}"


def test_list_tasks_defaults_and_curates(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"tasks": [TASK, "not-a-dict"], "last_page": False}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_tasks", {"list_id": LIST_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["page"] == 0
    assert result.result["last_page"] is False
    assert result.result["next_page"] == 1
    task = result.result["tasks"][0]
    assert task["id"] == TASK_ID
    assert task["tags"] == ["bug", "urgent"]
    assert task["status"] == {"status": "open", "type": "open", "color": "#00ff00"}
    assert task["priority"] == {"id": "2", "priority": "high", "color": "#ffaa00"}
    assert task["assignees"][0]["username"] == "alice"
    assert "secret" not in json.dumps(task)
    assert "DROP_ME" not in json.dumps(result.result)
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/list/{LIST_ID}/task"
    assert call["params"] == {
        "page": 0,
        "archived": "false",
        "include_closed": "false",
        "subtasks": "false",
    }


def test_list_tasks_forwards_filters_and_clamps_page(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"tasks": [], "last_page": True}),
    )
    result = plugin.invoke_tool(
        "list_tasks",
        {
            "list_id": LIST_ID,
            "page": 500,
            "archived": True,
            "include_closed": True,
            "subtasks": True,
            "statuses": ["open", "in progress"],
            "assignees": [12, 34],
            "order_by": "due_date",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["page"] == example.MAX_PAGE
    assert result.result["last_page"] is True
    assert result.result["next_page"] is None
    assert http.calls[0]["params"] == {
        "page": example.MAX_PAGE,
        "archived": "true",
        "include_closed": "true",
        "subtasks": "true",
        "statuses[]": ["open", "in progress"],
        "assignees[]": [12, 34],
        "order_by": "due_date",
    }


def test_list_tasks_last_page_controls_next_page(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"tasks": [], "last_page": False}),
    )
    result = plugin.invoke_tool("list_tasks", {"list_id": LIST_ID, "page": 3})
    assert result.result is not None
    assert result.result["next_page"] == 4


def test_get_task_path_and_result(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, TASK))
    result = plugin.invoke_tool("get_task", {"task_id": TASK_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["task"]["id"] == TASK_ID
    assert "DROP_ME" not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/task/{TASK_ID}"


def test_create_task_full_and_minimal_bodies(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, TASK))
    result = plugin.invoke_tool(
        "create_task",
        {
            "list_id": LIST_ID,
            "name": "New task",
            "description": "Desc",
            "status": "open",
            "priority": 2,
            "assignees": [123, 456],
            "due_date": "1700000000000",
            "tags": ["bug", "urgent"],
            "parent": TASK_ID,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["task"]["id"] == TASK_ID
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/list/{LIST_ID}/task"
    assert call["json"] == {
        "name": "New task",
        "description": "Desc",
        "status": "open",
        "priority": 2,
        "assignees": [123, 456],
        "due_date": 1700000000000,
        "tags": ["bug", "urgent"],
        "parent": TASK_ID,
    }

    minimal = plugin.invoke_tool("create_task", {"list_id": LIST_ID, "name": "Minimal"})
    assert minimal.ok is True
    assert http.calls[1]["json"] == {"name": "Minimal"}


def test_update_task_builds_body_with_provided_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, TASK))
    result = plugin.invoke_tool(
        "update_task",
        {
            "task_id": TASK_ID,
            "name": "Updated",
            "description": "",
            "priority": 3,
            "due_date": 1700000000001,
            "archived": True,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["task"]["id"] == TASK_ID
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_BASE}/task/{TASK_ID}"
    assert call["json"] == {
        "name": "Updated",
        "description": "",
        "priority": 3,
        "due_date": 1700000000001,
        "archived": True,
    }


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(204, None),
        FakeResponse(200, None, json_raises=True, content=b""),
        FakeResponse(200, None, json_raises=True, text=""),
        FakeResponse(200, {"ok": True}),
    ],
)
def test_delete_task_handles_empty_and_json_success(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    response: FakeResponse,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=response)
    result = plugin.invoke_tool("delete_task", {"task_id": TASK_ID})
    assert result.ok is True
    assert result.result == {"deleted": True, "task_id": TASK_ID}
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/task/{TASK_ID}"
    assert call["json"] is None


def test_delete_task_rejects_non_empty_malformed_json(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, None, json_raises=True, content=b"not json"),
    )
    result = plugin.invoke_tool("delete_task", {"task_id": TASK_ID})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_add_comment_builds_body_and_curates(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, COMMENT))
    result = plugin.invoke_tool(
        "add_comment",
        {"task_id": TASK_ID, "comment_text": "Hello", "notify_all": True},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["comment"]["id"] == COMMENT_ID
    assert result.result["comment"]["comment_text"] == "Looks good"
    assert "DROP_ME" not in json.dumps(result.result)
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/task/{TASK_ID}/comment"
    assert call["json"] == {"comment_text": "Hello", "notify_all": True}

    plugin.invoke_tool("add_comment", {"task_id": TASK_ID, "comment_text": "Minimal"})
    assert http.calls[1]["json"] == {"comment_text": "Minimal"}


def test_add_comment_falls_back_to_comment_blocks(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "id": "c2",
        "comment": [{"text": "Hello "}, {"text": "world"}],
        "user": USER,
        "date": "1700000000000",
    }
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("add_comment", {"task_id": TASK_ID, "comment_text": "Hi"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["comment"]["comment_text"] == "Hello world"


def test_list_comments_curates_and_reports_last_page(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "comments": [
            COMMENT,
            {
                "id": "c2",
                "comment": [{"text": "a"}, {"text": "b"}],
                "user": USER,
                "resolved": True,
                "reply_count": 0,
            },
            "not-a-dict",
        ],
        "last_page": True,
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_comments", {"task_id": TASK_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 2
    assert result.result["last_page"] is True
    assert result.result["comments"][0]["id"] == COMMENT_ID
    assert result.result["comments"][1]["comment_text"] == "ab"
    assert "DROP_ME" not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/task/{TASK_ID}/comment"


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
        (409, "conflict", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
        (503, "upstream_unavailable", True),
    ],
)
def test_status_mapping_get(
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
        response=FakeResponse(status_code, {"error": f"raw {TOKEN} SECRET_BODY"}),
    )
    result = plugin.invoke_tool("list_workspaces", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    assert "SECRET_BODY" not in result.error.message
    assert TOKEN not in result.error.message


@pytest.mark.parametrize(
    ("status_code", "code", "retryable"),
    [
        (400, "upstream_error", False),
        (401, "auth_expired", False),
        (404, "not_found", False),
        (409, "conflict", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
    ],
)
def test_status_mapping_write(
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
        response=FakeResponse(status_code, {"error": f"raw {TOKEN} SECRET_BODY"}),
    )
    result = plugin.invoke_tool("create_task", {"list_id": LIST_ID, "name": "New"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    assert "SECRET_BODY" not in result.error.message
    assert TOKEN not in result.error.message


@pytest.mark.parametrize(
    "exc", [requests.Timeout("slow"), requests.ConnectionError("down")]
)
def test_network_errors_map_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=exc)
    result = plugin.invoke_tool("list_workspaces", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    read_result = plugin.invoke_tool("list_workspaces", {})
    assert read_result.ok is False
    assert read_result.error is not None
    assert read_result.error.code == "upstream_unavailable"
    assert read_result.error.retryable is True
    write_result = plugin.invoke_tool("create_task", {"list_id": LIST_ID, "name": "New"})
    assert write_result.ok is False
    assert write_result.error is not None
    assert write_result.error.code == "upstream_unavailable"
    assert write_result.error.retryable is True


@pytest.mark.parametrize(
    ("tool_name", "args", "payload"),
    [
        ("whoami", {}, {"user": "bad"}),
        ("whoami", {}, []),
        ("list_workspaces", {}, []),
        ("list_workspaces", {}, {"teams": "bad"}),
        ("list_spaces", {"team_id": TEAM_ID}, {"spaces": "bad"}),
        ("get_space", {"space_id": SPACE_ID}, []),
        ("list_folders", {"space_id": SPACE_ID}, {"folders": "bad"}),
        ("list_lists", {"folder_id": FOLDER_ID}, {"lists": "bad"}),
        ("get_list", {"list_id": LIST_ID}, []),
        ("list_tasks", {"list_id": LIST_ID}, {"tasks": "bad"}),
        ("get_task", {"task_id": TASK_ID}, []),
        ("create_task", {"list_id": LIST_ID, "name": "New"}, []),
        ("update_task", {"task_id": TASK_ID, "name": "Updated"}, []),
        ("add_comment", {"task_id": TASK_ID, "comment_text": "Hi"}, []),
        ("list_comments", {"task_id": TASK_ID}, {"comments": "bad"}),
    ],
)
def test_malformed_response_shapes_map_to_upstream_unavailable(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: dict[str, Any],
    payload: Any,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


@pytest.mark.parametrize(
    ("status_code", "code", "retryable"),
    [
        (400, "upstream_error", False),
        (401, "auth_expired", False),
        (403, "auth_expired", False),
        (404, "not_found", False),
        (409, "conflict", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
        (503, "upstream_unavailable", True),
    ],
)
def test_every_tool_status_mapping(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    code: str,
    retryable: bool,
) -> None:
    for tool_name, args, _payload in TOOL_CALLS:
        plugin, _, _, _ = _make_plugin(example)
        _install(
            monkeypatch,
            example,
            response=FakeResponse(status_code, {"error": f"raw {TOKEN} SECRET_BODY"}),
        )
        result = plugin.invoke_tool(tool_name, args)
        assert result.ok is False, tool_name
        assert result.error is not None, tool_name
        assert result.error.code == code, tool_name
        assert result.error.retryable is retryable, tool_name
        assert TOKEN not in result.error.message, tool_name
        assert "SECRET_BODY" not in result.error.message, tool_name


def test_every_tool_malformed_json_and_network_errors(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for tool_name, args, _payload in TOOL_CALLS:
        plugin, _, _, _ = _make_plugin(example)
        _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
        malformed = plugin.invoke_tool(tool_name, args)
        assert malformed.ok is False, tool_name
        assert malformed.error is not None
        assert malformed.error.code == "upstream_unavailable", tool_name
        assert malformed.error.retryable is True, tool_name

        plugin, _, _, _ = _make_plugin(example)
        _install(monkeypatch, example, exc=requests.Timeout("slow"))
        timed_out = plugin.invoke_tool(tool_name, args)
        assert timed_out.ok is False, tool_name
        assert timed_out.error is not None
        assert timed_out.error.code == "upstream_unavailable", tool_name
        assert timed_out.error.retryable is True, tool_name


def test_every_tool_without_key_is_auth_expired_and_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for tool_name, args, _payload in TOOL_CALLS:
        plugin, _, _, _ = _make_plugin(example, key=None)
        http = _install(monkeypatch, example, response=FakeResponse(200, {}))
        result = plugin.invoke_tool(tool_name, args)
        assert result.ok is False, tool_name
        assert result.error is not None
        assert result.error.code == "auth_expired", tool_name
        assert http.calls == [], tool_name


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


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("list_spaces", {}),
        ("get_space", {}),
        ("list_folders", {}),
        ("list_lists", {}),
        ("get_list", {}),
        ("list_tasks", {}),
        ("get_task", {}),
        ("create_task", {"list_id": LIST_ID}),
        ("update_task", {}),
        ("delete_task", {}),
        ("add_comment", {"task_id": TASK_ID}),
        ("list_comments", {}),
    ],
)
def test_missing_required_argument_is_invalid_and_makes_no_request(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "   ",
        "../etc",
        "a/b",
        "a b",
        "a#b",
        "abc$",
        "id\nx",
        "id\rx",
        "x" * 65,
    ],
)
def test_ids_reject_unsafe_values_across_tools(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    id_tools: list[tuple[str, dict[str, Any], str]] = [
        ("list_spaces", {}, "team_id"),
        ("get_space", {}, "space_id"),
        ("list_folders", {}, "space_id"),
        ("list_lists", {}, "folder_id"),
        ("list_lists", {}, "space_id"),
        ("get_list", {}, "list_id"),
        ("list_tasks", {}, "list_id"),
        ("get_task", {}, "task_id"),
        ("create_task", {"list_id": LIST_ID, "name": "x"}, "list_id"),
        ("update_task", {"task_id": TASK_ID, "name": "x"}, "task_id"),
        ("delete_task", {}, "task_id"),
        ("add_comment", {"task_id": TASK_ID, "comment_text": "x"}, "task_id"),
        ("list_comments", {}, "task_id"),
    ]
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    for tool_name, base_args, key in id_tools:
        args = dict(base_args)
        args[key] = bad_id
        result = plugin.invoke_tool(tool_name, args)
        assert result.ok is False, (tool_name, key, bad_id)
        assert result.error is not None
        assert result.error.code == "invalid_arguments", (tool_name, key, bad_id)
    assert http.calls == []


def test_list_lists_rejects_both_or_neither_scope(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"lists": []}))
    both = plugin.invoke_tool(
        "list_lists", {"folder_id": FOLDER_ID, "space_id": SPACE_ID}
    )
    assert both.ok is False
    assert both.error is not None
    assert both.error.code == "invalid_arguments"
    neither = plugin.invoke_tool("list_lists", {})
    assert neither.ok is False
    assert neither.error is not None
    assert neither.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_page", [-1, -100, True, False, "1", 1.5, None])
def test_list_tasks_rejects_invalid_page(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_page: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"tasks": []}))
    result = plugin.invoke_tool("list_tasks", {"list_id": LIST_ID, "page": bad_page})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("statuses", "not-a-list"),
        ("statuses", []),
        ("statuses", ["open"] * 51),
        ("statuses", [123]),
        ("statuses", [""]),
        ("statuses", ["bad\nstatus"]),
        ("statuses", ["x" * 201]),
        ("assignees", "not-a-list"),
        ("assignees", []),
        ("assignees", [1] * 51),
        ("assignees", [0]),
        ("assignees", [-1]),
        ("assignees", [True]),
        ("assignees", ["123"]),
        ("order_by", "name"),
        ("order_by", 123),
        ("archived", "yes"),
        ("include_closed", "yes"),
        ("subtasks", 1),
    ],
)
def test_list_tasks_rejects_invalid_filters(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    bad_value: Any,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"tasks": []}))
    args: dict[str, Any] = {"list_id": LIST_ID, field: bad_value}
    result = plugin.invoke_tool("list_tasks", args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    ("extra_args", "valid"),
    [
        ({"name": ""}, False),
        ({"name": "   "}, False),
        ({"name": "x" * 256}, False),
        ({"name": "bad\nname"}, False),
        ({"description": "x" * 20001}, False),
        ({"description": 123}, False),
        ({"status": ""}, False),
        ({"status": "bad\nstatus"}, False),
        ({"status": "x" * 201}, False),
        ({"priority": 0}, False),
        ({"priority": 5}, False),
        ({"priority": -1}, False),
        ({"priority": True}, False),
        ({"priority": "2"}, False),
        ({"priority": 2.5}, False),
        ({"priority": 1}, True),
        ({"priority": 4}, True),
        ({"assignees": "not-a-list"}, False),
        ({"assignees": []}, False),
        ({"assignees": [1] * 51}, False),
        ({"assignees": [0]}, False),
        ({"assignees": [True]}, False),
        ({"due_date": -1}, False),
        ({"due_date": True}, False),
        ({"due_date": 1.5}, False),
        ({"due_date": "abc"}, False),
        ({"due_date": "123456789012345678901"}, False),
        ({"due_date": 10**17}, False),
        ({"due_date": "1700000000000"}, True),
        ({"tags": "not-a-list"}, False),
        ({"tags": []}, False),
        ({"tags": ["t"] * 51}, False),
        ({"tags": [""]}, False),
        ({"tags": ["bad\ntag"]}, False),
        ({"tags": ["x" * 256]}, False),
        ({"parent": "bad/id"}, False),
    ],
)
def test_create_task_validation(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: dict[str, Any],
    valid: bool,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, TASK))
    args: dict[str, Any] = {"list_id": LIST_ID, "name": "New task", **extra_args}
    result = plugin.invoke_tool("create_task", args)
    if valid:
        assert result.ok is True
        assert len(http.calls) == 1
    else:
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
        assert http.calls == []


def test_update_task_rejects_empty_update(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, TASK))
    result = plugin.invoke_tool("update_task", {"task_id": TASK_ID})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "extra_args",
    [
        {"name": ""},
        {"name": "x" * 256},
        {"description": "x" * 20001},
        {"description": 123},
        {"status": "bad\nstatus"},
        {"priority": 0},
        {"priority": 5},
        {"priority": True},
        {"assignees": []},
        {"assignees": [0]},
        {"due_date": "abc"},
        {"due_date": -1},
        {"archived": "yes"},
    ],
)
def test_update_task_rejects_invalid_fields(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, TASK))
    args: dict[str, Any] = {"task_id": TASK_ID, **extra_args}
    result = plugin.invoke_tool("update_task", args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "extra_args",
    [
        {"comment_text": ""},
        {"comment_text": "   "},
        {"comment_text": "x" * 10001},
        {"comment_text": 123},
        {"comment_text": "x", "notify_all": "yes"},
        {"comment_text": "x", "notify_all": 1},
    ],
)
def test_add_comment_validation(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, COMMENT))
    args: dict[str, Any] = {"task_id": TASK_ID, **extra_args}
    result = plugin.invoke_tool("add_comment", args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("list_spaces", {"team_id": TEAM_ID}),
        ("list_folders", {"space_id": SPACE_ID}),
        ("list_lists", {"folder_id": FOLDER_ID}),
    ],
)
def test_hierarchy_tools_reject_bad_archived(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(tool_name, {**args, "archived": "yes"})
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
    monkeypatch.setenv(BASE_URL_ENV, "https://clickup.internal/api/v2/")
    http = _install(monkeypatch, example, response=FakeResponse(200, {"teams": []}))
    plugin.invoke_tool("list_workspaces", {})
    assert http.calls[0]["url"] == "https://clickup.internal/api/v2/team"


def test_timeout_constants_are_finite(example: Any) -> None:
    assert example.HTTP_TIMEOUT == 20.0
    assert example.PROBE_TIMEOUT == 5.0
    assert 0 < example.HTTP_TIMEOUT < 60
    assert 0 < example.PROBE_TIMEOUT < 60


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    probe_http = _install(
        monkeypatch, example, response=FakeResponse(200, {"user": USER})
    )
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("whoami", {})
    assert probe_http.calls
    assert probe_http.calls[0]["timeout"] == example.PROBE_TIMEOUT
    assert probe_http.calls[1]["timeout"] == example.PROBE_TIMEOUT
    assert probe_http.calls[2]["timeout"] == example.HTTP_TIMEOUT

    tool_http = _install(
        monkeypatch, example, response=FakeResponse(200, {"teams": []})
    )
    plugin.invoke_tool("list_workspaces", {})
    assert tool_http.calls[0]["timeout"] == example.HTTP_TIMEOUT
    for call in probe_http.calls + tool_http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60


def test_http_helper_uses_finite_default_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    signature = inspect.signature(example._request)
    default = signature.parameters["timeout"].default
    assert isinstance(default, (int, float))
    assert 0 < default < 60

    calls: list[dict[str, Any]] = []

    def recorder(method: str, url: str, **kwargs: Any) -> FakeResponse:
        calls.append({"method": method, "url": url, **kwargs})
        return FakeResponse(200, {})

    monkeypatch.setattr(requests, "request", recorder)
    example._request("GET", "https://example.test/api", timeout=1.5)
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == "https://example.test/api"
    assert calls[0]["timeout"] == 1.5


def test_no_token_material_in_results_descriptions_schemas_logs_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    results = []
    for tool_name, args, payload in TOOL_CALLS:
        _install(monkeypatch, example, response=FakeResponse(200, payload))
        results.append(plugin.invoke_tool(tool_name, args))
    _install(
        monkeypatch,
        example,
        response=FakeResponse(400, {"error": f"raw {TOKEN} SECRET_BODY"}),
    )
    results.append(plugin.invoke_tool("list_workspaces", {}))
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
    assert TOKEN not in str(storage.list_keys())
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
    big_task = dict(TASK)
    big_task["description"] = "x" * 200_000
    _install(monkeypatch, example, response=FakeResponse(200, big_task))
    result = plugin.invoke_tool("get_task", {"task_id": TASK_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["truncated"] is True
    assert result.result["original_size_chars"] > example.MAX_OUTPUT_CHARS
    assert len(result.result["preview"]) == example.MAX_OUTPUT_CHARS
    assert len(repr(result.result)) < example.MAX_OUTPUT_CHARS + 500


def test_readme_documents_setup_and_environment() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    assert "CUSTOM_MCP_CLICKUP_BASE_URL" in text
    assert "core.api_key" in text
    assert "Authorization: <token>" in text
    assert "https://api.clickup.com/api/v2" in text
    assert "DESTRUCTIVE" in text
    assert "api_key" in text


def test_package_zip_validates_without_warnings() -> None:
    from custom_mcp.plugins.packaging import validate_package

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in (MANIFEST_PATH, PLUGIN_PATH, README_PATH):
            archive.write(path, path.name)
    validated = validate_package(
        buffer.getvalue(), max_size_bytes=20 * 1024 * 1024
    )
    assert validated.manifest.name == "clickup"
    assert validated.manifest.entry_class == "ClickUpPlugin"
    assert validated.warnings == ()
    assert {entry.path for entry in validated.entries} == {
        "manifest.json",
        "plugin.py",
        "README.md",
    }





