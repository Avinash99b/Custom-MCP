"""Unit tests for the ``curl`` HTTP / cURL plugin.

The plugin module is imported directly from ``plugin_examples/curl`` and driven
with in-memory storage/secret contexts. Every HTTP call is served by a
monkeypatched ``_http_request`` helper, so no test touches the real network.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import requests
from jsonschema import Draft202012Validator

from mcp_plugin_sdk import AuthMode, PluginContext, Status

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "curl"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

SECRET = "Bearer super-secret-token-123456"
BODY_SECRET = "super-secret-body-123456"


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
        status_code: int = 200,
        body: bytes | str = b"",
        *,
        headers: dict[str, str] | None = None,
        url: str | None = None,
        encoding: str | None = "utf-8",
        chunks: list[bytes] | None = None,
        read_exc: BaseException | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = headers if headers is not None else {}
        self.url = url
        self.encoding = encoding
        self._chunks = chunks
        self._read_exc = read_exc
        self.closed = False
        self.yielded = 0

    def iter_content(self, chunk_size: int = 1) -> Any:
        if self._read_exc is not None:
            raise self._read_exc
        if self._chunks is not None:
            for chunk in self._chunks:
                self.yielded += len(chunk)
                yield chunk
            return
        for index in range(0, len(self.content), chunk_size):
            chunk = self.content[index : index + chunk_size]
            self.yielded += len(chunk)
            yield chunk

    def close(self) -> None:
        self.closed = True


class RecordingRequest:
    """A monkeypatched ``_http_request`` that records every call."""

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
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        raw_body: str | None = None,
        timeout: float = 15.0,
        follow_redirects: bool = True,
        stream: bool = True,
    ) -> FakeResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": params,
                "headers": headers,
                "json_body": json_body,
                "raw_body": raw_body,
                "timeout": timeout,
                "follow_redirects": follow_redirects,
                "stream": stream,
            }
        )
        if self.exc is not None:
            raise self.exc
        assert self.response is not None
        return self.response


@pytest.fixture(scope="module")
def example() -> Any:
    """Import the plugin module directly from its source file."""
    spec = importlib.util.spec_from_file_location("curl_plugin_under_test", PLUGIN_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


def _make_plugin(
    module: Any,
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="curl",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url="https://mcp.example.com/mcp/curl/oauth/callback",
    )
    return module.CurlPlugin(ctx), storage, secrets, logs


def _install(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    *,
    response: FakeResponse | None = None,
    exc: BaseException | None = None,
) -> RecordingRequest:
    http = RecordingRequest(response, exc)
    monkeypatch.setattr(module, "_http_request", http)
    return http


def _ok_response(
    *,
    body: bytes | str = b"ok",
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    url: str | None = None,
    chunks: list[bytes] | None = None,
) -> FakeResponse:
    return FakeResponse(
        status_code,
        body,
        headers=headers if headers is not None else {"Content-Type": "text/plain"},
        url=url if url is not None else "https://example.test/result",
        chunks=chunks,
    )


# ---------------------------------------------------------------------------
# Manifest, load and tool surface
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_none_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "curl"
    assert parsed["display_name"] == "HTTP / cURL"
    assert parsed["entry"] == "plugin:CurlPlugin"
    assert parsed["auth_modes"] == ["none"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "curl"
    assert manifest.entry_class == "CurlPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["none"]


def test_auth_methods_is_none_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.NONE]


def test_tool_names_are_unique_valid_and_complete(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = plugin.list_tools()
    names = [tool.name for tool in tools]
    assert len(names) == len(set(names))
    assert set(names) == {"http_request", "http_get", "http_post"}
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
        for required in schema.get("required", []):
            assert required in schema["properties"]


def test_tool_descriptions_cover_defaults_bounds_and_text_body(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for tool in tools.values():
        description = tool.description.lower()
        assert "text" in description
        assert "internal network" in description
    assert "http_get" in tools
    request_props = tools["http_request"].input_schema["properties"]
    assert request_props["timeout_seconds"]["default"] == 15
    assert request_props["timeout_seconds"]["minimum"] == 1
    assert request_props["timeout_seconds"]["maximum"] == 30
    assert request_props["max_response_bytes"]["default"] == 262144
    assert request_props["max_response_bytes"]["minimum"] == 1
    assert request_props["max_response_bytes"]["maximum"] == 1048576
    assert request_props["follow_redirects"]["default"] is True
    assert "json_body" not in tools["http_get"].input_schema["properties"]
    assert "method" not in tools["http_post"].input_schema["properties"]


def test_schema_validator_rejects_boundary_and_extra_arguments(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    schemas = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    request_validator = Draft202012Validator(schemas["http_request"])
    get_validator = Draft202012Validator(schemas["http_get"])

    bad_request_args: list[dict[str, Any]] = [
        {},
        {"url": "https://example.test", "method": "TRACE"},
        {"url": "https://example.test", "timeout_seconds": 0},
        {"url": "https://example.test", "timeout_seconds": 31},
        {"url": "https://example.test", "max_response_bytes": 0},
        {"url": "https://example.test", "max_response_bytes": 1048577},
        {"url": "https://example.test", "follow_redirects": "yes"},
        {"url": "https://example.test", "extra": 1},
        {"url": 123},
    ]
    for args in bad_request_args:
        assert list(request_validator.iter_errors(args)), args
    assert list(get_validator.iter_errors({"url": "https://example.test", "raw_body": "x"}))
    assert list(get_validator.iter_errors({"url": "https://example.test", "method": "GET"}))


# ---------------------------------------------------------------------------
# connect() / ping() / statelessness
# ---------------------------------------------------------------------------


def test_connect_and_ping_are_connected_without_http_or_state(example: Any) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    result = plugin.connect()
    assert result.status is Status.CONNECTED
    assert plugin.ping() is Status.CONNECTED
    assert storage.values == {}
    assert secrets.values == {}
    assert logs == []
    assert set(vars(plugin)) == {"ctx"}


def test_no_storage_or_account_state_after_tool_calls(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    _install(monkeypatch, example, response=_ok_response())
    assert plugin.invoke_tool("http_get", {"url": "https://example.test"}).ok is True
    assert plugin.invoke_tool("http_post", {"url": "https://example.test"}).ok is True
    assert storage.values == {}
    assert secrets.values == {}
    assert logs == []
    assert set(vars(plugin)) == {"ctx"}


# ---------------------------------------------------------------------------
# Success paths
# ---------------------------------------------------------------------------


def test_http_request_get_json_response_full_result(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    response = FakeResponse(
        200,
        b'{"hello": "world", "n": 2}',
        headers={"Content-Type": "application/json", "X-Test": "yes"},
        url="https://example.test/final",
    )
    http = _install(monkeypatch, example, response=response)
    result = plugin.invoke_tool(
        "http_request", {"url": "https://example.test/api?x=1", "method": "get"}
    )
    assert result.ok is True
    assert result.result is not None
    data = result.result
    assert data["status_code"] == 200
    assert data["ok"] is True
    assert data["url"] == "https://example.test/final"
    assert data["method"] == "GET"
    assert data["content_type"] == "application/json"
    assert data["headers"] == {"Content-Type": "application/json", "X-Test": "yes"}
    assert data["body"] == '{"hello": "world", "n": 2}'
    assert data["truncated"] is False
    assert data["body_bytes"] == len(data["body"].encode("utf-8"))
    assert data["json"] == {"hello": "world", "n": 2}
    assert isinstance(data["elapsed_ms"], (int, float))
    assert data["elapsed_ms"] >= 0
    assert response.closed is True
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://example.test/api?x=1"
    assert call["params"] is None
    assert call["headers"] is None
    assert call["json_body"] is None
    assert call["raw_body"] is None
    assert call["timeout"] == 15.0
    assert call["follow_redirects"] is True
    assert call["stream"] is True


def test_http_request_post_json_body_headers_params_and_flags(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response(status_code=201))
    result = plugin.invoke_tool(
        "http_request",
        {
            "method": "post",
            "url": "https://example.test/items",
            "headers": {"X-Custom": "value", "Content-Type": "application/json"},
            "params": {"q": "a b", "page": 2, "flag": True, "tags": ["x", "y"]},
            "json_body": {"name": "widget", "nested": [1, 2, {"a": False}]},
            "timeout_seconds": 5.5,
            "max_response_bytes": 1024,
            "follow_redirects": False,
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://example.test/items"
    assert call["headers"] == {
        "X-Custom": "value",
        "Content-Type": "application/json",
    }
    assert call["params"] == {
        "q": "a b",
        "page": 2,
        "flag": True,
        "tags": ["x", "y"],
    }
    assert call["json_body"] == {"name": "widget", "nested": [1, 2, {"a": False}]}
    assert call["raw_body"] is None
    assert call["timeout"] == 5.5
    assert call["follow_redirects"] is False
    assert call["stream"] is True
    assert result.result is not None
    assert result.result["status_code"] == 201


def test_http_request_raw_body_forwarded(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    result = plugin.invoke_tool(
        "http_request",
        {
            "method": "PUT",
            "url": "https://example.test/raw",
            "raw_body": "line1\nline2",
            "headers": {"Content-Type": "text/plain"},
        },
    )
    assert result.ok is True
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["raw_body"] == "line1\nline2"
    assert call["json_body"] is None


def test_http_request_method_defaults_to_get_and_supports_all_methods(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    result = plugin.invoke_tool("http_request", {"url": "https://example.test"})
    assert result.result is not None
    assert result.result["method"] == "GET"
    assert http.calls[0]["method"] == "GET"

    for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        result = plugin.invoke_tool(
            "http_request",
            {"url": "https://example.test", "method": method.lower()},
        )
        assert result.ok is True
        assert result.result is not None
        assert result.result["method"] == method


def test_http_get_is_get_only_and_forwards_options(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    response = _ok_response(body="plain text", headers={"Content-Type": "text/plain"})
    http = _install(monkeypatch, example, response=response)
    result = plugin.invoke_tool(
        "http_get",
        {
            "url": "https://example.test/search",
            "headers": {"Accept": "text/plain"},
            "params": {"q": "hello"},
            "timeout_seconds": 4,
            "max_response_bytes": 100,
            "follow_redirects": False,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert "json" not in result.result
    assert result.result["body"] == "plain text"
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://example.test/search"
    assert call["headers"] == {"Accept": "text/plain"}
    assert call["params"] == {"q": "hello"}
    assert call["json_body"] is None
    assert call["raw_body"] is None
    assert call["timeout"] == 4.0
    assert call["follow_redirects"] is False


def test_http_post_json_body_success(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            b'{"id": 7}',
            headers={"Content-Type": "application/json; charset=utf-8"},
            url="https://example.test/created",
        ),
    )
    result = plugin.invoke_tool(
        "http_post",
        {"url": "https://example.test/items", "json_body": {"name": "x"}},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["method"] == "POST"
    assert result.result["json"] == {"id": 7}
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["json_body"] == {"name": "x"}
    assert call["raw_body"] is None
    assert call["timeout"] == 15.0


def test_http_post_raw_body_success(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response(status_code=202))
    result = plugin.invoke_tool(
        "http_post",
        {"url": "https://example.test/raw", "raw_body": "abc"},
    )
    assert result.ok is True
    assert http.calls[0]["raw_body"] == "abc"
    assert http.calls[0]["json_body"] is None


def test_empty_204_and_head_responses(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, response=FakeResponse(204, b""))
    result = plugin.invoke_tool(
        "http_request", {"url": "https://example.test/empty", "method": "DELETE"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["status_code"] == 204
    assert result.result["body"] == ""
    assert result.result["body_bytes"] == 0
    assert result.result["truncated"] is False
    assert "json" not in result.result

    _install(monkeypatch, example, response=FakeResponse(200, b""))
    head = plugin.invoke_tool(
        "http_request", {"url": "https://example.test/head", "method": "HEAD"}
    )
    assert head.ok is True
    assert head.result is not None
    assert head.result["method"] == "HEAD"
    assert head.result["body"] == ""
    assert head.result["body_bytes"] == 0


def test_non_json_and_invalid_json_bodies(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            b"\xff\xfe binary",
            headers={"Content-Type": "application/octet-stream"},
        ),
    )
    binary = plugin.invoke_tool("http_get", {"url": "https://example.test/bin"})
    assert binary.ok is True
    assert binary.result is not None
    assert "\ufffd" in binary.result["body"]
    assert "json" not in binary.result

    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            b"{not valid json",
            headers={"Content-Type": "application/json"},
        ),
    )
    invalid = plugin.invoke_tool("http_get", {"url": "https://example.test/badjson"})
    assert invalid.ok is True
    assert invalid.result is not None
    assert invalid.result["body"] == "{not valid json"
    assert "json" not in invalid.result


def test_json_field_requires_content_type_and_finite_values(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, b'{"a": 1}', headers={"Content-Type": "text/plain"}
        ),
    )
    no_type = plugin.invoke_tool("http_get", {"url": "https://example.test"})
    assert no_type.result is not None
    assert "json" not in no_type.result

    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200, b'{"a": NaN}', headers={"Content-Type": "application/json"}
        ),
    )
    nan_json = plugin.invoke_tool("http_get", {"url": "https://example.test"})
    assert nan_json.result is not None
    assert "json" not in nan_json.result


def test_large_response_is_truncated_and_not_json_parsed(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    payload = b"0123456789" * 100
    response = FakeResponse(
        200,
        payload,
        headers={"Content-Type": "application/json"},
    )
    http = _install(monkeypatch, example, response=response)
    result = plugin.invoke_tool(
        "http_get",
        {"url": "https://example.test/big", "max_response_bytes": 25},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["truncated"] is True
    assert result.result["body"] == "0123456789" * 2 + "01234"
    assert result.result["body_bytes"] == 25
    assert "json" not in result.result
    assert response.closed is True
    # The bounded reader stops after at most limit + 1 bytes are observed.
    assert response.yielded <= 25 + 1 + 8192
    assert http.calls[0]["url"] == "https://example.test/big"


def test_truncated_valid_json_is_not_parsed(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            b'{"a": 1}',
            headers={"Content-Type": "application/json"},
        ),
    )
    result = plugin.invoke_tool(
        "http_get",
        {"url": "https://example.test", "max_response_bytes": 3},
    )
    assert result.result is not None
    assert result.result["truncated"] is True
    assert result.result["body"] == '{"a'
    assert "json" not in result.result


@pytest.mark.parametrize("status_code", [400, 401, 404, 429, 500, 503])
def test_http_error_statuses_are_successful_results_with_ok_false(
    example: Any, monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            status_code,
            b'{"error": "upstream"}',
            headers={"Content-Type": "application/json"},
            url="https://example.test/error",
        ),
    )
    result = plugin.invoke_tool("http_get", {"url": "https://example.test/error"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["status_code"] == status_code
    assert result.result["ok"] is False
    assert result.result["body"] == '{"error": "upstream"}'
    assert result.result["json"] == {"error": "upstream"}


def test_response_headers_are_filtered_and_sanitized(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    headers = {
        "Content-Type": "text/plain",
        "X-Keep": "ok",
        "Set-Cookie": "session=secret",
        "Set-Cookie2": "legacy=secret",
        "Authorization": SECRET,
        "Cookie": "a=b",
        "Connection": "keep-alive",
        "Transfer-Encoding": "chunked",
        "WWW-Authenticate": "Basic realm=x",
        "X-Bad-Name": "ignored",
        "X-Control": "bad\r\nvalue",
        "Bad Header": "skip",
    }
    _install(monkeypatch, example, response=FakeResponse(200, b"ok", headers=headers))
    result = plugin.invoke_tool("http_get", {"url": "https://example.test"})
    assert result.ok is True
    assert result.result is not None
    out = result.result["headers"]
    assert out["X-Keep"] == "ok"
    assert out["Content-Type"] == "text/plain"
    assert out["X-Control"] == "bad  value"
    for excluded in (
        "Set-Cookie",
        "Set-Cookie2",
        "Authorization",
        "Cookie",
        "Connection",
        "Transfer-Encoding",
        "WWW-Authenticate",
    ):
        assert excluded not in out
    assert "Bad Header" not in out
    assert "secret" not in json.dumps(result.result)


def test_response_headers_are_bounded(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    huge_value = "v" * 100_000
    many = {f"X-H{index}": "x" * 1000 for index in range(300)}
    headers = {"Content-Type": "text/plain", "X-Huge": huge_value, **many}
    _install(monkeypatch, example, response=FakeResponse(200, b"ok", headers=headers))
    result = plugin.invoke_tool("http_get", {"url": "https://example.test"})
    assert result.ok is True
    assert result.result is not None
    out = result.result["headers"]
    assert len(out) <= example.MAX_RESPONSE_HEADERS
    assert len(out["X-Huge"]) == example.MAX_RESPONSE_HEADER_VALUE_CHARS
    total = sum(len(key) + len(value) for key, value in out.items())
    assert total <= example.MAX_RESPONSE_HEADERS_BYTES


def test_final_url_is_sanitized_and_strips_userinfo(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(
        monkeypatch,
        example,
        response=FakeResponse(
            200,
            b"ok",
            headers={"Content-Type": "text/plain"},
            url="https://user:password@example.test/final\r\n",
        ),
    )
    result = plugin.invoke_tool("http_get", {"url": "https://example.test/start"})
    assert result.result is not None
    assert result.result["url"] == "https://example.test/final"
    assert "password" not in json.dumps(result.result)

    _install(
        monkeypatch,
        example,
        response=FakeResponse(200, b"ok", headers={"Content-Type": "text/plain"}),
    )
    fallback = plugin.invoke_tool("http_get", {"url": "https://example.test/start"})
    assert fallback.result is not None
    assert fallback.result["url"] == "https://example.test/start"


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "code", "retryable"),
    [
        (requests.Timeout("slow"), "upstream_unavailable", True),
        (requests.ConnectionError("down"), "upstream_unavailable", True),
        (requests.RequestException("boom"), "upstream_unavailable", True),
        (requests.exceptions.SSLError("bad cert"), "upstream_error", False),
        (requests.TooManyRedirects("loop"), "upstream_error", False),
        (requests.exceptions.InvalidURL("bad"), "invalid_arguments", False),
    ],
)
def test_transport_error_mapping_is_safe(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    exc: BaseException,
    code: str,
    retryable: bool,
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=exc)
    result = plugin.invoke_tool(
        "http_post",
        {
            "url": "https://example.test/fail",
            "headers": {"Authorization": SECRET},
            "json_body": {"secret": BODY_SECRET},
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable
    message = result.error.message
    assert SECRET not in message
    assert BODY_SECRET not in message
    assert "example.test" not in message
    assert "Traceback" not in message


def test_read_error_maps_to_retryable_and_closes_response(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    response = FakeResponse(200, b"ok", read_exc=requests.Timeout("read timeout"))
    _install(monkeypatch, example, response=response)
    result = plugin.invoke_tool("http_get", {"url": "https://example.test"})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True
    assert response.closed is True


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


def test_non_dict_arguments_are_invalid(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("http_get", [])
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"


# ---------------------------------------------------------------------------
# Defensive validation: rejected calls make no HTTP request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.test/file",
        "javascript:alert(1)",
        "mailto:user@example.test",
        "/relative/path",
        "example.test/no-scheme",
        "http:///missing-host",
        "https://",
        "http://:80/path",
        "https://exa mple.test",
        "https://example.test/path\r\nX-Injected: 1",
        "https://example.test/path\n",
        "https://example.test/\x00",
        "https://example.test\\path",
        "https://example.test:notaport/",
        "https://example.test:70000/",
        "https://" + "a" * 2050 + ".test/",
        "",
        123,
        None,
    ],
)
def test_invalid_urls_are_rejected_without_network(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_url: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    result = plugin.invoke_tool("http_get", {"url": bad_url})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_method",
    ["TRACE", "CONNECT", "", " GET", "GET\n", "get post", 123, None],
)
def test_bad_methods_are_rejected_without_network(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_method: Any
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    args: dict[str, Any] = {"url": "https://example.test"}
    if bad_method is not None:
        args["method"] = bad_method
    result = plugin.invoke_tool("http_request", args)
    if bad_method is None:
        # Explicit None falls back to the GET default.
        assert result.ok is True
        assert http.calls[0]["method"] == "GET"
    else:
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
        assert http.calls == []


def test_invalid_headers_are_rejected_without_network(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    bad_headers: list[Any] = [
        ["not", "an", "object"],
        "not-an-object",
        {"Bad Name": "x"},
        {"Bad:Name": "x"},
        {"": "x"},
        {"X-Test": "bad\r\nInjected: yes"},
        {"X-Test": "bad\nvalue"},
        {"X-Test": "bad\x00value"},
        {"X-Test": 123},
        {f"X-{index}": "v" for index in range(51)},
        {"X-Big": "v" * (64 * 1024)},
    ]
    for headers in bad_headers:
        result = plugin.invoke_tool(
            "http_get",
            {"url": "https://example.test", "headers": headers},
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
        assert SECRET not in result.error.message
        assert http.calls == []


def test_header_validation_error_does_not_leak_secret(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    result = plugin.invoke_tool(
        "http_get",
        {
            "url": "https://example.test",
            "headers": {"Authorization": SECRET + "\r\nX: 1"},
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert SECRET not in result.error.message
    assert http.calls == []


def test_invalid_params_are_rejected_without_network(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    bad_params: list[Any] = [
        ["a", "b"],
        "a=1",
        {1: "x"},
        {"": "x"},
        {"bad\nkey": "x"},
        {"nested": {"a": 1}},
        {"none": None},
        {"list_nested": [["a"]]},
        {"nan": float("nan")},
        {"inf": float("inf")},
        {"too_many": ["x"] * 101},
        {f"k{index}": "v" for index in range(51)},
        {"big": "v" * (64 * 1024)},
    ]
    for params in bad_params:
        result = plugin.invoke_tool(
            "http_get",
            {"url": "https://example.test", "params": params},
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
        assert http.calls == []


def test_body_validation_is_rejected_without_network(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    bad_cases: list[dict[str, Any]] = [
        {"json_body": {"a": 1}, "raw_body": "text"},
        {"raw_body": 123},
        {"raw_body": "x" * (256 * 1024 + 1)},
        {"json_body": {"a": "x" * (256 * 1024 + 1)}},
        {"json_body": {"bad": float("nan")}},
        {"json_body": {"bad": float("inf")}},
        {"json_body": {1, 2, 3}},
    ]
    for extra in bad_cases:
        result = plugin.invoke_tool(
            "http_post",
            {"url": "https://example.test", **extra},
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
        assert SECRET not in result.error.message
        assert BODY_SECRET not in result.error.message
        assert http.calls == []


def test_body_boundary_exactly_max_bytes_is_allowed(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    raw = "x" * (256 * 1024)
    result = plugin.invoke_tool(
        "http_post", {"url": "https://example.test", "raw_body": raw}
    )
    assert result.ok is True
    assert http.calls[0]["raw_body"] == raw


def test_timeout_and_max_response_types_and_clamping(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(
        monkeypatch, example, response=_ok_response(body=b"abcdef")
    )
    bad_values: list[tuple[str, Any]] = [
        ("timeout_seconds", "5"),
        ("timeout_seconds", True),
        ("timeout_seconds", float("nan")),
        ("timeout_seconds", float("inf")),
        ("timeout_seconds", [5]),
        ("max_response_bytes", "10"),
        ("max_response_bytes", True),
        ("max_response_bytes", 10.5),
    ]
    for key, value in bad_values:
        result = plugin.invoke_tool(
            "http_get", {"url": "https://example.test", key: value}
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
        assert http.calls == []
    http.calls.clear()

    cases: list[tuple[dict[str, Any], float, int]] = [
        ({"timeout_seconds": 0}, 1.0, example.DEFAULT_MAX_RESPONSE_BYTES),
        ({"timeout_seconds": -5}, 1.0, example.DEFAULT_MAX_RESPONSE_BYTES),
        ({"timeout_seconds": 999}, 30.0, example.DEFAULT_MAX_RESPONSE_BYTES),
        (
            {"timeout_seconds": 12.5, "max_response_bytes": 0},
            12.5,
            1,
        ),
        (
            {"max_response_bytes": -1},
            example.DEFAULT_TIMEOUT_SECONDS,
            1,
        ),
        (
            {"max_response_bytes": 10**12},
            example.DEFAULT_TIMEOUT_SECONDS,
            example.MAX_RESPONSE_BYTES,
        ),
    ]
    for overrides, expected_timeout, expected_max in cases:
        result = plugin.invoke_tool(
            "http_get", {"url": "https://example.test", **overrides}
        )
        assert result.ok is True
        assert result.result is not None
        call = http.calls[-1]
        assert call["timeout"] == expected_timeout
        assert 0 < call["timeout"] <= 30
        assert expected_max > 0
        assert result.result["body_bytes"] == min(6, expected_max)
        assert result.result["truncated"] is (expected_max < 6)


def test_follow_redirects_must_be_bool(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    result = plugin.invoke_tool(
        "http_get", {"url": "https://example.test", "follow_redirects": "true"}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_unexpected_arguments_are_rejected_without_network(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    cases = [
        ("http_request", {"url": "https://example.test", "extra": 1}),
        ("http_get", {"url": "https://example.test", "raw_body": "x"}),
        ("http_get", {"url": "https://example.test", "method": "POST"}),
        ("http_post", {"url": "https://example.test", "method": "GET"}),
        ("http_post", {"url": "https://example.test", "extra": True}),
    ]
    for tool_name, args in cases:
        result = plugin.invoke_tool(tool_name, args)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
        assert http.calls == []


def test_missing_url_is_rejected_without_network(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    for tool_name in ("http_request", "http_get", "http_post"):
        result = plugin.invoke_tool(tool_name, {})
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
        assert http.calls == []


# ---------------------------------------------------------------------------
# Leakage, helper wiring and finite timeouts
# ---------------------------------------------------------------------------


def test_request_secrets_never_leak_into_results_logs_or_schemas(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, logs = _make_plugin(example)
    response = FakeResponse(
        200,
        b'{"ok": true}',
        headers={"Content-Type": "application/json", "X-Echo": "safe"},
        url="https://example.test/final",
    )
    http = _install(monkeypatch, example, response=response)
    result = plugin.invoke_tool(
        "http_post",
        {
            "url": "https://example.test/api",
            "headers": {"Authorization": SECRET},
            "json_body": {"token": BODY_SECRET},
        },
    )
    assert result.ok is True
    assert result.result is not None
    # The helper did receive the caller's headers/body for the outbound call.
    assert http.calls[0]["headers"] == {"Authorization": SECRET}
    assert http.calls[0]["json_body"] == {"token": BODY_SECRET}
    blob = json.dumps(result.result)
    assert SECRET not in blob
    assert BODY_SECRET not in blob
    assert "Authorization" not in result.result["headers"]
    assert SECRET not in " ".join(message for _, message in logs)
    assert BODY_SECRET not in " ".join(message for _, message in logs)
    assert storage.values == {}
    assert secrets.values == {}

    tools_blob = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert SECRET not in tools_blob
    assert BODY_SECRET not in tools_blob


def test_request_secrets_not_in_failure_messages(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    _install(monkeypatch, example, exc=requests.ConnectionError("down"))
    result = plugin.invoke_tool(
        "http_request",
        {
            "method": "POST",
            "url": "https://example.test/fail",
            "headers": {"Authorization": SECRET},
            "raw_body": BODY_SECRET,
        },
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert SECRET not in result.error.message
    assert BODY_SECRET not in result.error.message


def test_http_helper_wires_requests_with_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[dict[str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> str:
        captured.append({"method": method, "url": url, **kwargs})
        return "response"

    monkeypatch.setattr(example.requests, "request", fake_request)
    default_timeout = inspect.signature(example._http_request).parameters["timeout"].default
    assert isinstance(default_timeout, (int, float))
    assert math.isfinite(default_timeout)
    assert 0 < default_timeout <= example.MAX_TIMEOUT_SECONDS

    assert (
        example._http_request(
            "POST",
            "https://example.test",
            headers={"X-A": "b"},
            params={"q": "1"},
            json_body={"a": 1},
            timeout=5.0,
            follow_redirects=False,
        )
        == "response"
    )
    call = captured[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://example.test"
    assert call["headers"] == {"X-A": "b"}
    assert call["params"] == {"q": "1"}
    assert call["json"] == {"a": 1}
    assert call["data"] is None
    assert call["timeout"] == 5.0
    assert call["allow_redirects"] is False
    assert call["stream"] is True

    # The helper clamps out-of-range and non-finite timeouts defensively.
    example._http_request("GET", "https://example.test", timeout=999)
    assert captured[-1]["timeout"] == example.MAX_TIMEOUT_SECONDS
    example._http_request("GET", "https://example.test", timeout=0)
    assert captured[-1]["timeout"] == example.MIN_TIMEOUT_SECONDS
    example._http_request("GET", "https://example.test", timeout=float("inf"))
    assert captured[-1]["timeout"] == example.MAX_TIMEOUT_SECONDS


def test_all_invoke_paths_use_finite_timeouts(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = _install(monkeypatch, example, response=_ok_response())
    plugin.invoke_tool("http_request", {"url": "https://example.test"})
    plugin.invoke_tool("http_get", {"url": "https://example.test"})
    plugin.invoke_tool("http_post", {"url": "https://example.test", "raw_body": "x"})
    assert len(http.calls) == 3
    for call in http.calls:
        assert isinstance(call["timeout"], (int, float))
        assert math.isfinite(call["timeout"])
        assert 0 < call["timeout"] <= example.MAX_TIMEOUT_SECONDS
