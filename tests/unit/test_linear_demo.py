"""Unit tests for the ``linear`` connector plugin.

The example module is imported directly from ``plugin_examples/linear`` and
driven with an in-memory storage/secret context. Every GraphQL call is served by
a monkeypatched ``_graphql`` helper, so nothing touches the network.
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "linear"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

GRAPHQL_URL_ENV = "CUSTOM_MCP_LINEAR_GRAPHQL_URL"
API_URL = "https://linear.test/graphql"
TOKEN = "lin_api_test_1234567890abcdef"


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
    """A stand-in for ``requests.Response`` used by the GraphQL helper."""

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
    """A monkeypatched ``_graphql`` that records every call."""

    def __init__(
        self, response: FakeResponse | None = None, exc: BaseException | None = None
    ) -> None:
        self.response = response
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        api_key: str,
        url: str | None = None,
        timeout: float = 20.0,
    ) -> FakeResponse:
        self.calls.append(
            {
                "query": query,
                "variables": variables,
                "api_key": api_key,
                "url": url,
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
    spec = importlib.util.spec_from_file_location("linear_plugin_under_test", PLUGIN_PATH)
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
    monkeypatch.setenv(GRAPHQL_URL_ENV, API_URL)


def _make_plugin(
    module: Any, *, key: str | None = TOKEN
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if key is not None:
        secrets.set("core.api_key", key)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="linear",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/linear/oauth/callback",
    )
    return module.LinearPlugin(ctx), storage, secrets, logs


def _install(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    *,
    response: FakeResponse | None = None,
    exc: BaseException | None = None,
) -> RecordingHttp:
    http = RecordingHttp(response, exc)
    monkeypatch.setattr(module, "_graphql", http)
    return http


def _connection(
    nodes: list[Any], *, has_next: bool = False, cursor: str | None = None
) -> dict[str, Any]:
    return {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "linear"
    assert parsed["display_name"] == "Linear"
    assert parsed["entry"] == "plugin:LinearPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "linear"
    assert manifest.entry_class == "LinearPlugin"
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
        "list_teams",
        "get_team",
        "list_users",
        "get_user",
        "list_issues",
        "get_issue",
        "create_issue",
        "update_issue",
        "archive_issue",
        "create_comment",
        "list_comments",
        "list_projects",
        "get_project",
        "create_project",
        "list_cycles",
        "list_workflow_states",
        "list_labels",
        "create_label",
        "add_issue_label",
        "list_issue_relations",
        "search_issues",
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


def test_archive_issue_is_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" in tools["archive_issue"].description.upper()


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_does_not_call_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"data": {}}))
    result = plugin.connect()
    assert result.status is Status.NOT_CONNECTED
    assert http.calls == []


@pytest.mark.parametrize(
    ("status_code", "payload", "expected"),
    [
        (200, {"data": {"viewer": {"id": "u1"}}}, Status.CONNECTED),
        (401, {}, Status.AUTH_EXPIRED),
        (403, {}, Status.AUTH_EXPIRED),
        (500, {}, Status.ERROR),
        (503, {}, Status.ERROR),
    ],
)
def test_connect_status_matrix(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    payload: dict[str, Any],
    expected: Status,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(status_code, payload))
    assert plugin.connect().status is expected
    call = http.calls[0]
    assert "viewer" in call["query"]
    assert call["api_key"] == TOKEN
    assert 0 < call["timeout"] < 60


def test_connect_graphql_errors_is_error(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"errors": [{"message": "bad"}]}))
    assert plugin.connect().status is Status.ERROR


@pytest.mark.parametrize(
    ("status_code", "payload", "expected"),
    [
        (200, {"data": {"viewer": {"id": "u1"}}}, Status.CONNECTED),
        (401, {}, Status.AUTH_EXPIRED),
        (503, {}, Status.ERROR),
    ],
)
def test_ping_status_matrix(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    payload: dict[str, Any],
    expected: Status,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(status_code, payload))
    assert plugin.ping() is expected


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"data": {}}))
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
# Auth header
# ---------------------------------------------------------------------------


def test_authorization_header_has_no_bearer_prefix(example: Any) -> None:
    headers = example._auth_headers(TOKEN)
    assert headers["Authorization"] == TOKEN
    assert "Bearer" not in headers["Authorization"]
    assert headers["Content-Type"] == "application/json"


def test_auth_header_rejects_line_breaks(example: Any) -> None:
    with pytest.raises(example._Fail):
        example._auth_headers("bad\r\nkey")


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_whoami_returns_viewer_without_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "data": {
            "viewer": {
                "id": "u1",
                "name": "Alice",
                "email": "alice@example.com",
                "displayName": "Alice",
                "active": True,
                "admin": False,
            }
        }
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["user"]["email"] == "alice@example.com"
    assert TOKEN not in json.dumps(result.result)
    assert "viewer" in http.calls[0]["query"]
    assert http.calls[0]["api_key"] == TOKEN
    assert http.calls[0]["url"] == API_URL


def test_list_teams_shapes_connection(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "data": {"teams": _connection([{"id": "t1", "key": "ENG"}], has_next=True, cursor="c1")}
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_teams", {"first": 10, "after": "prev"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"] == [{"id": "t1", "key": "ENG"}]
    assert result.result["page_info"] == {"has_next_page": True, "end_cursor": "c1"}
    assert http.calls[0]["variables"] == {"first": 10, "after": "prev"}


def test_list_issues_passes_filter(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {"issues": _connection([])}}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "list_issues", {"first": 10, "filter": {"team": {"id": {"eq": "t1"}}}}
    )
    assert result.ok is True
    variables = http.calls[0]["variables"]
    assert variables["first"] == 10
    assert variables["filter"] == {"team": {"id": {"eq": "t1"}}}
    assert variables["includeArchived"] is False


def test_list_issues_rejects_out_of_range_first(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"data": {}}))
    result = plugin.invoke_tool("list_issues", {"first": 10_000})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_get_issue_variable_passthrough(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {"issue": {"id": "i1", "identifier": "ENG-1"}}}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("get_issue", {"issue_id": "i1"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["issue"]["identifier"] == "ENG-1"
    assert http.calls[0]["variables"] == {"id": "i1"}


def test_get_issue_null_is_not_found(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"data": {"issue": None}}))
    result = plugin.invoke_tool("get_issue", {"issue_id": "i1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


def test_create_issue_builds_input(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "data": {"issueCreate": {"success": True, "issue": {"id": "i1", "identifier": "ENG-1"}}}
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "create_issue",
        {
            "title": "Bug",
            "team_id": "t1",
            "priority": 1,
            "label_ids": ["l1"],
            "due_date": "2026-12-31",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["issue"]["id"] == "i1"
    issue_input = http.calls[0]["variables"]["input"]
    assert issue_input["title"] == "Bug"
    assert issue_input["teamId"] == "t1"
    assert issue_input["priority"] == 1
    assert issue_input["labelIds"] == ["l1"]
    assert issue_input["dueDate"] == "2026-12-31"


def test_update_issue_requires_a_field(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"data": {}}))
    result = plugin.invoke_tool("update_issue", {"issue_id": "i1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_archive_issue_calls_archive(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "data": {"issueArchive": {"success": True, "entity": {"id": "i1", "identifier": "ENG-1"}}}
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("archive_issue", {"issue_id": "i1"})
    assert result.ok is True
    assert result.result == {"archived": True, "issue": {"id": "i1", "identifier": "ENG-1"}}
    assert "issueArchive" in http.calls[0]["query"]
    assert http.calls[0]["variables"] == {"id": "i1"}


def test_create_comment_builds_input(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {"commentCreate": {"success": True, "comment": {"id": "c1", "body": "hi"}}}}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("create_comment", {"issue_id": "i1", "body": "hi"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["comment"]["id"] == "c1"
    assert http.calls[0]["variables"]["input"] == {"issueId": "i1", "body": "hi"}


def test_add_issue_label_uses_added_label_ids(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {"issueUpdate": {"success": True, "issue": {"id": "i1"}}}}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("add_issue_label", {"issue_id": "i1", "label_id": "l1"})
    assert result.ok is True
    assert "addedLabelIds" in http.calls[0]["query"]
    assert http.calls[0]["variables"] == {"id": "i1", "labelId": "l1"}


def test_search_issues_passes_term(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {"issues": _connection([{"id": "i1"}])}}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("search_issues", {"term": "login bug"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"] == [{"id": "i1"}]
    assert http.calls[0]["variables"]["term"] == "login bug"
    assert "containsIgnoreCase" in http.calls[0]["query"]


def test_create_project_builds_input(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "data": {"projectCreate": {"success": True, "project": {"id": "p1", "name": "Roadmap"}}}
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "create_project",
        {"name": "Roadmap", "team_ids": ["t1"], "target_date": "2026-12-31"},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["project"]["id"] == "p1"
    project_input = http.calls[0]["variables"]["input"]
    assert project_input["name"] == "Roadmap"
    assert project_input["teamIds"] == ["t1"]
    assert project_input["targetDate"] == "2026-12-31"


def test_create_label_builds_input(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {"issueLabelCreate": {"success": True, "issueLabel": {"id": "l1"}}}}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("create_label", {"name": "bug", "color": "#ff0000"})
    assert result.ok is True
    assert http.calls[0]["variables"]["input"] == {"name": "bug", "color": "#ff0000"}


@pytest.mark.parametrize(
    ("tool_name", "data_key"),
    [
        ("list_users", "users"),
        ("list_projects", "projects"),
        ("list_cycles", "cycles"),
        ("list_workflow_states", "workflowStates"),
        ("list_labels", "issueLabels"),
    ],
)
def test_list_tools_shape_connections(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool_name: str, data_key: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {data_key: _connection([{"id": "x1"}], has_next=True, cursor="c")}}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(tool_name, {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"] == [{"id": "x1"}]
    assert result.result["page_info"]["end_cursor"] == "c"
    assert http.calls[0]["variables"]["first"] == example.DEFAULT_PAGE_SIZE


@pytest.mark.parametrize(
    ("tool_name", "arg", "data_key"),
    [
        ("get_team", "team_id", "team"),
        ("get_user", "user_id", "user"),
        ("get_project", "project_id", "project"),
    ],
)
def test_get_tools_return_entity(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool_name: str, arg: str, data_key: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {data_key: {"id": "x1", "name": "N"}}}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(tool_name, {arg: "x1"})
    assert result.ok is True
    assert result.result is not None
    assert result.result[data_key]["id"] == "x1"
    assert http.calls[0]["variables"] == {"id": "x1"}


@pytest.mark.parametrize(
    ("tool_name", "field"),
    [("list_comments", "comments"), ("list_issue_relations", "relations")],
)
def test_issue_nested_connections(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool_name: str, field: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {"issue": {"id": "i1", field: _connection([{"id": "c1"}])}}}
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(tool_name, {"issue_id": "i1"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"] == [{"id": "c1"}]
    assert http.calls[0]["variables"]["id"] == "i1"


def test_failed_mutation_is_upstream_error(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"data": {"issueCreate": {"success": False, "issue": None}}}
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("create_issue", {"title": "x", "team_id": "t1"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"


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
        response=FakeResponse(status_code, {"errors": [{"message": "upstream detail"}]}),
    )
    result = plugin.invoke_tool("list_teams", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


def test_graphql_errors_map_to_upstream_error(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "errors": [
            {
                "message": "Something exploded",
                "extensions": {"code": "INTERNAL_SERVER_ERROR"},
            }
        ]
    }
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_teams", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_error"
    assert result.error.retryable is False
    assert result.error.message == "Something exploded"


def test_graphql_not_found_pattern_maps_to_not_found(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"errors": [{"message": "Could not find Issue with id abc"}]}
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("get_issue", {"issue_id": "abc"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


def test_graphql_rate_limit_maps_to_retryable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {"errors": [{"message": "Too many requests", "extensions": {"code": "RATELIMITED"}}]}
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_teams", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "rate_limited"
    assert result.error.retryable is True


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("list_teams", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_teams", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_tool_without_key_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"data": {}}))
    result = plugin.invoke_tool("list_teams", {})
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
    http = _install(monkeypatch, example, response=FakeResponse(200, {"data": {}}))
    result = plugin.invoke_tool("get_issue", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_issue_requires_team_id(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"data": {}}))
    result = plugin.invoke_tool("create_issue", {"title": "just a title"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_id", ["../x", "a/b", "a b", "a#b", "a" * 65, "", "   "])
def test_get_issue_rejects_invalid_ids(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"data": {}}))
    result = plugin.invoke_tool("get_issue", {"issue_id": bad_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Environment, timeout and leakage
# ---------------------------------------------------------------------------


def test_graphql_url_env_override_is_read_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    monkeypatch.setenv(GRAPHQL_URL_ENV, "https://proxy.test/graphql")
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"data": {"teams": _connection([])}})
    )
    plugin.invoke_tool("list_teams", {})
    assert http.calls[0]["url"] == "https://proxy.test/graphql"


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "data": {
            "viewer": {"id": "u1"},
            "teams": _connection([]),
        }
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("list_teams", {})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60


def test_no_token_material_in_results_logs_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    payload = {
        "data": {
            "viewer": {"id": "u1", "email": "a@example.com"},
            "teams": _connection([]),
            "issues": _connection([]),
        }
    }
    _install(monkeypatch, example, response=FakeResponse(200, payload))
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_teams", {}),
        plugin.invoke_tool("list_issues", {}),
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


def test_issue_documents_use_archived_at(example: Any) -> None:
    assert "archivedAt" in example._ISSUE_FIELDS
    assert " archived " not in example._ISSUE_FIELDS
    assert "archivedAt" in example._M_ISSUE_UPDATE


def test_update_issue_does_not_advertise_archived(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tool = next(tool for tool in plugin.list_tools() if tool.name == "update_issue")
    assert "archived" not in tool.input_schema["properties"]


def test_create_project_requires_team_ids(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"data": {}}))
    result = plugin.invoke_tool("create_project", {"name": "Roadmap"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_project_sends_team_ids(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "data": {
            "projectCreate": {
                "success": True,
                "project": {"id": "p1", "name": "Roadmap"},
            }
        }
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "create_project", {"name": "Roadmap", "team_ids": ["team-1"]}
    )
    assert result.ok is True
    assert http.calls[0]["variables"]["input"]["teamIds"] == ["team-1"]
