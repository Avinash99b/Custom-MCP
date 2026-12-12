"""Unit tests for the ``github`` connector plugin.

The example module is imported directly from ``plugin_examples/github`` and
driven with an in-memory storage/secret context. Every HTTP call is served by a
monkeypatched ``_request``, so nothing touches the network.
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

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "github"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_GITHUB_BASE_URL"

EXPECTED_TOOLS = {
    "get_authenticated_user",
    "list_repositories",
    "get_repository",
    "list_issues",
    "get_issue",
    "create_issue",
    "update_issue",
    "add_issue_comment",
    "list_issue_comments",
    "list_pull_requests",
    "get_pull_request",
    "create_pull_request",
    "merge_pull_request",
    "list_branches",
    "get_file_contents",
    "create_or_update_file",
    "delete_file",
    "list_commits",
    "get_commit",
    "search_repositories",
    "search_code",
    "search_issues",
    "list_workflow_runs",
    "dispatch_workflow",
    "list_releases",
    "create_release",
    "list_notifications",
}


class MemoryStorage:
    """Minimal in-memory implementation of the SDK ``Storage`` protocol."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.values[key] = value

    def delete(self, key: str) -> bool:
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
    spec = importlib.util.spec_from_file_location("github_plugin_under_test", PLUGIN_PATH)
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
        slug="github",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/github/oauth/callback",
    )
    return module.GitHubPlugin(ctx), storage, secrets, logs


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "github"
    assert parsed["display_name"] == "GitHub"
    assert parsed["entry"] == "plugin:GitHubPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "github"
    assert manifest.entry_class == "GitHubPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


# ---------------------------------------------------------------------------
# Auth methods and tool surface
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
    assert 22 <= len(names) <= 27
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
    assert "DESTRUCTIVE" in tools["merge_pull_request"].description.upper()
    assert "DESTRUCTIVE" in tools["delete_file"].description.upper()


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


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (403, Status.AUTH_EXPIRED),
        (503, Status.ERROR),
    ],
)
def test_connect_status_matrix(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    expected: Status,
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    monkeypatch.setattr(example, "_request", RecordingHttp(FakeResponse(status_code, {})))
    assert plugin.connect().status is expected


def test_connect_timeout_is_error(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    monkeypatch.setattr(example, "_request", RecordingHttp(exc=requests.Timeout("slow")))
    assert plugin.connect().status is Status.ERROR


def test_ping_without_token_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a token")

    monkeypatch.setattr(example, "_request", fail)
    assert plugin.ping() is Status.NOT_CONNECTED


def test_ping_connected_after_successful_probe(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(FakeResponse(200, {"login": "octocat"}))
    monkeypatch.setattr(example, "_request", http)
    assert plugin.ping() is Status.CONNECTED
    assert http.calls[0]["url"] == "https://api.github.com/user"


# ---------------------------------------------------------------------------
# Success paths and request shape
# ---------------------------------------------------------------------------


def test_get_authenticated_user_returns_profile_and_headers(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "ghp_super_secret_token_123"
    plugin, _, _, _ = _make_plugin(example, token=token)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "login": "octocat",
                "id": 1,
                "name": "The Octocat",
                "type": "User",
                "public_repos": 8,
                "followers": 100,
                "html_url": "https://github.com/octocat",
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("get_authenticated_user", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["user"]["login"] == "octocat"
    assert result.result["user"]["type"] == "User"

    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://api.github.com/user"
    assert call["headers"]["Authorization"] == f"Bearer {token}"
    assert call["headers"]["Accept"] == "application/vnd.github+json"
    assert call["headers"]["X-GitHub-Api-Version"] == "2022-11-28"
    assert call["headers"]["User-Agent"]
    assert token not in json.dumps(result.result)


def test_base_url_comes_from_environment(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    monkeypatch.setenv(BASE_URL_ENV, "https://github.test/api/v3/")
    http = RecordingHttp(FakeResponse(200, {"login": "octocat"}))
    monkeypatch.setattr(example, "_request", http)
    plugin.invoke_tool("get_authenticated_user", {})
    assert http.calls[0]["url"] == "https://github.test/api/v3/user"


def test_list_repositories_defaults_and_result_shape(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(
            200,
            [
                {"name": "repo", "full_name": "acme/repo", "private": True},
                {"name": "other", "full_name": "acme/other", "private": False},
            ],
        )
    )
    monkeypatch.setattr(example, "_request", http)

    result = plugin.invoke_tool("list_repositories", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["count"] == 2
    assert result.result["items"][0]["full_name"] == "acme/repo"
    call = http.calls[0]
    assert call["url"].endswith("/user/repos")
    assert call["params"]["per_page"] == 30
    assert call["params"]["visibility"] == "all"


def test_list_repositories_rejects_out_of_range_per_page(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(FakeResponse(200, []))
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool("list_repositories", {"per_page": 500})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_repository_path_is_quoted(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(FakeResponse(200, {"full_name": "acme/repo"}))
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "get_repository", {"owner": "acme/../evil", "repo": "my repo"}
    )
    assert result.ok is True
    url = http.calls[0]["url"]
    assert quote("acme/../evil", safe="") in url
    assert quote("my repo", safe="") in url


def test_newline_in_path_value_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool("get_repository", {"owner": "acme\r\nX", "repo": "r"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_list_issues_passes_filters(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(200, [{"number": 1, "title": "Bug", "state": "open", "labels": []}])
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "list_issues",
        {
            "owner": "acme",
            "repo": "repo",
            "state": "closed",
            "labels": "bug",
            "sort": "updated",
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["url"] == "https://api.github.com/repos/acme/repo/issues"
    assert call["params"]["state"] == "closed"
    assert call["params"]["labels"] == "bug"
    assert call["params"]["sort"] == "updated"


def test_create_issue_posts_expected_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(201, {"number": 7, "title": "New issue", "state": "open"})
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "create_issue",
        {
            "owner": "acme",
            "repo": "repo",
            "title": "New issue",
            "body": "Details",
            "labels": ["bug"],
            "assignees": ["octocat"],
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["issue"]["number"] == 7
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["json"] == {
        "title": "New issue",
        "body": "Details",
        "labels": ["bug"],
        "assignees": ["octocat"],
    }


def test_create_issue_missing_title_is_rejected_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(FakeResponse(201, {}))
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool("create_issue", {"owner": "acme", "repo": "repo"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_issue_requires_a_field(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "update_issue", {"owner": "acme", "repo": "repo", "issue_number": 1}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_merge_pull_request_puts_and_reports_result(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(200, {"merged": True, "message": "Pull Request merged", "sha": "abc"})
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "merge_pull_request",
        {"owner": "acme", "repo": "repo", "pull_number": 3, "merge_method": "squash"},
    )
    assert result.ok is True
    assert result.result == {
        "merged": True,
        "message": "Pull Request merged",
        "sha": "abc",
    }
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"].endswith("/repos/acme/repo/pulls/3/merge")
    assert call["json"] == {"merge_method": "squash"}


# ---------------------------------------------------------------------------
# File contents: base64 encode/decode
# ---------------------------------------------------------------------------


def test_create_or_update_file_base64_encodes_content(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "content": {"path": "docs/readme.md", "sha": "newsha"},
                "commit": {"sha": "c1", "message": "Update docs"},
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "create_or_update_file",
        {
            "owner": "acme",
            "repo": "repo",
            "path": "docs/readme.md",
            "message": "Update docs",
            "content": "hello world",
            "sha": "oldsha",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["sha"] == "newsha"
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"].endswith("/repos/acme/repo/contents/docs/readme.md")
    assert call["json"]["content"] == base64.b64encode(b"hello world").decode("ascii")
    assert call["json"]["sha"] == "oldsha"
    assert call["json"]["message"] == "Update docs"


def test_create_or_update_file_omits_sha_when_creating(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(FakeResponse(201, {"content": {"sha": "s"}, "commit": {}}))
    monkeypatch.setattr(example, "_request", http)
    plugin.invoke_tool(
        "create_or_update_file",
        {
            "owner": "acme",
            "repo": "repo",
            "path": "new.txt",
            "message": "Add file",
            "content": "data",
        },
    )
    assert "sha" not in http.calls[0]["json"]


def test_get_file_contents_decodes_base64(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    encoded = base64.b64encode(b"line one\nline two\n").decode("ascii")
    wrapped = "\n".join(encoded[i : i + 10] for i in range(0, len(encoded), 10))
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "name": "app.py",
                "path": "src/app.py",
                "sha": "blobsha",
                "size": 19,
                "encoding": "base64",
                "content": wrapped,
                "html_url": "https://github.com/acme/repo/blob/main/src/app.py",
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "get_file_contents", {"owner": "acme", "repo": "repo", "path": "src/app.py"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["type"] == "file"
    assert result.result["sha"] == "blobsha"
    assert result.result["content"] == "line one\nline two\n"
    assert http.calls[0]["url"].endswith("/contents/src/app.py")


def test_get_file_contents_lists_directories(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(200, [{"name": "a.py", "type": "file", "sha": "1", "path": "pkg/a.py"}])
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "get_file_contents", {"owner": "acme", "repo": "repo", "path": "pkg"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["type"] == "directory"
    assert result.result["count"] == 1
    assert result.result["entries"][0]["path"] == "pkg/a.py"


def test_delete_file_sends_sha_and_succeeds(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(200, {"commit": {"sha": "c2", "message": "Delete file"}})
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "delete_file",
        {
            "owner": "acme",
            "repo": "repo",
            "path": "old.txt",
            "message": "Delete file",
            "sha": "blobsha",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["deleted"] is True
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["json"]["sha"] == "blobsha"


# ---------------------------------------------------------------------------
# Commits / search / actions / releases / notifications
# ---------------------------------------------------------------------------


def test_get_commit_returns_stats_and_bounded_files(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "sha": "abc",
                "commit": {"message": "msg", "author": {"name": "A", "date": "2026-01-01"}},
                "stats": {"total": 2, "additions": 1, "deletions": 1},
                "files": [{"filename": "a.py", "status": "modified", "changes": 2}],
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool("get_commit", {"owner": "acme", "repo": "repo", "ref": "main"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["commit"]["sha"] == "abc"
    assert result.result["commit"]["stats"]["total"] == 2
    assert result.result["commit"]["files"][0]["filename"] == "a.py"


def test_search_repositories_returns_total_and_items(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "total_count": 1,
                "incomplete_results": False,
                "items": [{"full_name": "acme/repo", "stargazers_count": 10}],
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool("search_repositories", {"q": "stars:>1"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["total_count"] == 1
    assert result.result["items"][0]["full_name"] == "acme/repo"
    assert http.calls[0]["url"].endswith("/search/repositories")
    assert http.calls[0]["params"]["q"] == "stars:>1"


def test_list_workflow_runs_summarizes_runs(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "total_count": 1,
                "workflow_runs": [
                    {"id": 5, "name": "CI", "status": "completed", "conclusion": "success"}
                ],
            },
        )
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool("list_workflow_runs", {"owner": "acme", "repo": "repo"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"][0]["id"] == 5
    assert http.calls[0]["url"].endswith("/actions/runs")


def test_dispatch_workflow_accepts_empty_204(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(FakeResponse(204, None))
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "dispatch_workflow",
        {
            "owner": "acme",
            "repo": "repo",
            "workflow_id": "ci.yml",
            "ref": "main",
            "inputs": {"env": "prod"},
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["dispatched"] is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/actions/workflows/ci.yml/dispatches")
    assert call["json"] == {"ref": "main", "inputs": {"env": "prod"}}


def test_create_release_posts_expected_body(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(201, {"id": 9, "tag_name": "v1.0.0", "name": "One"})
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool(
        "create_release",
        {
            "owner": "acme",
            "repo": "repo",
            "tag_name": "v1.0.0",
            "name": "One",
            "draft": True,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["release"]["tag_name"] == "v1.0.0"
    assert http.calls[0]["json"] == {
        "tag_name": "v1.0.0",
        "name": "One",
        "draft": True,
    }


def test_list_notifications_uses_default_page_size(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(
        FakeResponse(
            200,
            [
                {
                    "id": "n1",
                    "unread": True,
                    "reason": "mention",
                    "subject": {"title": "Hi", "type": "Issue"},
                    "repository": {"full_name": "acme/repo"},
                }
            ],
        )
    )
    monkeypatch.setattr(example, "_request", http)
    result = plugin.invoke_tool("list_notifications", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"][0]["repository"] == "acme/repo"
    assert http.calls[0]["params"]["per_page"] == 50
    # GitHub parses anything but a literal "false" as true.
    assert http.calls[0]["params"]["all"] == "false"
    assert http.calls[0]["params"]["participating"] == "false"


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "payload", "code", "retryable", "needle"),
    [
        (401, None, "auth_expired", False, None),
        (403, None, "auth_expired", False, None),
        (404, None, "not_found", False, None),
        (422, {"message": "Validation Failed"}, "upstream_error", False, "Validation Failed"),
        (429, None, "rate_limited", True, None),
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
    plugin, _, _, _ = _make_plugin(example, token="tok")
    monkeypatch.setattr(
        example, "_request", RecordingHttp(FakeResponse(status_code, payload))
    )
    result = plugin.invoke_tool("get_authenticated_user", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    if needle is not None:
        assert needle in result.error.message


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    monkeypatch.setattr(example, "_request", RecordingHttp(exc=requests.Timeout("slow")))
    result = plugin.invoke_tool("get_authenticated_user", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    monkeypatch.setattr(
        example, "_request", RecordingHttp(FakeResponse(200, json_raises=True))
    )
    result = plugin.invoke_tool("get_authenticated_user", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"


def test_tool_without_token_is_auth_expired(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("get_authenticated_user", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


# ---------------------------------------------------------------------------
# Timeout and credential hygiene
# ---------------------------------------------------------------------------


def test_http_calls_use_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    http = RecordingHttp(FakeResponse(200, {"login": "octocat"}))
    monkeypatch.setattr(example, "_request", http)
    plugin.invoke_tool("get_authenticated_user", {})
    timeout = http.calls[0]["timeout"]
    assert isinstance(timeout, (int, float))
    assert 0 < timeout <= 30


def test_no_token_material_in_results_descriptions_schemas_or_logs(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "ghp_secret_must_not_leak_987654321"
    plugin, storage, _, logs = _make_plugin(example, token=token)
    monkeypatch.setattr(
        example,
        "_request",
        RecordingHttp(FakeResponse(200, {"login": "octocat", "id": 1})),
    )

    results = [
        plugin.invoke_tool("get_authenticated_user", {}),
        plugin.invoke_tool("whoami", {}),
    ]
    tools = plugin.list_tools()
    serialized = json.dumps(
        {
            "results": [
                {"result": r.result, "error": r.error.message if r.error else None}
                for r in results
            ],
            "descriptions": [tool.description for tool in tools],
            "schemas": [tool.input_schema for tool in tools],
            "logs": logs,
            "storage": storage.values,
        }
    )
    assert token not in serialized
    assert result_is_safe(results[0])


def result_is_safe(result: Any) -> bool:
    """Helper: the success result is a plain dict with no credential key."""
    return (
        result.ok is True
        and isinstance(result.result, dict)
        and "token" not in json.dumps(result.result).lower()
    )


def test_403_with_rate_limit_headers_maps_to_rate_limited(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    monkeypatch.setattr(
        example,
        "_request",
        RecordingHttp(
            FakeResponse(
                403,
                {"message": "API rate limit exceeded"},
                headers={"x-ratelimit-remaining": "0"},
            )
        ),
    )
    result = plugin.invoke_tool("get_authenticated_user", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "rate_limited"
    assert result.error.retryable is True


def test_probe_treats_rate_limited_403_as_transient(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, token="tok")
    monkeypatch.setattr(
        example,
        "_request",
        RecordingHttp(
            FakeResponse(403, {"message": "secondary rate limit"}, headers={"Retry-After": "60"})
        ),
    )
    connect = plugin.connect()
    assert connect.status is not example.Status.CONNECTED
    assert connect.status is not example.Status.AUTH_EXPIRED
