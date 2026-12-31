"""Unit tests for the ``asana`` connector plugin.

The example module is imported directly from ``plugin_examples/asana`` and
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "asana"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_ASANA_BASE_URL"
API_BASE = "https://asana.test/api/1.0"
TOKEN = "asana_pat_test_1234567890abcdef"

WORKSPACE = "1111111111111111"
PROJECT = "2222222222222222"
TASK = "3333333333333333"
USER = "4444444444444444"
SECTION = "5555555555555555"

ALL_TOOLS = {
    "whoami",
    "list_workspaces",
    "list_projects",
    "get_project",
    "list_tasks",
    "get_task",
    "create_task",
    "update_task",
    "delete_task",
    "list_stories",
    "add_comment",
    "list_users",
    "list_teams",
    "list_sections",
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
    spec = importlib.util.spec_from_file_location("asana_plugin_under_test", PLUGIN_PATH)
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
        slug="asana",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/asana/oauth/callback",
    )
    return module.AsanaPlugin(ctx), storage, secrets, logs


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


def _envelope(data: Any, *, next_offset: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"data": data}
    if next_offset is not None:
        body["next"] = {
            "offset": next_offset,
            "uri": f"{API_BASE}/tasks?offset={next_offset}&limit=25",
        }
    return body


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "asana"
    assert parsed["display_name"] == "Asana"
    assert parsed["entry"] == "plugin:AsanaPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "asana"
    assert manifest.entry_class == "AsanaPlugin"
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
    assert len(names) == 14
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
    assert set(names) == ALL_TOOLS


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


def test_delete_task_is_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" in tools["delete_task"].description.upper()


def test_side_effect_tools_are_described_as_side_effects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in ("create_task", "update_task", "add_comment"):
        assert "side effect" in tools[name].description.lower()


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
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
    http = _install(
        monkeypatch, example, response=FakeResponse(status_code, _envelope({"gid": USER}))
    )
    assert plugin.connect().status is expected
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/users/me"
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
    _install(monkeypatch, example, response=FakeResponse(status_code, _envelope({})))
    assert plugin.ping() is expected


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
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


def test_whoami_returns_safe_subset_and_not_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "gid": USER,
        "name": "Ada Lovelace",
        "email": "ada@example.com",
        "photo": {"image_21x21": "https://example.com/photo.png"},
        "workspaces": [{"gid": WORKSPACE}],
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(payload)))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["user"] == {
        "gid": USER,
        "name": "Ada Lovelace",
        "email": "ada@example.com",
    }
    assert result.result["mode"] == "api_key"
    assert result.result["credential_present"] is True
    assert result.result["base_url"] == API_BASE
    assert TOKEN not in json.dumps(result.result)
    assert http.calls[0]["url"] == f"{API_BASE}/users/me"


def test_whoami_without_key_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_list_workspaces_returns_items(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = [{"gid": WORKSPACE, "name": "Acme"}]
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope(payload)))
    result = plugin.invoke_tool("list_workspaces", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["workspaces"] == payload
    assert result.result["count"] == 1
    assert result.result["next_offset"] is None
    assert http.calls[0]["url"] == f"{API_BASE}/workspaces"


def test_list_projects_defaults_limit_and_forwards_archived(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            _envelope([{"gid": PROJECT}], next_offset="abc"),
        ),
    )
    result = plugin.invoke_tool("list_projects", {"workspace": WORKSPACE, "archived": True})
    assert result.ok is True
    assert result.result is not None
    assert result.result["projects"] == [{"gid": PROJECT}]
    assert result.result["count"] == 1
    assert result.result["limit"] == example.DEFAULT_LIMIT
    assert result.result["next_offset"] == "abc"
    assert "uri" not in json.dumps(result.result)
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/workspaces/{WORKSPACE}/projects"
    assert call["params"] == {
        "limit": example.DEFAULT_LIMIT,
        "archived": "true",
    }


def test_list_projects_passes_offset_and_clamps_limit(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    result = plugin.invoke_tool(
        "list_projects",
        {"workspace": WORKSPACE, "archived": False, "limit": 1000, "offset": "tok"},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["limit"] == example.MAX_LIMIT
    assert http.calls[0]["params"] == {
        "limit": example.MAX_LIMIT,
        "offset": "tok",
        "archived": "false",
    }


def test_get_project_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, _envelope({"gid": PROJECT}))
    )
    result = plugin.invoke_tool("get_project", {"project_gid": PROJECT})
    assert result.ok is True
    assert result.result == {"project": {"gid": PROJECT}}
    assert http.calls[0]["url"] == f"{API_BASE}/projects/{PROJECT}"


def test_list_tasks_by_project(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, _envelope([{"gid": TASK}], next_offset="next1")),
    )
    result = plugin.invoke_tool(
        "list_tasks",
        {
            "project": PROJECT,
            "completed_since": "2026-01-15T00:00:00Z",
            "limit": 10,
            "offset": "prev",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["tasks"] == [{"gid": TASK}]
    assert result.result["next_offset"] == "next1"
    assert result.result["limit"] == 10
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/tasks"
    assert call["params"] == {
        "limit": 10,
        "offset": "prev",
        "project": PROJECT,
        "completed_since": "2026-01-15T00:00:00Z",
    }


def test_list_tasks_by_workspace_and_assignee(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    result = plugin.invoke_tool(
        "list_tasks",
        {"workspace": WORKSPACE, "assignee": "me", "completed_since": "now"},
    )
    assert result.ok is True
    assert http.calls[0]["params"] == {
        "limit": example.DEFAULT_LIMIT,
        "workspace": WORKSPACE,
        "assignee": "me",
        "completed_since": "now",
    }


def test_list_tasks_by_workspace_and_section(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    result = plugin.invoke_tool(
        "list_tasks", {"workspace": WORKSPACE, "section": SECTION}
    )
    assert result.ok is True
    assert http.calls[0]["params"] == {
        "limit": example.DEFAULT_LIMIT,
        "workspace": WORKSPACE,
        "section": SECTION,
    }


def test_get_task_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, _envelope({"gid": TASK}))
    )
    result = plugin.invoke_tool("get_task", {"task_gid": TASK})
    assert result.ok is True
    assert result.result == {"task": {"gid": TASK}}
    assert http.calls[0]["url"] == f"{API_BASE}/tasks/{TASK}"


def test_create_task_builds_data_wrapper(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(201, _envelope({"gid": TASK}))
    )
    result = plugin.invoke_tool(
        "create_task",
        {
            "name": "Ship it",
            "notes": "Details",
            "workspace": WORKSPACE,
            "assignee": "me",
            "due_on": "2026-12-31",
            "completed": False,
        },
    )
    assert result.ok is True
    assert result.result == {"task": {"gid": TASK}}
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/tasks"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["json"] == {
        "data": {
            "name": "Ship it",
            "notes": "Details",
            "workspace": WORKSPACE,
            "assignee": "me",
            "due_on": "2026-12-31",
            "completed": False,
        }
    }


def test_create_task_with_projects_only(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=FakeResponse(201, _envelope({"gid": TASK}))
    )
    result = plugin.invoke_tool(
        "create_task", {"name": "Ship it", "projects": [PROJECT]}
    )
    assert result.ok is True
    assert http.calls[0]["json"] == {
        "data": {"name": "Ship it", "projects": [PROJECT]}
    }


def test_update_task_sends_body(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, _envelope({"gid": TASK, "completed": True})),
    )
    result = plugin.invoke_tool(
        "update_task",
        {
            "task_gid": TASK,
            "name": "Renamed",
            "notes": "Updated",
            "completed": True,
            "assignee": USER,
            "due_on": "2026-01-02",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["task"]["completed"] is True
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_BASE}/tasks/{TASK}"
    assert call["json"] == {
        "data": {
            "name": "Renamed",
            "notes": "Updated",
            "completed": True,
            "assignee": USER,
            "due_on": "2026-01-02",
        }
    }


def test_delete_task_handles_204_no_content(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None, json_raises=True))
    result = plugin.invoke_tool("delete_task", {"task_gid": TASK})
    assert result.ok is True
    assert result.result == {"deleted": True, "task_gid": TASK}
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/tasks/{TASK}"


def test_delete_task_accepts_json_envelope(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, _envelope({"gid": TASK})))
    result = plugin.invoke_tool("delete_task", {"task_gid": TASK})
    assert result.ok is True
    assert result.result == {"deleted": True, "task_gid": TASK}


def test_list_stories_path_and_pagination(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, _envelope([{"gid": "9"}], next_offset="o2")),
    )
    result = plugin.invoke_tool(
        "list_stories", {"task_gid": TASK, "limit": 5, "offset": "o1"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["stories"] == [{"gid": "9"}]
    assert result.result["next_offset"] == "o2"
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/tasks/{TASK}/stories"
    assert call["params"] == {"limit": 5, "offset": "o1"}


def test_add_comment_posts_story(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(201, _envelope({"gid": "77", "text": "Hello"})),
    )
    result = plugin.invoke_tool("add_comment", {"task_gid": TASK, "text": "Hello"})
    assert result.ok is True
    assert result.result == {"story": {"gid": "77", "text": "Hello"}}
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/tasks/{TASK}/stories"
    assert call["json"] == {"data": {"text": "Hello"}}


def test_list_users_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([{"gid": USER}])))
    result = plugin.invoke_tool("list_users", {"workspace": WORKSPACE})
    assert result.ok is True
    assert result.result is not None
    assert result.result["users"] == [{"gid": USER}]
    assert http.calls[0]["url"] == f"{API_BASE}/workspaces/{WORKSPACE}/users"


def test_list_teams_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([{"gid": "8"}])))
    result = plugin.invoke_tool("list_teams", {"workspace": WORKSPACE, "limit": 3})
    assert result.ok is True
    assert result.result is not None
    assert result.result["teams"] == [{"gid": "8"}]
    assert http.calls[0]["url"] == f"{API_BASE}/workspaces/{WORKSPACE}/teams"
    assert http.calls[0]["params"] == {"limit": 3}


def test_list_sections_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([{"gid": SECTION}])))
    result = plugin.invoke_tool("list_sections", {"project_gid": PROJECT})
    assert result.ok is True
    assert result.result is not None
    assert result.result["sections"] == [{"gid": SECTION}]
    assert http.calls[0]["url"] == f"{API_BASE}/projects/{PROJECT}/sections"


# ---------------------------------------------------------------------------
# Error mapping and envelopes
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
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            status_code,
            {"errors": [{"message": "SECRET_UPSTREAM_BODY", "help": "raw"}]},
        ),
    )
    result = plugin.invoke_tool("list_projects", {"workspace": WORKSPACE})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    assert "SECRET_UPSTREAM_BODY" not in result.error.message


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("list_projects", {"workspace": WORKSPACE})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_projects", {"workspace": WORKSPACE})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_missing_data_envelope_is_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"unexpected": True}))
    result = plugin.invoke_tool("get_task", {"task_gid": TASK})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_wrong_data_type_is_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, _envelope({"not": "a list"})))
    result = plugin.invoke_tool("list_workspaces", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_tool_without_key_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    result = plugin.invoke_tool("list_projects", {"workspace": WORKSPACE})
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


def test_non_dict_args_are_invalid(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("whoami", [])
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"


def test_output_is_bounded(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    big = [{"gid": str(i), "name": "x" * 1000} for i in range(500)]
    _install(monkeypatch, example, response=FakeResponse(200, _envelope(big)))
    result = plugin.invoke_tool("list_workspaces", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["truncated"] is True
    assert "original_size_chars" in result.result
    assert len(json.dumps(result.result)) < example.MAX_OUTPUT_CHARS + 5000


# ---------------------------------------------------------------------------
# Argument validation
# ---------------------------------------------------------------------------


def test_missing_required_argument_is_invalid_and_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("get_project", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_gid", ["abc", "-1", "1/2", "1 2", "", "   ", "1" * 33, "12a", "0x10"]
)
def test_gid_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_gid: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("get_project", {"project_gid": bad_gid})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_non_string_gid_is_invalid(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("get_project", {"project_gid": 123})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_date", ["2026-1-1", "31-12-2026", "2026-13-01", "2026-02-30", "tomorrow", ""]
)
def test_due_on_rejects_invalid_dates(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_date: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_task", {"name": "Task", "workspace": WORKSPACE, "due_on": bad_date}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_list_tasks_requires_filter(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    for args in (
        {},
        {"workspace": WORKSPACE},
        {"assignee": "me"},
        {"section": SECTION},
        {"workspace": WORKSPACE, "project": None},
    ):
        result = plugin.invoke_tool("list_tasks", args)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_list_tasks_rejects_bad_completed_since(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    result = plugin.invoke_tool(
        "list_tasks", {"project": PROJECT, "completed_since": "yesterday"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_task_requires_workspace_or_projects(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("create_task", {"name": "Task"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_projects",
    [[], ["abc"], [PROJECT, "1/2"], [123], "not-a-list", [str(i) for i in range(101)]],
)
def test_create_task_rejects_bad_projects(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_projects: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_task", {"name": "Task", "projects": bad_projects}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_task_requires_non_empty_name(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_task", {"name": "   ", "workspace": WORKSPACE}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_task_requires_a_field(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("update_task", {"task_gid": TASK})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_task_rejects_empty_name(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("update_task", {"task_gid": TASK, "name": "  "})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_add_comment_requires_text(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool("add_comment", {"task_gid": TASK, "text": ""})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_limit", [0, -1, True, "5", 1.5])
def test_limit_rejects_invalid_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_limit: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    result = plugin.invoke_tool("list_users", {"workspace": WORKSPACE, "limit": bad_limit})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_offset_rejects_control_chars_and_oversize(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    for bad in ("a\nb", "x" * (example.MAX_OFFSET_CHARS + 1)):
        result = plugin.invoke_tool(
            "list_teams", {"workspace": WORKSPACE, "offset": bad}
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_assignee_rejects_newlines(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope({})))
    result = plugin.invoke_tool(
        "create_task", {"name": "Task", "workspace": WORKSPACE, "assignee": "me\r\nX: y"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Schema boundary validation
# ---------------------------------------------------------------------------


def _schemas(example: Any) -> dict[str, Any]:
    plugin, _, _, _ = _make_plugin(example)
    return {tool.name: tool.input_schema for tool in plugin.list_tools()}


def test_schema_rejects_missing_required_wrong_type_and_extra(example: Any) -> None:
    schemas = _schemas(example)
    validator = Draft202012Validator(schemas["get_task"])
    assert not validator.is_valid({})
    assert not validator.is_valid({"task_gid": 123})
    assert not validator.is_valid({"task_gid": TASK, "extra": True})
    assert not validator.is_valid({"task_gid": "abc"})
    assert validator.is_valid({"task_gid": TASK})


def test_schema_rejects_out_of_range_limit(example: Any) -> None:
    schemas = _schemas(example)
    validator = Draft202012Validator(schemas["list_projects"])
    assert not validator.is_valid({"workspace": WORKSPACE, "limit": 0})
    assert not validator.is_valid({"workspace": WORKSPACE, "limit": 101})
    assert validator.is_valid({"workspace": WORKSPACE, "limit": 100})


def test_schema_rejects_bad_due_date_and_projects(example: Any) -> None:
    schemas = _schemas(example)
    validator = Draft202012Validator(schemas["create_task"])
    assert not validator.is_valid(
        {"name": "Task", "workspace": WORKSPACE, "due_on": "31-12-2026"}
    )
    assert not validator.is_valid({"name": "Task", "projects": []})
    assert not validator.is_valid({"name": "Task", "projects": ["abc"]})
    assert not validator.is_valid({"name": "Task"})
    assert validator.is_valid({"name": "Task", "workspace": WORKSPACE})
    assert validator.is_valid({"name": "Task", "projects": [PROJECT]})


def test_schema_enforces_list_tasks_filter_and_update_fields(example: Any) -> None:
    schemas = _schemas(example)
    tasks_validator = Draft202012Validator(schemas["list_tasks"])
    assert not tasks_validator.is_valid({})
    assert not tasks_validator.is_valid({"workspace": WORKSPACE})
    assert tasks_validator.is_valid({"project": PROJECT})
    assert tasks_validator.is_valid({"workspace": WORKSPACE, "assignee": "me"})
    assert tasks_validator.is_valid({"workspace": WORKSPACE, "section": SECTION})

    update_validator = Draft202012Validator(schemas["update_task"])
    assert not update_validator.is_valid({"task_gid": TASK})
    assert update_validator.is_valid({"task_gid": TASK, "completed": False})


# ---------------------------------------------------------------------------
# Environment, timeout and leakage
# ---------------------------------------------------------------------------


def test_base_url_env_override_is_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    monkeypatch.setenv(BASE_URL_ENV, "https://asana.internal/api/1.0")
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    plugin.invoke_tool("list_workspaces", {})
    assert http.calls[0]["url"] == "https://asana.internal/api/1.0/workspaces"


def test_default_base_url_when_env_absent(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    monkeypatch.delenv(BASE_URL_ENV, raising=False)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    plugin.invoke_tool("list_workspaces", {})
    assert http.calls[0]["url"] == "https://app.asana.com/api/1.0/workspaces"


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _envelope([])))
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("list_workspaces", {})
    plugin.invoke_tool("list_projects", {"workspace": WORKSPACE})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60


def test_no_token_material_in_results_logs_schemas_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, _envelope([{"gid": "1"}])))
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_workspaces", {}),
        plugin.invoke_tool("list_projects", {"workspace": WORKSPACE}),
        plugin.invoke_tool("list_tasks", {"project": PROJECT}),
        plugin.invoke_tool("get_task", {"task_gid": TASK}),
        plugin.invoke_tool("list_stories", {"task_gid": TASK}),
        plugin.invoke_tool("list_users", {"workspace": WORKSPACE}),
        plugin.invoke_tool("list_teams", {"workspace": WORKSPACE}),
        plugin.invoke_tool("list_sections", {"project_gid": PROJECT}),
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
    assert list(storage.list_keys()) == []
    assert list(secrets.list_keys()) == ["core.api_key"]


def test_token_absent_from_tool_descriptions_and_schemas(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    blob = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert TOKEN not in blob


def test_no_account_state_cached_on_instance(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.__dict__.keys() == {"ctx"}
