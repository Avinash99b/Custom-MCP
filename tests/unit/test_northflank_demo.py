"""Unit tests for the ``northflank`` connector plugin.

The example module is imported directly from ``plugin_examples/northflank`` and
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
from jsonschema.exceptions import ValidationError

from mcp_plugin_sdk import AuthMode, PluginContext, Status

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "northflank"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

BASE_URL_ENV = "CUSTOM_MCP_NORTHFLANK_BASE_URL"
TOOL_NAME_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")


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
        headers: dict[str, str],
        params: dict[str, Any] | None = None,
        json: Any = None,
        timeout: float = 20.0,
    ) -> FakeResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "params": params,
                "json": json,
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
    spec = importlib.util.spec_from_file_location("northflank_plugin_under_test", PLUGIN_PATH)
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
    module: Any, *, key: str | None = None
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if key is not None:
        secrets.set("core.api_key", key)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="northflank",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/northflank/oauth/callback",
    )
    return module.NorthflankPlugin(ctx), storage, secrets, logs


def _install(monkeypatch: pytest.MonkeyPatch, module: Any, http: RecordingHttp) -> None:
    monkeypatch.setattr(module, "_request", http)


# ---------------------------------------------------------------------------
# Manifest and auth
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_api_key_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "northflank"
    assert parsed["entry"] == "plugin:NorthflankPlugin"
    assert parsed["auth_modes"] == ["api_key"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "northflank"
    assert manifest.entry_class == "NorthflankPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["api_key"]


def test_auth_methods_is_api_key_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.API_KEY]


# ---------------------------------------------------------------------------
# Tool surface / schemas
# ---------------------------------------------------------------------------


def test_tool_names_are_unique_and_valid(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    names = [tool.name for tool in plugin.list_tools()]
    assert len(names) == len(set(names))
    assert all(TOOL_NAME_RE.fullmatch(name) for name in names)
    # A representative slice of the required surface.
    for required in (
        "whoami",
        "list_projects",
        "get_project",
        "create_project",
        "delete_project",
        "list_services",
        "get_service",
        "update_service",
        "delete_service",
        "scale_service",
        "list_deployments",
        "get_deployment",
        "deploy_service",
        "list_builds",
        "get_build",
        "trigger_build",
        "cancel_build",
        "list_jobs",
        "run_job",
        "list_secrets",
        "create_secret",
        "delete_secret",
        "list_registries",
        "list_plans",
        "list_nodes",
        "list_domains",
    ):
        assert required in names


def test_every_schema_is_a_fresh_valid_object_schema(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    first = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    second = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    for name, schema in first.items():
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema["properties"], dict)
        assert set(schema["required"]) <= set(schema["properties"])
        Draft202012Validator.check_schema(schema)
        assert schema is not second[name]


def test_schemas_are_independent_across_listings(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    first = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    first["get_project"]["properties"]["project_id"]["type"] = "integer"
    second = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    assert second["get_project"]["properties"]["project_id"]["type"] == "string"


def test_get_project_schema_requires_project_id(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    schema = {tool.name: tool.input_schema for tool in plugin.list_tools()}["get_project"]
    assert schema["required"] == ["project_id"]
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate({})


def test_destructive_descriptions(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in ("delete_project", "delete_service", "delete_secret", "cancel_build"):
        assert "DESTRUCTIVE" in tools[name].description.upper()


def test_side_effect_descriptions_are_flagged(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in ("scale_service", "pause_service", "deploy_service", "trigger_build", "run_job"):
        assert "SIDE EFFECT" in tools[name].description.upper()


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a key")

    monkeypatch.setattr(example, "_request", fail)
    result = plugin.connect()
    assert result.status is Status.NOT_CONNECTED
    assert result.message == "No API token."


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, Status.CONNECTED),
        (401, Status.AUTH_EXPIRED),
        (403, Status.AUTH_EXPIRED),
        (503, Status.ERROR),
        (429, Status.ERROR),
    ],
)
def test_connect_status_matrix(
    example: Any, monkeypatch: pytest.MonkeyPatch, status_code: int, expected: Status
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    _install(monkeypatch, example, RecordingHttp(FakeResponse(status_code, {"data": {}})))
    assert plugin.connect().status is expected


def test_connect_timeout_is_error(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    _install(monkeypatch, example, RecordingHttp(exc=requests.Timeout("slow")))
    assert plugin.connect().status is Status.ERROR


def test_ping_matrix(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    _install(monkeypatch, example, RecordingHttp(FakeResponse(200, {"data": {}})))
    assert plugin.ping() is Status.CONNECTED
    _install(monkeypatch, example, RecordingHttp(FakeResponse(401)))
    assert plugin.ping() is Status.AUTH_EXPIRED
    _install(monkeypatch, example, RecordingHttp(FakeResponse(500)))
    assert plugin.ping() is Status.ERROR


def test_ping_without_key_is_not_connected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a key")

    monkeypatch.setattr(example, "_request", fail)
    assert plugin.ping() is Status.NOT_CONNECTED


def test_probe_uses_bounded_projects_request(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {}}))
    _install(monkeypatch, example, http)
    plugin.connect()
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"].endswith("/projects")
    assert call["params"] == {"per_page": 1}
    assert call["timeout"] == example.PROBE_TIMEOUT


# ---------------------------------------------------------------------------
# whoami / no leakage
# ---------------------------------------------------------------------------


def test_whoami_reports_presence_without_token(example: Any) -> None:
    token = "nf-super-secret-token-123"
    plugin, _, _, _ = _make_plugin(example, key=token)
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result == {
        "mode": "api_key",
        "connected": False,
        "credential_present": True,
    }
    assert token not in json.dumps(result.result)


def test_whoami_reflects_successful_connect(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    _install(monkeypatch, example, RecordingHttp(FakeResponse(200, {"data": {}})))
    assert plugin.connect().status is Status.CONNECTED
    result = plugin.invoke_tool("whoami", {})
    assert result.result is not None
    assert result.result["connected"] is True


def test_no_token_material_in_results_logs_or_descriptions(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "nf-super-secret-token-123"
    plugin, _, _, logs = _make_plugin(example, key=token)
    _install(
        monkeypatch,
        example,
        RecordingHttp(
            FakeResponse(
                200,
                {
                    "data": {
                        "projects": [{"id": "p", "name": "P"}],
                        "id": "p",
                        "name": "P",
                    }
                },
            )
        ),
    )
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_projects", {}),
        plugin.invoke_tool("get_project", {"project_id": "p"}),
    ]
    serialized = json.dumps(
        [
            {"result": r.result, "error": r.error.message if r.error else None}
            for r in results
        ]
    )
    tool_blob = json.dumps(
        [
            {"name": t.name, "description": t.description, "schema": t.input_schema}
            for t in plugin.list_tools()
        ]
    )
    assert token not in serialized
    assert token not in tool_blob
    assert token not in " ".join(message for _, message in logs)


# ---------------------------------------------------------------------------
# Success paths, paths, and pagination
# ---------------------------------------------------------------------------


def test_list_projects_passes_pagination_and_surfaces_metadata(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "data": {"projects": [{"id": "a"}, {"id": "b"}]},
                "pagination": {"hasNextPage": True, "cursor": "next", "count": 2},
            },
        )
    )
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool("list_projects", {"per_page": 10, "page": 2, "cursor": "abc"})
    assert result.ok is True
    assert http.calls[0]["params"] == {"per_page": 10, "page": 2, "cursor": "abc"}
    assert result.result is not None
    assert result.result["count"] == 2
    assert result.result["pagination"] == {"hasNextPage": True, "cursor": "next", "count": 2}


def test_list_projects_clamps_per_page(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"projects": []}}))
    _install(monkeypatch, example, http)
    plugin.invoke_tool("list_projects", {"per_page": 1000})
    assert http.calls[0]["params"] == {"per_page": example.MAX_PER_PAGE}


def test_base_url_override_comes_from_environment(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    monkeypatch.setenv(BASE_URL_ENV, "https://api.test/v1")
    http = RecordingHttp(FakeResponse(200, {"data": {"projects": []}}))
    _install(monkeypatch, example, http)
    plugin.invoke_tool("list_projects", {})
    assert http.calls[0]["url"] == "https://api.test/v1/projects"


def test_get_project_uses_nested_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"id": "my-project", "name": "My"}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool("get_project", {"project_id": "my-project"})
    assert result.ok is True
    assert result.result == {"project": {"id": "my-project", "name": "My"}}
    assert http.calls[0]["url"].endswith("/v1/projects/my-project")


def test_get_service_uses_project_and_service_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"id": "svc"}}))
    _install(monkeypatch, example, http)
    plugin.invoke_tool("get_service", {"project_id": "proj", "service_id": "svc"})
    assert http.calls[0]["url"].endswith("/v1/projects/proj/services/svc")


def test_get_build_uses_nested_build_path(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"id": "b1"}}))
    _install(monkeypatch, example, http)
    plugin.invoke_tool(
        "get_build", {"project_id": "p", "service_id": "s", "build_id": "b1"}
    )
    assert http.calls[0]["url"].endswith("/v1/projects/p/services/s/build/b1")


def test_create_project_requires_exactly_one_of_region_or_cluster(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"id": "p"}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool("create_project", {"name": "My Project"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_project_sends_body(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(201, {"data": {"id": "my-project"}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool(
        "create_project", {"name": "My Project", "region": "europe-west"}
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["json"] == {"name": "My Project", "region": "europe-west"}


def test_scale_service_posts_instances(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool(
        "scale_service", {"project_id": "p", "service_id": "s", "instances": 2}
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/v1/projects/p/services/s/scale")
    assert call["json"] == {"instances": 2}


def test_pause_service_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {}}))
    _install(monkeypatch, example, http)
    plugin.invoke_tool("pause_service", {"project_id": "p", "service_id": "s"})
    assert http.calls[0]["url"].endswith("/v1/projects/p/services/s/pause")


def test_cancel_build_deletes_build(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(204))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool(
        "cancel_build", {"project_id": "p", "service_id": "s", "build_id": "b1"}
    )
    assert result.ok is True
    assert http.calls[0]["method"] == "DELETE"
    assert http.calls[0]["url"].endswith("/v1/projects/p/services/s/build/b1")


def test_list_nodes_uses_cluster_path(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"nodes": []}}))
    _install(monkeypatch, example, http)
    plugin.invoke_tool("list_nodes", {"cluster_id": "cl-1", "status": "ready"})
    call = http.calls[0]
    assert call["url"].endswith("/v1/cloud-providers/clusters/cl-1/nodes")
    assert call["params"] == {"per_page": example.DEFAULT_PER_PAGE, "status": "ready"}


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
        (422, "upstream_error", False),
        (429, "rate_limited", True),
        (500, "upstream_unavailable", True),
        (503, "upstream_unavailable", True),
    ],
)
def test_status_mapping(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    code: str,
    retryable: bool,
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    _install(
        monkeypatch,
        example,
        RecordingHttp(FakeResponse(status_code, {"error": {"message": "x"}})),
    )
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    _install(monkeypatch, example, RecordingHttp(exc=requests.Timeout("slow")))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    _install(monkeypatch, example, RecordingHttp(FakeResponse(200, json_raises=True)))
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"


def test_tool_without_token_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a key")

    monkeypatch.setattr(example, "_request", fail)
    result = plugin.invoke_tool("list_projects", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


# ---------------------------------------------------------------------------
# Path-segment validation and encoding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_id",
    [
        "../projects",
        "a/b",
        "a b",
        "a*b",
        "a?x=1",
        "a#frag",
        "-leading",
        "a" * 64,
        "",
        "   ",
        "a\nb",
    ],
)
def test_get_project_rejects_unsafe_segments(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool("get_project", {"project_id": bad_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_get_service_rejects_unsafe_service_segment(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool(
        "get_service", {"project_id": "ok", "service_id": "../../secrets"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_valid_segment_with_dots_is_preserved(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"id": "my.project-1"}}))
    _install(monkeypatch, example, http)
    plugin.invoke_tool("get_project", {"project_id": "my.project-1"})
    assert http.calls[0]["url"].endswith("/v1/projects/my.project-1")


# ---------------------------------------------------------------------------
# Missing required arguments (defensive, bypassing host schema validation)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_project", {}),
        ("delete_project", {}),
        ("get_service", {"project_id": "p"}),
        ("scale_service", {"project_id": "p", "service_id": "s"}),
        ("create_secret", {"project_id": "p"}),
        ("run_job", {"project_id": "p"}),
        ("get_build", {"project_id": "p", "service_id": "s"}),
        ("list_nodes", {}),
    ],
)
def test_missing_required_arguments_return_invalid_arguments(
    example: Any, monkeypatch: pytest.MonkeyPatch, tool: str, args: dict[str, Any]
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool(tool, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_update_service_requires_non_empty_patch(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool(
        "update_service",
        {"project_id": "p", "service_id": "s", "service_type": "deployment", "patch": {}},
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------


def test_list_secrets_never_returns_values(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    _install(
        monkeypatch,
        example,
        RecordingHttp(
            FakeResponse(
                200,
                {
                    "data": {
                        "secrets": [
                            {
                                "id": "app-secrets",
                                "name": "app-secrets",
                                "secretType": "environment",
                                "priority": 0,
                                "description": "app secrets",
                                "secrets": {"variables": {"API_KEY": "super-secret-value"}},
                            }
                        ]
                    }
                },
            )
        ),
    )
    result = plugin.invoke_tool("list_secrets", {"project_id": "p"})
    assert result.ok is True
    assert result.result is not None
    serialized = json.dumps(result.result)
    assert "super-secret-value" not in serialized
    item = result.result["secrets"][0]
    assert item["id"] == "app-secrets"
    assert "secrets" not in item
    assert "variables" not in item


def test_create_secret_never_echoes_values(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(
        FakeResponse(
            201,
            {
                "data": {
                    "id": "new-secret",
                    "name": "new-secret",
                    "secretType": "environment",
                    "priority": 0,
                    "secrets": {"variables": {"TOKEN": "leaked-value-xyz"}},
                }
            },
        )
    )
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool(
        "create_secret",
        {
            "project_id": "p",
            "name": "new-secret",
            "secret_type": "environment",
            "variables": {"TOKEN": "leaked-value-xyz"},
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert "leaked-value-xyz" not in json.dumps(result.result)
    assert "secrets" not in result.result["secret"]
    # The values are still sent upstream so the group can be created.
    sent = http.calls[0]["json"]
    assert sent["name"] == "new-secret"
    assert sent["secretType"] == "environment"
    assert sent["priority"] == 0
    assert sent["secrets"] == {"variables": {"TOKEN": "leaked-value-xyz"}}


# ---------------------------------------------------------------------------
# Finite timeout
# ---------------------------------------------------------------------------


def test_http_helper_always_gets_a_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"projects": []}}))
    _install(monkeypatch, example, http)
    plugin.invoke_tool("list_projects", {})
    timeout = http.calls[0]["timeout"]
    assert isinstance(timeout, float)
    assert 0 < timeout <= 30
    assert http.calls[0]["headers"]["Authorization"] == "Bearer token"
    assert http.calls[0]["headers"]["Content-Type"] == "application/json"


def test_update_service_puts_type_before_service_id(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"service": {"id": "s"}}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool(
        "update_service",
        {
            "project_id": "p",
            "service_id": "s",
            "service_type": "deployment",
            "patch": {"name": "renamed"},
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "PATCH"
    assert call["url"] == (
        f"{example.DEFAULT_BASE_URL}/projects/p/services/deployment/s"
    )
    assert call["json"] == {"name": "renamed"}


def test_run_job_uses_camel_case_runtime_environment(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, key="token")
    http = RecordingHttp(FakeResponse(200, {"data": {"run": {"id": "r"}}}))
    _install(monkeypatch, example, http)
    result = plugin.invoke_tool(
        "run_job",
        {
            "project_id": "p",
            "job_id": "j",
            "runtime_environment": {"A": "1"},
            "deployment": {"d": True},
        },
    )
    assert result.ok is True
    body = http.calls[0]["json"]
    assert body == {
        "runtimeEnvironment": {"A": "1"},
        "deployment": {"d": True},
    }
    assert "runtime_environment" not in body
