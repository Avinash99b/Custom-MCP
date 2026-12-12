"""Unit tests for the ``gitlab`` connector plugin.

The example module is imported directly from ``plugin_examples/gitlab`` and
driven with an in-memory storage/secret context. Every HTTP call is served by a
monkeypatched ``_request`` so nothing touches the network.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import requests
from jsonschema import Draft202012Validator

from mcp_plugin_sdk import AuthMode, PluginContext, Status

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "gitlab"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_GITLAB_BASE_URL"
TOKEN = "glpat_test_secret_token_123456"
API_ROOT = "https://gitlab.com/api/v4"

EXPECTED_TOOLS = {
    "whoami",
    "list_projects",
    "get_project",
    "list_project_members",
    "list_issues",
    "get_issue",
    "create_issue",
    "update_issue",
    "close_issue",
    "list_merge_requests",
    "get_merge_request",
    "create_merge_request",
    "update_merge_request",
    "merge_merge_request",
    "list_branches",
    "create_branch",
    "list_pipelines",
    "get_pipeline",
    "list_pipeline_jobs",
    "retry_pipeline_job",
    "get_file",
    "create_or_update_file",
    "delete_file",
    "search",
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
        timeout: float = 5.0,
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
    spec = importlib.util.spec_from_file_location("gitlab_plugin_under_test", PLUGIN_PATH)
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
def _clear_base_url_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(BASE_URL_ENV, raising=False)


def _make_plugin(
    module: Any, *, token: str | None = None
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if token is not None:
        secrets.set("core.api_key", token)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="gitlab",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/gitlab/oauth/callback",
    )
    return module.GitLabPlugin(ctx), storage, secrets, logs


def _install(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    *,
    response: FakeResponse | None = None,
    exc: BaseException | None = None,
) -> RecordingHttp:
    http = RecordingHttp(response=response, exc=exc)
    monkeypatch.setattr(module, "_request", http)
    return http


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "gitlab"
    assert parsed["display_name"] == "GitLab"
    assert parsed["entry"] == "plugin:GitLabPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["version"] == "1.0.0"
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "gitlab"
    assert manifest.display_name == "GitLab"
    assert manifest.entry_class == "GitLabPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


# ---------------------------------------------------------------------------
# Auth and tool surface
# ---------------------------------------------------------------------------


def test_auth_methods_is_api_key_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.API_KEY]


def test_tool_names_are_unique_valid_and_complete(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = plugin.list_tools()
    names = [tool.name for tool in tools]
    assert len(names) == len(set(names))
    assert set(names) == EXPECTED_TOOLS
    assert 20 <= len(names) <= 24
    for name in names:
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name)


def test_every_tool_schema_is_a_fresh_valid_object(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    first = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    second = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    for name, schema in first.items():
        Draft202012Validator.check_schema(schema)
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema["properties"], dict)
        assert isinstance(schema["required"], list)
        assert schema is not second[name]
        assert schema["properties"] is not second[name]["properties"]


def test_destructive_tools_are_marked(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" in tools["merge_merge_request"].description.upper()
    assert "DESTRUCTIVE" in tools["delete_file"].description.upper()


def test_close_issue_description_is_not_destructive(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    assert "DESTRUCTIVE" not in tools["close_issue"].description.upper()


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
    assert result.message == "No access token."


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (201, Status.CONNECTED),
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
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(status_code, {}))
    assert plugin.connect().status is expected


def test_connect_timeout_is_error(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    assert plugin.connect().status is Status.ERROR


def test_ping_uses_user_endpoint_and_private_token_header(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"username": "alice"}))
    assert plugin.ping() is Status.CONNECTED
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_ROOT}/user"
    assert call["headers"]["PRIVATE-TOKEN"] == TOKEN
    assert call["timeout"] == example.PROBE_TIMEOUT
    assert 0 < call["timeout"] <= 30


def test_ping_without_token_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a token")

    monkeypatch.setattr(example, "_request", fail)
    assert plugin.ping() is Status.NOT_CONNECTED


def test_ping_after_401_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(401))
    assert plugin.ping() is Status.AUTH_EXPIRED


# ---------------------------------------------------------------------------
# Every tool has a success case
# ---------------------------------------------------------------------------

_FILE_CONTENT = base64.b64encode(b"hello world").decode("ascii")

_SUCCESS_CASES: dict[str, tuple[dict[str, Any], Any, int]] = {
    "whoami": ({}, {"id": 1, "username": "alice", "name": "Alice"}, 200),
    "list_projects": ({}, [{"id": 1, "name": "p", "path_with_namespace": "g/p"}], 200),
    "get_project": (
        {"project": "group/sub"},
        {"id": 1, "path_with_namespace": "group/sub"},
        200,
    ),
    "list_project_members": (
        {"project": "g/p"},
        [{"id": 2, "username": "bob", "access_level": 30}],
        200,
    ),
    "list_issues": ({"project": "g/p"}, [{"iid": 1, "title": "Bug", "state": "opened"}], 200),
    "get_issue": ({"project": "g/p", "issue_iid": 1}, {"iid": 1, "title": "Bug"}, 200),
    "create_issue": ({"project": "g/p", "title": "New"}, {"iid": 2, "title": "New"}, 201),
    "update_issue": (
        {"project": "g/p", "issue_iid": 1, "title": "Renamed"},
        {"iid": 1, "title": "Renamed"},
        200,
    ),
    "close_issue": (
        {"project": "g/p", "issue_iid": 1},
        {"iid": 1, "state": "closed"},
        200,
    ),
    "list_merge_requests": ({"project": "g/p"}, [{"iid": 1, "state": "opened"}], 200),
    "get_merge_request": (
        {"project": "g/p", "merge_request_iid": 1},
        {"iid": 1, "state": "opened"},
        200,
    ),
    "create_merge_request": (
        {"project": "g/p", "source_branch": "f", "target_branch": "main", "title": "MR"},
        {"iid": 1},
        201,
    ),
    "update_merge_request": (
        {"project": "g/p", "merge_request_iid": 1, "title": "MR2"},
        {"iid": 1, "title": "MR2"},
        200,
    ),
    "merge_merge_request": (
        {"project": "g/p", "merge_request_iid": 1},
        {"state": "merged", "merge_commit_sha": "abc123"},
        200,
    ),
    "list_branches": ({"project": "g/p"}, [{"name": "main", "default": True}], 200),
    "create_branch": (
        {"project": "g/p", "branch": "feature/x", "ref": "main"},
        {"name": "feature/x"},
        201,
    ),
    "list_pipelines": (
        {"project": "g/p"},
        [{"id": 5, "status": "success", "ref": "main"}],
        200,
    ),
    "get_pipeline": ({"project": "g/p", "pipeline_id": 5}, {"id": 5, "status": "success"}, 200),
    "list_pipeline_jobs": ({"project": "g/p", "pipeline_id": 5}, [{"id": 9, "name": "test"}], 200),
    "retry_pipeline_job": ({"project": "g/p", "job_id": 9}, {"id": 9, "status": "pending"}, 201),
    "get_file": (
        {"project": "g/p", "file_path": "a.txt", "ref": "main"},
        {
            "file_name": "a.txt",
            "file_path": "a.txt",
            "ref": "main",
            "size": 11,
            "encoding": "base64",
            "content": _FILE_CONTENT,
        },
        200,
    ),
    "create_or_update_file": (
        {
            "project": "g/p",
            "file_path": "a.txt",
            "branch": "main",
            "content": "x",
            "commit_message": "m",
        },
        {"file_path": "a.txt", "branch": "main"},
        201,
    ),
    "delete_file": (
        {"project": "g/p", "file_path": "a.txt", "branch": "main", "commit_message": "m"},
        None,
        204,
    ),
    "search": (
        {"scope": "projects", "search": "shop"},
        [{"id": 1, "path_with_namespace": "g/shop"}],
        200,
    ),
}


@pytest.mark.parametrize("tool_name", sorted(_SUCCESS_CASES))
def test_each_tool_success(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    args, payload, status = _SUCCESS_CASES[tool_name]
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(status, payload))
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is True, result.error
    assert isinstance(result.result, dict)


def test_whoami_reports_profile_without_token_value(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(
        monkeypatch, example, response=FakeResponse(200, {"id": 1, "username": "alice"})
    )
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["user"]["username"] == "alice"
    assert TOKEN not in json.dumps(result.result)
    assert http.calls[0]["headers"]["PRIVATE-TOKEN"] == TOKEN


# ---------------------------------------------------------------------------
# Project identifier encoding and derived URLs
# ---------------------------------------------------------------------------


def test_namespaced_project_is_fully_url_encoded(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": 1}))
    result = plugin.invoke_tool("get_project", {"project": "group/sub"})
    assert result.ok is True
    assert http.calls[0]["url"] == f"{API_ROOT}/projects/group%2Fsub"
    assert quote("group/sub", safe="") in http.calls[0]["url"]


def test_numeric_project_id_is_used_verbatim(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": 42}))
    plugin.invoke_tool("get_project", {"project": "42"})
    assert http.calls[0]["url"] == f"{API_ROOT}/projects/42"


@pytest.mark.parametrize(
    "bad_project",
    ["", "   ", "group/project\r\nX-Injected: 1", "group\x00project"],
)
def test_invalid_project_identifiers_are_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_project: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_project", {"project": bad_project})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_file_path_is_fully_encoded(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {
                "file_name": "readme.md",
                "file_path": "docs/readme.md",
                "ref": "main",
                "encoding": "base64",
                "content": base64.b64encode(b"hi").decode("ascii"),
            },
        ),
    )
    plugin.invoke_tool("get_file", {"project": "g/p", "file_path": "docs/readme.md", "ref": "main"})
    assert quote("docs/readme.md", safe="") in http.calls[0]["url"]
    assert http.calls[0]["params"] == {"ref": "main"}


# ---------------------------------------------------------------------------
# Pagination and filters
# ---------------------------------------------------------------------------


def test_pagination_defaults_and_clamping(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_issues", {"project": "g/p"})
    assert http.calls[0]["params"]["page"] == 1
    assert http.calls[0]["params"]["per_page"] == 20

    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("list_issues", {"project": "g/p", "per_page": 5000, "page": 3})
    assert http.calls[0]["params"]["per_page"] == 100
    assert http.calls[0]["params"]["page"] == 3


def test_list_projects_bool_and_filter_params(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool(
        "list_projects",
        {"membership": True, "owned": False, "simple": True, "search": "shop", "sort": "asc"},
    )
    params = http.calls[0]["params"]
    assert params["membership"] == "true"
    assert params["owned"] == "false"
    assert params["simple"] == "true"
    assert params["search"] == "shop"
    assert params["sort"] == "asc"


def test_list_issues_passes_filters(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool(
        "list_issues",
        {"project": "g/p", "state": "closed", "labels": "bug", "search": "crash"},
    )
    params = http.calls[0]["params"]
    assert params["state"] == "closed"
    assert params["labels"] == "bug"
    assert params["search"] == "crash"


def test_list_pipeline_jobs_uses_scope_array(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool(
        "list_pipeline_jobs", {"project": "g/p", "pipeline_id": 5, "scope": "failed"}
    )
    assert http.calls[0]["params"]["scope[]"] == "failed"


# ---------------------------------------------------------------------------
# Write tools build the expected bodies / methods
# ---------------------------------------------------------------------------


def test_close_issue_puts_state_event(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"iid": 5, "state": "closed"}))
    result = plugin.invoke_tool("close_issue", {"project": "g/p", "issue_iid": 5})
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_ROOT}/projects/g%2Fp/issues/5"
    assert call["json"] == {"state_event": "close"}


def test_merge_merge_request_puts_merge(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"state": "merged", "merge_commit_sha": "abc"}),
    )
    result = plugin.invoke_tool(
        "merge_merge_request",
        {"project": "g/p", "merge_request_iid": 3, "squash": True, "sha": "deadbeef"},
    )
    assert result.ok is True
    assert result.result == {
        "state": "merged",
        "merge_commit_sha": "abc",
        "squash_commit_sha": None,
        "sha": None,
    }
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_ROOT}/projects/g%2Fp/merge_requests/3/merge"
    assert call["json"] == {"sha": "deadbeef", "squash": True}


def test_create_merge_request_builds_body(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(201, {"iid": 4}))
    plugin.invoke_tool(
        "create_merge_request",
        {
            "project": "g/p",
            "source_branch": "feature/x",
            "target_branch": "main",
            "title": "Add feature",
            "remove_source_branch": True,
        },
    )
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_ROOT}/projects/g%2Fp/merge_requests"
    assert call["json"] == {
        "source_branch": "feature/x",
        "target_branch": "main",
        "title": "Add feature",
        "remove_source_branch": True,
    }


def test_create_or_update_file_posts_by_default(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(201, {"file_path": "a.txt"}))
    result = plugin.invoke_tool(
        "create_or_update_file",
        {
            "project": "g/p",
            "file_path": "docs/readme.md",
            "branch": "main",
            "content": "hello",
            "commit_message": "Add readme",
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_ROOT}/projects/g%2Fp/repository/files/docs%2Freadme.md"
    assert call["json"] == {
        "branch": "main",
        "content": "hello",
        "commit_message": "Add readme",
    }
    assert result.result is not None
    assert result.result["action"] == "created"


def test_create_or_update_file_uses_put_when_update(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"file_path": "a.txt"}))
    result = plugin.invoke_tool(
        "create_or_update_file",
        {
            "project": "g/p",
            "file_path": "a.txt",
            "branch": "main",
            "content": "hello",
            "commit_message": "Update",
            "update": True,
        },
    )
    assert http.calls[0]["method"] == "PUT"
    assert result.result is not None
    assert result.result["action"] == "updated"


def test_delete_file_deletes_with_branch_and_message(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(204, None))
    result = plugin.invoke_tool(
        "delete_file",
        {"project": "g/p", "file_path": "old.txt", "branch": "main", "commit_message": "Remove"},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["deleted"] is True
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_ROOT}/projects/g%2Fp/repository/files/old.txt"
    assert call["params"] == {"branch": "main", "commit_message": "Remove"}


def test_get_file_decodes_base64(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    encoded = base64.b64encode(b"line one\nline two\n").decode("ascii")
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {"file_path": "a.txt", "encoding": "base64", "content": encoded},
        ),
    )
    result = plugin.invoke_tool("get_file", {"project": "g/p", "file_path": "a.txt", "ref": "main"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["content"] == "line one\nline two\n"


def test_search_project_scoped_uses_project_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    plugin.invoke_tool("search", {"scope": "blobs", "search": "TODO", "project": "g/p"})
    call = http.calls[0]
    assert call["url"] == f"{API_ROOT}/projects/g%2Fp/search"
    assert call["params"]["scope"] == "blobs"
    assert call["params"]["search"] == "TODO"


def test_search_rejects_unknown_scope(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("search", {"scope": "commits", "search": "x"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "payload", "code", "retryable", "needle"),
    [
        (401, None, "auth_expired", False, None),
        (403, None, "auth_expired", False, None),
        (404, None, "not_found", False, None),
        (409, {"message": "conflict"}, "conflict", False, "conflict"),
        (422, {"message": "Validation Failed"}, "upstream_error", False, "Validation Failed"),
        (429, None, "rate_limited", True, None),
        (500, None, "upstream_unavailable", True, None),
        (503, None, "upstream_unavailable", True, None),
    ],
)
def test_status_mapping(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    payload: Any,
    code: str,
    retryable: bool,
    needle: str | None,
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(status_code, payload))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    if needle is not None:
        assert needle in result.error.message


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    _install(monkeypatch, example, exc=requests.Timeout("slow"))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_connection_error_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    _install(monkeypatch, example, exc=requests.ConnectionError("boom"))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    _install(monkeypatch, example, response=FakeResponse(200, json_raises=True))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"


def test_tool_without_token_is_auth_expired(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


def test_token_with_newline_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="glpat\r\nInjected: 1")
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


# ---------------------------------------------------------------------------
# Defensive validation (no HTTP on a rejected call)
# ---------------------------------------------------------------------------


def test_missing_required_issue_iid_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("get_issue", {"project": "g/p"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_issue_requires_title_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(201, {}))
    result = plugin.invoke_tool("create_issue", {"project": "g/p"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_issue_requires_a_field_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool("update_issue", {"project": "g/p", "issue_iid": 1})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_merge_request_requires_a_field_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {}))
    result = plugin.invoke_tool(
        "update_merge_request", {"project": "g/p", "merge_request_iid": 1}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Base URL override, headers and timeouts
# ---------------------------------------------------------------------------


def test_base_url_comes_from_environment_at_call_time(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    monkeypatch.setenv(BASE_URL_ENV, "https://gitlab.test/api/v4/")
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": 1}))
    result = plugin.invoke_tool("get_project", {"project": "g/p"})
    assert result.ok is True
    assert http.calls[0]["url"] == "https://gitlab.test/api/v4/projects/g%2Fp"


def test_private_token_header_and_not_in_query(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": 1}))
    plugin.invoke_tool("get_project", {"project": "g/p"})
    call = http.calls[0]
    assert call["headers"]["PRIVATE-TOKEN"] == TOKEN
    assert "Authorization" not in call["headers"]
    assert TOKEN not in call["url"]
    assert TOKEN not in json.dumps(call["params"])


def test_every_tool_request_has_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, {"id": 1}))
    plugin.invoke_tool("get_project", {"project": "g/p"})
    timeout = http.calls[0]["timeout"]
    assert isinstance(timeout, (int, float))
    assert 0 < timeout <= 30
    assert timeout == example.HTTP_TIMEOUT


# ---------------------------------------------------------------------------
# No credential leakage
# ---------------------------------------------------------------------------


def test_no_token_in_results_descriptions_schemas_storage_or_logs(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, _, logs = _make_plugin(example, token=TOKEN)

    _install(monkeypatch, example, response=FakeResponse(200, {"id": 1, "username": "alice"}))
    results = [plugin.invoke_tool("whoami", {})]

    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, [{"id": 1, "path_with_namespace": "group/sub"}]),
    )
    results.append(plugin.invoke_tool("list_projects", {}))

    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, {"id": 1, "path_with_namespace": "group/sub"}),
    )
    results.append(plugin.invoke_tool("get_project", {"project": "group/sub"}))

    # A failure message must not include the token either.
    _install(monkeypatch, example, response=FakeResponse(401))
    results.append(plugin.invoke_tool("list_projects", {}))

    tools = [
        {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
        for tool in plugin.list_tools()
    ]
    serialized = json.dumps(
        {
            "results": [
                {"result": r.result, "error": r.error.message if r.error else None}
                for r in results
            ],
            "tools": tools,
            "storage": storage.values,
            "logs": logs,
        }
    )
    assert TOKEN not in serialized


def test_list_projects_exposes_pagination_headers(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            [{"id": 1, "name": "shop", "path_with_namespace": "g/shop"}],
            headers={
                "X-Next-Page": "2",
                "X-Total": "57",
                "X-Total-Pages": "3",
            },
        ),
    )
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["pagination"] == {
        "next_page": 2,
        "total": 57,
        "total_pages": 3,
    }


def test_get_file_oversized_skips_decode(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    encoded = base64.b64encode(b"tiny").decode("ascii")
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {
                "file_path": "a.bin",
                "size": 5_000_000,
                "encoding": "base64",
                "content": encoded,
            },
        ),
    )
    result = plugin.invoke_tool(
        "get_file", {"project": "g/p", "file_path": "a.bin", "ref": "main"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["content"] is None
    assert result.result["truncated"] is True
    assert result.result["content_omitted"] is True


def test_get_file_large_content_survives_output_bound(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    big = "a" * 130_000
    encoded = base64.b64encode(big.encode("utf-8")).decode("ascii")
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            {
                "file_path": "big.txt",
                "size": 100_000,
                "encoding": "base64",
                "content": encoded,
            },
        ),
    )
    result = plugin.invoke_tool(
        "get_file", {"project": "g/p", "file_path": "big.txt", "ref": "main"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result.get("truncated") is True
    assert result.result["file_path"] == "big.txt"
    assert len(result.result["content"]) == example.MAX_FILE_CHARS


def test_search_projects_scope_with_project_is_rejected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token=TOKEN)
    http = _install(monkeypatch, example, response=FakeResponse(200, []))
    result = plugin.invoke_tool(
        "search", {"scope": "projects", "search": "x", "project": "g/p"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []
