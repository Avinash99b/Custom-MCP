"""Unit tests for the ``jira`` connector plugin.

The example module is imported directly from ``plugin_examples/jira`` and
driven with an in-memory storage/secret context. Every HTTP call is served by a
monkeypatched ``_request`` helper, so nothing touches the network.
"""

from __future__ import annotations

import base64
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "jira"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

API_BASE = "https://jira.test"
EMAIL = "jira-user@example.com"
TOKEN = "jira_api_token_1234567890abcdef"
KEY = f"{API_BASE}|{EMAIL}|{TOKEN}"
AUTH_HEADER = "Basic " + base64.b64encode(f"{EMAIL}:{TOKEN}".encode()).decode("ascii")
UPSTREAM_EMAIL = "dev@jira.test"

ALL_TOOL_ARGS: dict[str, dict[str, Any]] = {
    "whoami": {},
    "search_issues": {},
    "get_issue": {"issue_key": "PROJ-123"},
    "create_issue": {
        "project_key": "PROJ",
        "issue_type": "Task",
        "summary": "New issue",
    },
    "update_issue": {"issue_key": "PROJ-123", "summary": "Updated"},
    "delete_issue": {"issue_key": "PROJ-123"},
    "add_comment": {"issue_key": "PROJ-123", "body": "Hello"},
    "list_comments": {"issue_key": "PROJ-123"},
    "list_projects": {},
    "get_project": {"project_key": "PROJ"},
    "list_transitions": {"issue_key": "PROJ-123"},
    "transition_issue": {"issue_key": "PROJ-123", "transition_id": "21"},
    "list_boards": {},
    "list_sprints": {"board_id": "7"},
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
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_raises = json_raises
        self.headers = headers or {}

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
    spec = importlib.util.spec_from_file_location("jira_plugin_under_test", PLUGIN_PATH)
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
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected real network call")

    monkeypatch.setattr(requests, "request", _boom)


def _make_plugin(
    module: Any, *, key: str | None = KEY
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if key is not None:
        secrets.set("core.api_key", key)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="jira",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/jira/oauth/callback",
    )
    return module.JiraPlugin(ctx), storage, secrets, logs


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


def _issue_payload(key: str = "PROJ-123") -> dict[str, Any]:
    return {
        "id": "10001",
        "key": key,
        "fields": {
            "summary": "Fix login",
            "description": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"type": "text", "text": "Login is broken"}],
                    }
                ],
            },
            "status": {"name": "In Progress"},
            "priority": {"name": "High"},
            "assignee": {"accountId": "acct-1", "displayName": "Alice"},
            "issuetype": {"name": "Bug"},
            "created": "2026-01-01T00:00:00.000+0000",
            "updated": "2026-01-02T00:00:00.000+0000",
        },
    }


def _comment_payload() -> dict[str, Any]:
    return {
        "id": "c1",
        "author": {"accountId": "acct-1", "displayName": "Alice"},
        "created": "2026-01-01T00:00:00.000+0000",
        "updated": "2026-01-01T00:00:00.000+0000",
        "body": {
            "type": "doc",
            "version": 1,
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "Looks good"}]}
            ],
        },
    }


def _page(values_key: str, values: list[Any], **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "startAt": 0,
        "maxResults": 50,
        "total": len(values),
        values_key: values,
    }
    body.update(extra)
    return body


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "jira"
    assert parsed["display_name"] == "Jira"
    assert parsed["entry"] == "plugin:JiraPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "jira"
    assert manifest.entry_class == "JiraPlugin"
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
    assert set(ALL_TOOL_ARGS) == set(names)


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


def test_delete_issue_is_marked_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" in tools["delete_issue"].description.upper()


def test_side_effect_tools_are_described_as_side_effects(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in ("create_issue", "update_issue", "add_comment", "transition_issue"):
        assert "side effect" in tools[name].description.lower()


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
    assert call["url"] == f"{API_BASE}/rest/api/3/myself"
    assert call["headers"]["Authorization"] == AUTH_HEADER
    assert call["headers"]["Accept"] == "application/json"
    assert call["timeout"] == example.PROBE_TIMEOUT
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


# ---------------------------------------------------------------------------
# Credential parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_key",
    [
        "https://jira.test",
        "https://jira.test|user@example.com",
        "https://jira.test|user@example.com|token|extra",
        "https://jira.test||token",
        "https://jira.test|user@example.com|",
        "ftp://jira.test|user@example.com|token",
        "jira.test|user@example.com|token",
        "https:///path|user@example.com|token",
        "https://jira.test/path?x=1|user@example.com|token",
        "https://jira.test#frag|user@example.com|token",
        "https://user:pass@jira.test|user@example.com|token",
        "https://jira.test|not-an-email|token",
        "https://jira.test|user@example.com|tok\nen",
        "https://jira.test\n|user@example.com|token",
        " https://jira.test | user@example.com | bad\r\ntoken ",
    ],
)
def test_invalid_credential_is_auth_expired_and_makes_no_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_key: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=bad_key)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert bad_key not in result.error.message
    assert plugin.connect().status is Status.AUTH_EXPIRED
    assert plugin.ping() is Status.AUTH_EXPIRED
    assert http.calls == []


def test_credential_parts_are_trimmed_and_trailing_slash_removed(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = f"  {API_BASE}/  |  {EMAIL}  |  {TOKEN}  "
    plugin, _, _, _ = _make_plugin(example, key=key)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/rest/api/3/myself"
    assert call["headers"]["Authorization"] == AUTH_HEADER


# ---------------------------------------------------------------------------
# ADF conversion
# ---------------------------------------------------------------------------


def test_text_to_adf_builds_minimal_document(example: Any) -> None:
    assert example._text_to_adf("Hello Jira") == {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": "Hello Jira"}],
            }
        ],
    }


def test_adf_to_text_flattens_text_and_handles_plain_strings(example: Any) -> None:
    doc = {
        "type": "doc",
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "First "},
                    {"type": "text", "text": "line"},
                    {"type": "hardBreak"},
                    {"type": "text", "text": "Second"},
                ],
            }
        ],
    }
    text = example._adf_to_text(doc)
    assert "First line" in text
    assert "Second" in text
    assert example._adf_to_text("plain") == "plain"
    assert example._adf_to_text(None) == ""
    assert example._adf_to_text({"weird": object()}) == ""


# ---------------------------------------------------------------------------
# Tool success cases
# ---------------------------------------------------------------------------


def test_whoami_returns_safe_user_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "accountId": "acct-1",
        "displayName": "Jira Dev",
        "emailAddress": UPSTREAM_EMAIL,
        "active": True,
        "timeZone": "UTC",
        "avatarUrls": {"48x48": "https://example.invalid/a.png"},
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result == {
        "accountId": "acct-1",
        "displayName": "Jira Dev",
        "emailAddress": UPSTREAM_EMAIL,
        "active": True,
        "timeZone": "UTC",
    }
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/rest/api/3/myself"
    assert call["headers"]["Authorization"] == AUTH_HEADER
    assert call["timeout"] == example.HTTP_TIMEOUT


def test_search_issues_curates_and_forwards_params(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "startAt": 5,
        "maxResults": 25,
        "total": 100,
        "issues": [_issue_payload()],
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "search_issues",
        {
            "jql": "project = PROJ ORDER BY updated DESC",
            "startAt": 5,
            "maxResults": 25,
            "fields": "summary,status,assignee",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["startAt"] == 5
    assert result.result["maxResults"] == 25
    assert result.result["total"] == 100
    issue = result.result["issues"][0]
    assert issue == {
        "key": "PROJ-123",
        "id": "10001",
        "summary": "Fix login",
        "status": "In Progress",
        "priority": "High",
        "assignee": {"accountId": "acct-1", "displayName": "Alice"},
        "issueType": "Bug",
        "created": "2026-01-01T00:00:00.000+0000",
        "updated": "2026-01-02T00:00:00.000+0000",
    }
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/rest/api/3/search"
    assert call["params"] == {
        "startAt": 5,
        "maxResults": 25,
        "jql": "project = PROJ ORDER BY updated DESC",
        "fields": "summary,status,assignee",
    }


def test_search_issues_defaults_and_clamps_max_results(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, {"startAt": 0, "maxResults": 100, "total": 0, "issues": []}
        ),
    )
    result = plugin.invoke_tool("search_issues", {"maxResults": 1000})
    assert result.ok is True
    call = http.calls[0]
    assert call["params"] == {"startAt": 0, "maxResults": example.MAX_LIMIT}
    assert result.result is not None
    assert result.result["maxResults"] == 100


def test_get_issue_returns_curated_detail_with_description(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _issue_payload()))
    result = plugin.invoke_tool(
        "get_issue", {"issue_key": "PROJ-123", "fields": "summary,description"}
    )
    assert result.ok is True
    assert result.result is not None
    issue = result.result["issue"]
    assert issue["key"] == "PROJ-123"
    assert issue["summary"] == "Fix login"
    assert issue["description"] == "Login is broken"
    assert http.calls[0]["url"] == f"{API_BASE}/rest/api/3/issue/PROJ-123"
    assert http.calls[0]["params"] == {"fields": "summary,description"}


def test_get_issue_accepts_numeric_id(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, _issue_payload()))
    result = plugin.invoke_tool("get_issue", {"issueKeyOrId": "10001"})
    assert result.ok is True
    assert http.calls[0]["url"] == f"{API_BASE}/rest/api/3/issue/10001"


def test_create_issue_builds_adf_and_returns_ids(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            201,
            {
                "id": "10002",
                "key": "PROJ-124",
                "self": f"{API_BASE}/rest/api/3/issue/10002",
            },
        ),
    )
    result = plugin.invoke_tool(
        "create_issue",
        {
            "project_key": "PROJ",
            "issue_type": "Task",
            "summary": "New issue",
            "description": "Some details",
            "priority": "High",
            "labels": ["bug", "backend"],
            "assignee_account_id": "acct-1",
        },
    )
    assert result.ok is True
    assert result.result == {
        "id": "10002",
        "key": "PROJ-124",
        "self": f"{API_BASE}/rest/api/3/issue/10002",
    }
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/rest/api/3/issue"
    assert call["json"] == {
        "fields": {
            "project": {"key": "PROJ"},
            "issuetype": {"name": "Task"},
            "summary": "New issue",
            "description": example._text_to_adf("Some details"),
            "priority": {"name": "High"},
            "labels": ["bug", "backend"],
            "assignee": {"accountId": "acct-1"},
        }
    }


def test_update_issue_handles_204_and_builds_fields(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    result = plugin.invoke_tool(
        "update_issue",
        {
            "issue_key": "PROJ-123",
            "summary": "Updated",
            "description": "New details",
            "priority": "Low",
            "labels": [],
            "assignee_account_id": "acct-2",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["updated"] is True
    assert result.result["key"] == "PROJ-123"
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_BASE}/rest/api/3/issue/PROJ-123"
    assert call["json"] == {
        "fields": {
            "summary": "Updated",
            "description": example._text_to_adf("New details"),
            "priority": {"name": "Low"},
            "labels": [],
            "assignee": {"accountId": "acct-2"},
        }
    }


def test_delete_issue_handles_204_and_subtasks_flag(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    result = plugin.invoke_tool(
        "delete_issue", {"issue_key": "PROJ-123", "deleteSubtasks": True}
    )
    assert result.ok is True
    assert result.result == {
        "deleted": True,
        "key": "PROJ-123",
        "deleteSubtasks": True,
    }
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/rest/api/3/issue/PROJ-123"
    assert call["params"] == {"deleteSubtasks": "true"}


def test_delete_issue_omits_flag_when_absent(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    result = plugin.invoke_tool("delete_issue", {"issue_key": "PROJ-123"})
    assert result.ok is True
    assert http.calls[0]["params"] is None


def test_add_comment_converts_body_to_adf(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    response = {
        "id": "c1",
        "created": "2026-01-01T00:00:00.000+0000",
        "author": {"accountId": "acct-1", "displayName": "Alice"},
    }
    http = _install(monkeypatch, example, response=FakeResponse(201, response))
    result = plugin.invoke_tool(
        "add_comment", {"issue_key": "PROJ-123", "body": "Hello Jira"}
    )
    assert result.ok is True
    assert result.result == {
        "id": "c1",
        "created": "2026-01-01T00:00:00.000+0000",
        "author": {"accountId": "acct-1", "displayName": "Alice"},
    }
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/rest/api/3/issue/PROJ-123/comment"
    assert call["json"] == {"body": example._text_to_adf("Hello Jira")}


def test_list_comments_curates_and_paginates(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "startAt": 0,
        "maxResults": 50,
        "total": 1,
        "comments": [_comment_payload()],
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_comments", {"issue_key": "PROJ-123"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["total"] == 1
    comment = result.result["comments"][0]
    assert comment["id"] == "c1"
    assert comment["body"] == "Looks good"
    assert comment["author"] == {"accountId": "acct-1", "displayName": "Alice"}
    assert http.calls[0]["url"] == f"{API_BASE}/rest/api/3/issue/PROJ-123/comment"
    assert http.calls[0]["params"] == {"startAt": 0, "maxResults": 50}


def test_list_projects_filters_and_paginates(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = _page(
        "values",
        [
            {
                "id": "10000",
                "key": "PROJ",
                "name": "Project",
                "projectTypeKey": "software",
                "simplified": True,
                "archived": False,
            }
        ],
        isLast=True,
    )
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_projects", {"query": "proj", "startAt": 0})
    assert result.ok is True
    assert result.result is not None
    assert result.result["projects"][0]["key"] == "PROJ"
    assert result.result["isLast"] is True
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/rest/api/3/project/search"
    assert call["params"] == {"startAt": 0, "maxResults": 50, "query": "proj"}


def test_get_project_returns_curated_project(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "id": "10000",
        "key": "PROJ",
        "name": "Project",
        "description": "A project",
        "projectTypeKey": "software",
        "simplified": False,
        "archived": False,
        "lead": {"accountId": "acct-1", "displayName": "Alice"},
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("get_project", {"project_key": "PROJ"})
    assert result.ok is True
    assert result.result is not None
    project = result.result["project"]
    assert project["key"] == "PROJ"
    assert project["description"] == "A project"
    assert project["lead"] == {"accountId": "acct-1", "displayName": "Alice"}
    assert http.calls[0]["url"] == f"{API_BASE}/rest/api/3/project/PROJ"


def test_get_project_accepts_numeric_id(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": "10000"}))
    result = plugin.invoke_tool("get_project", {"project_key": "10000"})
    assert result.ok is True
    assert http.calls[0]["url"] == f"{API_BASE}/rest/api/3/project/10000"


def test_list_transitions_curates(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = {
        "transitions": [
            {
                "id": "21",
                "name": "Done",
                "to": {"name": "Done"},
                "hasScreen": False,
            }
        ]
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool("list_transitions", {"issue_key": "PROJ-123"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 1
    assert result.result["transitions"][0] == {
        "id": "21",
        "name": "Done",
        "to": "Done",
        "hasScreen": False,
    }
    assert (
        http.calls[0]["url"]
        == f"{API_BASE}/rest/api/3/issue/PROJ-123/transitions"
    )


def test_transition_issue_handles_204_with_comment(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    result = plugin.invoke_tool(
        "transition_issue",
        {
            "issue_key": "PROJ-123",
            "transition_id": "21",
            "comment": "Moving to done",
        },
    )
    assert result.ok is True
    assert result.result == {
        "transitioned": True,
        "issue_key": "PROJ-123",
        "transition_id": "21",
    }
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/rest/api/3/issue/PROJ-123/transitions"
    assert call["json"] == {
        "transition": {"id": "21"},
        "update": {
            "comment": [{"add": {"body": example._text_to_adf("Moving to done")}}]
        },
    }


def test_transition_issue_without_comment(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    result = plugin.invoke_tool(
        "transition_issue", {"issue_key": "PROJ-123", "transition_id": "21"}
    )
    assert result.ok is True
    assert http.calls[0]["json"] == {"transition": {"id": "21"}}


def test_list_boards_filters_and_paginates(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = _page(
        "values",
        [{"id": 7, "name": "Team board", "type": "scrum"}],
        isLast=True,
    )
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "list_boards", {"project_key": "PROJ", "name": "Team", "maxResults": 10}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["boards"] == [
        {"id": 7, "name": "Team board", "type": "scrum"}
    ]
    assert result.result["isLast"] is True
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/rest/agile/1.0/board"
    assert call["params"] == {
        "startAt": 0,
        "maxResults": 10,
        "projectKeyOrId": "PROJ",
        "name": "Team",
    }


def test_list_sprints_filters_by_state(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = _page(
        "values",
        [
            {
                "id": 11,
                "name": "Sprint 1",
                "state": "active",
                "startDate": "2026-01-01T00:00:00.000Z",
                "endDate": "2026-01-14T00:00:00.000Z",
                "completeDate": None,
            }
        ],
    )
    http = _install(monkeypatch, example, response=FakeResponse(200, payload))
    result = plugin.invoke_tool(
        "list_sprints", {"board_id": 7, "state": "active", "startAt": 0}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["sprints"][0]["id"] == 11
    assert result.result["sprints"][0]["state"] == "active"
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/rest/agile/1.0/board/7/sprint"
    assert call["params"] == {"startAt": 0, "maxResults": 50, "state": "active"}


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
            status_code, {"errorMessages": ["sensitive upstream detail"]}
        ),
    )
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    assert "sensitive upstream detail" not in result.error.message


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_connection_error_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.ConnectionError("down"))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_malformed_payload_shape_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(200, {"values": "nope"}))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_write_json_malformed_response_is_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(201, json_raises=True))
    result = plugin.invoke_tool(
        "create_issue",
        {"project_key": "PROJ", "issue_type": "Task", "summary": "New"},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


def test_non_dict_args_returns_invalid_arguments(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("whoami", [])
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"


@pytest.mark.parametrize("tool_name", sorted(ALL_TOOL_ARGS))
def test_tool_without_key_is_auth_expired_and_makes_no_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key=None)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(tool_name, ALL_TOOL_ARGS[tool_name])
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Argument validation and schema boundaries
# ---------------------------------------------------------------------------


def test_missing_required_argument_is_invalid_and_makes_no_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_issue", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_key",
    ["proj-123", "PROJ-", "PROJ-1234567890123", "../etc", "PROJ/1", "123 abc", ""],
)
def test_issue_key_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_key: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_issue", {"issue_key": bad_key})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize("bad_project", ["proj", "1PROJ", "PROJ-1", "PROJ/1", "", "   "])
def test_project_key_rejects_unsafe_values(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_project: str
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "create_issue",
        {"project_key": bad_project, "issue_type": "Task", "summary": "New"},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_issue_requires_a_field(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    result = plugin.invoke_tool("update_issue", {"issue_key": "PROJ-123"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_issue_rejects_too_many_labels(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(201, {}))
    result = plugin.invoke_tool(
        "create_issue",
        {
            "project_key": "PROJ",
            "issue_type": "Task",
            "summary": "New",
            "labels": [f"l{i}" for i in range(51)],
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_issue_rejects_long_summary_and_description(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(201, {}))
    summary_result = plugin.invoke_tool(
        "create_issue",
        {"project_key": "PROJ", "issue_type": "Task", "summary": "x" * 256},
    )
    assert summary_result.error is not None
    assert summary_result.error.code == "invalid_arguments"
    description_result = plugin.invoke_tool(
        "create_issue",
        {
            "project_key": "PROJ",
            "issue_type": "Task",
            "summary": "ok",
            "description": "x" * 32768,
        },
    )
    assert description_result.error is not None
    assert description_result.error.code == "invalid_arguments"
    assert http.calls == []


def test_add_comment_rejects_too_long_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(201, {}))
    result = plugin.invoke_tool(
        "add_comment", {"issue_key": "PROJ-123", "body": "x" * 10001}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_search_rejects_bad_fields_and_negative_start(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    bad_fields = plugin.invoke_tool("search_issues", {"fields": "summary,,status"})
    assert bad_fields.error is not None
    assert bad_fields.error.code == "invalid_arguments"
    bad_start = plugin.invoke_tool("search_issues", {"startAt": -1})
    assert bad_start.error is not None
    assert bad_start.error.code == "invalid_arguments"
    bad_max = plugin.invoke_tool("search_issues", {"maxResults": 0})
    assert bad_max.error is not None
    assert bad_max.error.code == "invalid_arguments"
    assert http.calls == []


def test_list_projects_rejects_long_query(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("list_projects", {"query": "x" * 201})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_list_sprints_rejects_bad_board_id_and_state(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    bad_id = plugin.invoke_tool("list_sprints", {"board_id": "abc"})
    assert bad_id.error is not None
    assert bad_id.error.code == "invalid_arguments"
    zero_id = plugin.invoke_tool("list_sprints", {"board_id": "0"})
    assert zero_id.error is not None
    assert zero_id.error.code == "invalid_arguments"
    bad_state = plugin.invoke_tool(
        "list_sprints", {"board_id": "7", "state": "paused"}
    )
    assert bad_state.error is not None
    assert bad_state.error.code == "invalid_arguments"
    assert http.calls == []


def test_transition_issue_rejects_bad_transition_id(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    result = plugin.invoke_tool(
        "transition_issue", {"issue_key": "PROJ-123", "transition_id": "done"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_schema_boundaries_reject_bad_arguments(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    schemas = {tool.name: tool.input_schema for tool in plugin.list_tools()}

    def valid(tool_name: str, payload: dict[str, Any]) -> bool:
        validator = Draft202012Validator(schemas[tool_name])
        return bool(validator.is_valid(payload))

    assert not valid("get_issue", {})
    assert not valid("get_issue", {"issue_key": "proj-1"})
    assert not valid("get_issue", {"issue_key": "PROJ-1", "extra": True})
    assert not valid("search_issues", {"maxResults": 0})
    assert not valid("search_issues", {"maxResults": 101})
    assert not valid("search_issues", {"maxResults": "10"})
    assert not valid("search_issues", {"startAt": -1})
    assert not valid("create_issue", {"project_key": "PROJ", "issue_type": "Task"})
    assert not valid(
        "create_issue",
        {
            "project_key": "PROJ",
            "issue_type": "Task",
            "summary": "New",
            "labels": [f"l{i}" for i in range(51)],
        },
    )
    assert not valid("list_sprints", {"board_id": "7", "state": "paused"})
    assert valid("search_issues", {"maxResults": 100})
    assert valid("list_sprints", {"board_id": 7, "state": "active"})


def test_defensive_max_results_clamps_even_when_schema_bypassed(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, {"startAt": 0, "maxResults": 100, "total": 0, "issues": []}
        ),
    )
    result = plugin.invoke_tool("search_issues", {"maxResults": 10_000})
    assert result.ok is True
    assert http.calls[0]["params"]["maxResults"] == example.MAX_LIMIT


# ---------------------------------------------------------------------------
# Timeouts, bounded output and leakage
# ---------------------------------------------------------------------------


def test_all_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, {"startAt": 0, "maxResults": 50, "total": 0, "issues": []}
        ),
    )
    plugin.connect()
    plugin.ping()
    plugin.invoke_tool("search_issues", {})
    assert http.calls
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert 0 < call["timeout"] < 60
    assert http.calls[0]["timeout"] == example.PROBE_TIMEOUT
    assert http.calls[2]["timeout"] == example.HTTP_TIMEOUT


def test_output_is_bounded(example: Any) -> None:
    payload = {"issues": [{"summary": "x" * 1000} for _ in range(500)]}
    bounded = example._bounded_output(payload)
    assert bounded["truncated"] is True
    assert len(json.dumps(bounded, ensure_ascii=False)) <= example.MAX_OUTPUT_CHARS + 1000
    assert "issues" not in bounded


def test_no_credential_material_in_results_logs_or_data(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    whoami_payload = {
        "accountId": "acct-1",
        "displayName": "Jira Dev",
        "emailAddress": UPSTREAM_EMAIL,
        "active": True,
        "timeZone": "UTC",
    }
    http = _install(monkeypatch, example, response=FakeResponse(200, whoami_payload))
    results = [plugin.invoke_tool("whoami", {})]

    http.response = FakeResponse(
        200, {"startAt": 0, "maxResults": 50, "total": 1, "issues": [_issue_payload()]}
    )
    results.append(plugin.invoke_tool("search_issues", {}))
    http.response = FakeResponse(
        200, {"startAt": 0, "maxResults": 50, "total": 1, "issues": [_issue_payload()]}
    )
    results.append(plugin.invoke_tool("get_issue", {"issue_key": "PROJ-123"}))
    http.response = FakeResponse(200, _page("values", []))
    results.append(plugin.invoke_tool("list_projects", {}))
    http.response = FakeResponse(204, None)
    results.append(plugin.invoke_tool("delete_issue", {"issue_key": "PROJ-123"}))

    serialized = json.dumps(
        [
            {"result": item.result, "error": item.error.message if item.error else None}
            for item in results
        ]
    )
    assert EMAIL not in serialized
    assert TOKEN not in serialized
    assert KEY not in serialized
    assert AUTH_HEADER not in serialized
    assert UPSTREAM_EMAIL in serialized
    log_text = " ".join(message for _, message in logs)
    assert EMAIL not in log_text
    assert TOKEN not in log_text
    assert KEY not in log_text
    assert AUTH_HEADER not in log_text
    assert str(storage.values).count(TOKEN) == 0
    assert str(storage.values).count(EMAIL) == 0
    assert str(secrets.values).count(KEY) == 1
    assert storage.values == {}


def test_credential_absent_from_descriptions_and_schemas(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    blob = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert TOKEN not in blob
    assert EMAIL not in blob
    assert KEY not in blob
    assert AUTH_HEADER not in blob
    assert "Basic " not in blob
