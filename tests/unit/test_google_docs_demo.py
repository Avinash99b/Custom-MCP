"""Unit tests for the ``google-docs`` connector plugin.

The example module is imported directly from ``plugin_examples/google-docs``.
The OAuth sign-in/exchange tests drive it against the real loopback mock
provider in ``tests/oauth_provider.py`` so the plugin's synchronous ``requests``
calls are genuinely exercised; Docs/Drive API tools monkeypatch the single
``_http_request`` helper and assert on the recorded calls.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import pytest
import requests
from jsonschema import Draft202012Validator

from mcp_plugin_sdk import AuthMode, PluginContext, Status
from tests.oauth_provider import MockOAuthProvider

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "google-docs"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"

CALLBACK_URL = "https://mcp.example.com/mcp/google-docs/oauth/callback"
AUTHORIZE_URL_ENV = "CUSTOM_MCP_GOOGLE_DOCS_AUTHORIZE_URL"
TOKEN_URL_ENV = "CUSTOM_MCP_GOOGLE_DOCS_TOKEN_URL"
API_BASE_URL_ENV = "CUSTOM_MCP_GOOGLE_DOCS_API_BASE_URL"
DRIVE_BASE_URL_ENV = "CUSTOM_MCP_GOOGLE_DOCS_DRIVE_BASE_URL"

API_BASE = "https://docs.test"
DRIVE_BASE = "https://drive.test"
DOCS_ROOT = f"{API_BASE}/v1/documents"
DRIVE_FILES_URL = f"{DRIVE_BASE}/drive/v3/files"

DOCUMENTS_SCOPE = "https://www.googleapis.com/auth/documents"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DOC_ID = "1AbC_dEf-123"


class MemoryStorage:
    """Minimal in-memory SDK ``Storage`` that also records TTLs."""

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
    """A monkeypatched ``_http_request`` that records every call."""

    def __init__(
        self,
        response: FakeResponse | None = None,
        exc: BaseException | None = None,
        *,
        responses: list[FakeResponse | BaseException] | None = None,
    ) -> None:
        self.responses: list[FakeResponse | BaseException] = (
            list(responses)
            if responses is not None
            else ([response] if response is not None else [])
        )
        self.exc = exc
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, str] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> FakeResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": params,
                "data": data,
                "json": json,
                "headers": headers,
                "timeout": timeout,
            }
        )
        if self.exc is not None:
            raise self.exc
        assert self.responses, "no fake response queued"
        item = (
            self.responses[0] if len(self.responses) == 1 else self.responses.pop(0)
        )
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture(scope="module")
def example() -> Any:
    """Import the example plugin module directly from its source file."""
    spec = importlib.util.spec_from_file_location(
        "google_docs_plugin_under_test", PLUGIN_PATH
    )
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
    monkeypatch.delenv(AUTHORIZE_URL_ENV, raising=False)
    monkeypatch.delenv(TOKEN_URL_ENV, raising=False)
    monkeypatch.setenv(API_BASE_URL_ENV, API_BASE)
    monkeypatch.setenv(DRIVE_BASE_URL_ENV, DRIVE_BASE)


@pytest.fixture
def mock_oauth_provider() -> Iterator[MockOAuthProvider]:
    """Start a loopback mock provider for the duration of one test."""
    with MockOAuthProvider() as provider:
        yield provider


def _make_plugin(
    module: Any, *, client_id: str | None = None, client_secret: str | None = None
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if client_id is not None:
        secrets.set("core.oauth_client_id", client_id)
    if client_secret is not None:
        secrets.set("core.oauth_client_secret", client_secret)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="google-docs",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url=CALLBACK_URL,
    )
    return module.GoogleDocsPlugin(ctx), storage, secrets, logs


def _connected_plugin(module: Any, token: str = "access-1") -> tuple[Any, MemoryStorage]:
    plugin, _, secrets, _ = _make_plugin(module, client_id="client-1")
    secrets.set("google_docs_access_token", token)
    secrets.set("google_docs_expires_at", time.time() + 3600)
    return plugin, secrets


def _point_at_provider(monkeypatch: pytest.MonkeyPatch, provider: MockOAuthProvider) -> None:
    monkeypatch.setenv(AUTHORIZE_URL_ENV, f"{provider.base_url}/authorize")
    monkeypatch.setenv(TOKEN_URL_ENV, f"{provider.base_url}/token")


def _sign_in(plugin: Any, state: str) -> tuple[str, requests.Response]:
    url = plugin.get_oauth_sign_in_url(state)
    response = requests.get(url, allow_redirects=False, timeout=5)
    return url, response


def _redirect_params(response: requests.Response) -> dict[str, str]:
    parsed = urlsplit(response.headers["Location"])
    return {key: value[0] for key, value in parse_qs(parsed.query).items()}


def _exchange(
    plugin: Any, state: str = "state-abc"
) -> tuple[Any, dict[str, str]]:
    _, response = _sign_in(plugin, state)
    params = _redirect_params(response)
    return plugin.on_oauth_result(params["code"], params["state"]), params


def _expected_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_oauth_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "google-docs"
    assert parsed["display_name"] == "Google Docs"
    assert parsed["entry"] == "plugin:GoogleDocsPlugin"
    assert parsed["auth_modes"] == ["oauth"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "google-docs"
    assert manifest.entry_class == "GoogleDocsPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["oauth"]


# ---------------------------------------------------------------------------
# Auth methods and tool surface
# ---------------------------------------------------------------------------


def test_auth_methods_is_oauth_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.OAUTH]


def test_tool_set_and_schemas(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = plugin.list_tools()
    assert [tool.name for tool in tools] == [
        "whoami",
        "list_documents",
        "get_document",
        "create_document",
        "append_text",
        "insert_text",
        "replace_text",
        "delete_range",
        "batch_update",
    ]
    second = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    for tool in tools:
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert schema is not second[tool.name]
        Draft202012Validator.check_schema(schema)


def test_destructive_descriptions(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in ("delete_range", "batch_update"):
        assert "DESTRUCTIVE" in tools[name].description.upper()


# ---------------------------------------------------------------------------
# connect() / ping()
# ---------------------------------------------------------------------------


def test_connect_without_token_is_oauth_required(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.connect().status is Status.OAUTH_REQUIRED


def test_connect_with_valid_token_is_connected(example: Any) -> None:
    plugin, _ = _connected_plugin(example)
    assert plugin.connect().status is Status.CONNECTED


def test_connect_refreshes_an_expired_access_token(
    example: Any,
    mock_oauth_provider: MockOAuthProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    plugin, _, secrets, _ = _make_plugin(
        example, client_id=mock_oauth_provider.client_id
    )
    exchange, _ = _exchange(plugin)
    assert exchange.status is Status.CONNECTED
    old_access = secrets.get("google_docs_access_token")

    secrets.set("google_docs_expires_at", time.time() - 1)
    result = plugin.connect()

    assert result.status is Status.CONNECTED
    new_access = secrets.get("google_docs_access_token")
    assert new_access != old_access
    assert new_access in mock_oauth_provider.active_access_tokens
    assert secrets.get("google_docs_expires_at") > time.time()


def test_connect_rejected_refresh_requires_sign_in(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="client-1")
    secrets.set("google_docs_access_token", "old-access")
    secrets.set("google_docs_refresh_token", "revoked-refresh")
    secrets.set("google_docs_expires_at", time.time() - 1)
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(FakeResponse(400, {"error": "invalid_grant"})),
    )
    assert plugin.connect().status is Status.OAUTH_REQUIRED
    assert secrets.get("google_docs_access_token") is None
    assert secrets.get("google_docs_refresh_token") is None
    assert secrets.get("google_docs_expires_at") is None


def test_refresh_invalid_client_is_not_treated_as_revoked_grant(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="client-1")
    secrets.set("google_docs_access_token", "old-access")
    secrets.set("google_docs_refresh_token", "refresh-1")
    secrets.set("google_docs_expires_at", time.time() - 1)
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(FakeResponse(401, {"error": "invalid_client"})),
    )
    assert plugin.refresh() is Status.ERROR
    assert plugin.connect().status is Status.ERROR
    assert secrets.get("google_docs_refresh_token") == "refresh-1"


def test_refresh_5xx_is_transient_and_connect_reports_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="client-1")
    secrets.set("google_docs_access_token", "old-access")
    secrets.set("google_docs_refresh_token", "refresh-1")
    secrets.set("google_docs_expires_at", time.time() - 1)
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(FakeResponse(503, {"error": "temporarily_unavailable"})),
    )
    assert plugin.refresh() is Status.ERROR
    assert plugin.connect().status is Status.AUTH_EXPIRED
    assert secrets.get("google_docs_refresh_token") == "refresh-1"


def test_connect_transient_refresh_failure_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="client-1")
    secrets.set("google_docs_access_token", "old-access")
    secrets.set("google_docs_refresh_token", "refresh-1")
    secrets.set("google_docs_expires_at", time.time() - 1)
    monkeypatch.setattr(
        example, "_http_request", RecordingHttp(exc=requests.Timeout("slow"))
    )
    assert plugin.connect().status is Status.AUTH_EXPIRED


def test_ping_states(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.ping() is Status.NOT_CONNECTED
    plugin, secrets = _connected_plugin(example)
    assert plugin.ping() is Status.CONNECTED
    secrets.set("google_docs_expires_at", time.time() - 1)
    assert plugin.ping() is Status.NOT_CONNECTED
    secrets.set("google_docs_refresh_token", "refresh-1")
    assert plugin.ping() is Status.AUTH_EXPIRED


def test_on_disconnect_clears_derived_tokens(example: Any) -> None:
    plugin, secrets = _connected_plugin(example)
    secrets.set("google_docs_refresh_token", "refresh-1")
    plugin.on_disconnect()
    assert secrets.get("google_docs_access_token") is None
    assert secrets.get("google_docs_refresh_token") is None
    assert secrets.get("google_docs_expires_at") is None
    assert secrets.get("core.oauth_client_id") == "client-1"


# ---------------------------------------------------------------------------
# get_oauth_sign_in_url / PKCE
# ---------------------------------------------------------------------------


def test_sign_in_url_shape_and_s256_challenge(
    example: Any, mock_oauth_provider: MockOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    plugin, storage, _, _ = _make_plugin(example, client_id=mock_oauth_provider.client_id)

    url = plugin.get_oauth_sign_in_url("state-1")
    parsed = urlsplit(url)
    query = {key: value[0] for key, value in parse_qs(parsed.query).items()}

    assert parsed.path == "/authorize"
    assert query["response_type"] == "code"
    assert query["client_id"] == mock_oauth_provider.client_id
    assert query["redirect_uri"] == CALLBACK_URL
    assert query["state"] == "state-1"
    assert query["code_challenge_method"] == "S256"
    assert query["access_type"] == "offline"
    assert query["prompt"] == "consent"
    assert query["include_granted_scopes"] == "true"
    assert set(query["scope"].split(" ")) == {DOCUMENTS_SCOPE, DRIVE_READONLY_SCOPE}
    verifier = storage.get("pkce:state-1")
    assert query["code_challenge"] == _expected_challenge(verifier)


def test_sign_in_url_quotes_redirect_uri(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, client_id="c")
    url = plugin.get_oauth_sign_in_url("state-1")
    assert f"redirect_uri={quote(CALLBACK_URL, safe='')}" in urlsplit(url).query


def test_sign_in_url_stores_verifier_with_ttl_600(example: Any) -> None:
    plugin, storage, _, _ = _make_plugin(example, client_id="c")
    plugin.get_oauth_sign_in_url("state-1")
    assert storage.get("pkce:state-1") is not None
    assert storage.ttls["pkce:state-1"] == 600


def test_default_endpoints_are_google(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, client_id="c")
    url = plugin.get_oauth_sign_in_url("state-1")
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    monkeypatch.delenv(API_BASE_URL_ENV, raising=False)
    monkeypatch.delenv(DRIVE_BASE_URL_ENV, raising=False)
    assert example._api_base_url() == "https://docs.googleapis.com"
    assert example._drive_base_url() == "https://www.googleapis.com"


def test_package_validates_with_no_lint_warnings() -> None:
    import io
    import zipfile

    from custom_mcp.plugins.packaging import validate_package

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(MANIFEST_PATH, "manifest.json")
        archive.write(PLUGIN_PATH, "plugin.py")
    validated = validate_package(buffer.getvalue(), max_size_bytes=20 * 1024 * 1024)
    assert validated.manifest.name == "google-docs"
    assert validated.manifest.entry_class == "GoogleDocsPlugin"
    assert validated.warnings == ()


# ---------------------------------------------------------------------------
# on_oauth_result: the full authorization-code exchange
# ---------------------------------------------------------------------------


def test_full_authorization_code_exchange_connects(
    example: Any, mock_oauth_provider: MockOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    plugin, storage, secrets, _ = _make_plugin(
        example, client_id=mock_oauth_provider.client_id, client_secret="shh"
    )
    result, params = _exchange(plugin)
    assert params["state"] == "state-abc"
    assert result.status is Status.CONNECTED
    assert storage.get("pkce:state-abc") is None

    access = secrets.get("google_docs_access_token")
    refresh = secrets.get("google_docs_refresh_token")
    assert access in mock_oauth_provider.active_access_tokens
    assert refresh in mock_oauth_provider.active_refresh_tokens

    token_request = mock_oauth_provider.requests_for("/token")[0]
    assert token_request.form["grant_type"] == "authorization_code"
    assert token_request.form["client_secret"] == "shh"
    assert token_request.form["redirect_uri"] == CALLBACK_URL


def test_exchange_stores_only_nonreserved_secret_keys(
    example: Any, mock_oauth_provider: MockOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    plugin, _, secrets, _ = _make_plugin(example, client_id=mock_oauth_provider.client_id)
    _exchange(plugin)

    derived = set(secrets.list_keys()) - {"core.oauth_client_id"}
    assert derived == {
        "google_docs_access_token",
        "google_docs_refresh_token",
        "google_docs_expires_at",
    }
    assert all(not key.startswith("core.") for key in derived)
    assert secrets.get("google_docs_expires_at") > time.time()


def test_missing_verifier_is_auth_expired(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, client_id="c")
    assert plugin.on_oauth_result("code-1", "never-started").status is Status.AUTH_EXPIRED


def test_exchange_network_failure_is_error(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="c")
    plugin.get_oauth_sign_in_url("state-1")
    monkeypatch.setattr(
        example, "_http_request", RecordingHttp(exc=requests.Timeout("slow"))
    )
    assert plugin.on_oauth_result("code-1", "state-1").status is Status.ERROR
    assert secrets.get("google_docs_access_token") is None


# ---------------------------------------------------------------------------
# refresh(): rotation
# ---------------------------------------------------------------------------


def test_refresh_rotation_writes_refresh_before_access(
    example: Any, mock_oauth_provider: MockOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    plugin, _, secrets, _ = _make_plugin(
        example, client_id=mock_oauth_provider.client_id, client_secret="shh"
    )
    _exchange(plugin)

    access_before = secrets.get("google_docs_access_token")
    refresh_before = secrets.get("google_docs_refresh_token")

    writes: list[str] = []
    original_set = secrets.set

    def recording_set(key: str, value: Any, ttl: int | None = None) -> None:
        writes.append(key)
        original_set(key, value, ttl)

    secrets.set = recording_set  # type: ignore[method-assign]
    assert plugin.refresh() is Status.CONNECTED

    assert writes[:2] == ["google_docs_refresh_token", "google_docs_access_token"]
    access_after = secrets.get("google_docs_access_token")
    refresh_after = secrets.get("google_docs_refresh_token")
    assert access_after != access_before
    assert refresh_after != refresh_before
    assert access_after in mock_oauth_provider.active_access_tokens
    assert refresh_before not in mock_oauth_provider.active_refresh_tokens


def test_refresh_without_refresh_token_is_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, client_id="c")

    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no HTTP call expected without a refresh token")

    monkeypatch.setattr(example, "_http_request", fail)
    assert plugin.refresh() is Status.AUTH_EXPIRED


# ---------------------------------------------------------------------------
# whoami
# ---------------------------------------------------------------------------


def test_whoami_reports_presence_without_token_value(example: Any) -> None:
    plugin, secrets = _connected_plugin(example)
    access = secrets.get("google_docs_access_token")
    result = plugin.invoke_tool("whoami", {})
    assert result.result == {
        "mode": "oauth",
        "connected": True,
        "token_present": True,
        "refreshable": False,
    }
    assert access not in json.dumps(result.result)


# ---------------------------------------------------------------------------
# list_documents
# ---------------------------------------------------------------------------


def test_list_documents_hits_drive_files_endpoint(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "files": [
                    {
                        "id": DOC_ID,
                        "name": "Roadmap",
                        "modifiedTime": "2026-01-01T00:00:00Z",
                        "webViewLink": "https://docs.google.com/document/d/abc/edit",
                        "owners": [{"displayName": "Owner One"}],
                    }
                ],
                "nextPageToken": "next-1",
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)

    result = plugin.invoke_tool("list_documents", {"query": "O'Brien"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["documents"] == [
        {
            "id": DOC_ID,
            "name": "Roadmap",
            "modifiedTime": "2026-01-01T00:00:00Z",
            "webViewLink": "https://docs.google.com/document/d/abc/edit",
            "owners": ["Owner One"],
        }
    ]
    assert result.result["nextPageToken"] == "next-1"

    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == DRIVE_FILES_URL
    assert call["headers"]["Authorization"] == "Bearer access-1"
    assert call["headers"]["Accept"] == "application/json"
    assert call["params"]["pageSize"] == 20
    assert call["params"]["q"] == (
        "mimeType='application/vnd.google-apps.document' and trashed=false "
        "and name contains 'O\\'Brien'"
    )
    assert "owners(displayName)" in call["params"]["fields"]
    assert call["params"]["orderBy"] == "modifiedTime desc"
    assert "pageToken" not in call["params"]


def test_list_documents_clamps_page_size_and_forwards_page_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {"files": []}))
    monkeypatch.setattr(example, "_http_request", http)

    result = plugin.invoke_tool(
        "list_documents", {"pageSize": 10_000, "pageToken": "tok-2"}
    )
    assert result.ok is True
    assert result.result == {"documents": []}
    params = http.calls[0]["params"]
    assert params["pageSize"] == example.MAX_PAGE_SIZE
    assert params["pageToken"] == "tok-2"


# ---------------------------------------------------------------------------
# get_document / create_document
# ---------------------------------------------------------------------------


def test_get_document_returns_body_and_extracted_text(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    document = {
        "documentId": DOC_ID,
        "title": "Spec",
        "revisionId": "rev-7",
        "body": {
            "content": [
                {
                    "paragraph": {
                        "elements": [
                            {"textRun": {"content": "Hello "}},
                            {"textRun": {"content": "world\n"}},
                        ]
                    }
                },
                {
                    "table": {
                        "rows": [
                            {
                                "tableCells": [
                                    {
                                        "content": [
                                            {
                                                "paragraph": {
                                                    "elements": [
                                                        {"textRun": {"content": "Cell"}}
                                                    ]
                                                }
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                },
            ]
        },
    }
    http = RecordingHttp(FakeResponse(200, document))
    monkeypatch.setattr(example, "_http_request", http)

    result = plugin.invoke_tool("get_document", {"documentId": DOC_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["title"] == "Spec"
    assert result.result["revisionId"] == "rev-7"
    assert result.result["text"] == "Hello world\nCell"
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{DOCS_ROOT}/{DOC_ID}"


@pytest.mark.parametrize(
    "document_id",
    [
        "../documents",
        "abc/../../x",
        "abc?fields=title",
        "abc#frag",
        "abc%2F..",
        "a b",
        "a" * 257,
        "",
        "   ",
    ],
)
def test_get_document_rejects_ids_that_would_reshape_the_url(
    example: Any, monkeypatch: pytest.MonkeyPatch, document_id: str
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("get_document", {"documentId": document_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_create_document_posts_title(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {"documentId": DOC_ID, "title": "My Doc", "revisionId": "rev-1"},
        )
    )
    monkeypatch.setattr(example, "_http_request", http)

    result = plugin.invoke_tool("create_document", {"title": "My Doc"})
    assert result.ok is True
    assert result.result == {
        "documentId": DOC_ID,
        "title": "My Doc",
        "revisionId": "rev-1",
    }
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == DOCS_ROOT
    assert call["json"] == {"title": "My Doc"}


def test_create_document_requires_non_blank_title(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("create_document", {"title": "   "})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# append_text / insert_text / replace_text / delete_range / batch_update
# ---------------------------------------------------------------------------


def test_append_text_fetches_document_then_inserts_at_end(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    document = {
        "documentId": DOC_ID,
        "body": {
            "content": [
                {"startIndex": 1, "endIndex": 7, "paragraph": {}},
                {"startIndex": 7, "endIndex": 12, "paragraph": {}},
            ]
        },
    }
    http = RecordingHttp(
        responses=[
            FakeResponse(200, document),
            FakeResponse(200, {"documentId": DOC_ID, "replies": [{}]}),
        ]
    )
    monkeypatch.setattr(example, "_http_request", http)

    result = plugin.invoke_tool(
        "append_text", {"documentId": DOC_ID, "text": "more"}
    )
    assert result.ok is True
    assert result.result == {
        "documentId": DOC_ID,
        "replies": [{}],
        "index": 11,
    }
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == f"{DOCS_ROOT}/{DOC_ID}"
    assert http.calls[1]["method"] == "POST"
    assert http.calls[1]["url"] == f"{DOCS_ROOT}/{DOC_ID}:batchUpdate"
    assert http.calls[1]["json"] == {
        "requests": [{"insertText": {"location": {"index": 11}, "text": "more"}}]
    }


def test_insert_text_posts_batch_update(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {"documentId": DOC_ID, "replies": [{}]}))
    monkeypatch.setattr(example, "_http_request", http)

    result = plugin.invoke_tool(
        "insert_text", {"documentId": DOC_ID, "index": 3, "text": "Hi"}
    )
    assert result.ok is True
    assert result.result == {"documentId": DOC_ID, "replies": [{}], "index": 3}
    assert http.calls[0]["json"] == {
        "requests": [{"insertText": {"location": {"index": 3}, "text": "Hi"}}]
    }


def test_replace_text_posts_replace_all_and_reports_count(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "documentId": DOC_ID,
                "replies": [{"replaceAllText": {"occurrencesChanged": 4}}],
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)

    result = plugin.invoke_tool(
        "replace_text",
        {"documentId": DOC_ID, "search": "old", "replace": "new", "matchCase": False},
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["occurrencesChanged"] == 4
    assert http.calls[0]["json"] == {
        "requests": [
            {
                "replaceAllText": {
                    "containsText": {"text": "old", "matchCase": False},
                    "replaceText": "new",
                }
            }
        ]
    }


def test_replace_text_rejects_non_string_replace(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "replace_text", {"documentId": DOC_ID, "search": "a", "replace": 5}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_delete_range_posts_delete_content_range(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {"documentId": DOC_ID, "replies": [{}]}))
    monkeypatch.setattr(example, "_http_request", http)

    result = plugin.invoke_tool(
        "delete_range", {"documentId": DOC_ID, "startIndex": 1, "endIndex": 5}
    )
    assert result.ok is True
    assert http.calls[0]["json"] == {
        "requests": [
            {
                "deleteContentRange": {
                    "range": {"startIndex": 1, "endIndex": 5}
                }
            }
        ]
    }


def test_delete_range_rejects_inverted_or_bad_indices(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    for start, end in ((5, 5), (6, 3), (0, 3), (1, 1), (True, 4)):
        result = plugin.invoke_tool(
            "delete_range",
            {"documentId": DOC_ID, "startIndex": start, "endIndex": end},
        )
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_batch_update_posts_raw_requests(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {"documentId": DOC_ID, "replies": [{}, {}]}))
    monkeypatch.setattr(example, "_http_request", http)
    requests_payload = [
        {"insertText": {"location": {"index": 1}, "text": "A"}},
        {"updateTextStyle": {"range": {"startIndex": 1, "endIndex": 2}}},
    ]
    result = plugin.invoke_tool(
        "batch_update", {"documentId": DOC_ID, "requests": requests_payload}
    )
    assert result.ok is True
    assert result.result == {"documentId": DOC_ID, "replies": [{}, {}]}
    assert http.calls[0]["json"] == {"requests": requests_payload}


@pytest.mark.parametrize(
    "requests_payload",
    [[], ["not-an-object"], [{}], [{"x": 1}] * 101],
)
def test_batch_update_rejects_bad_requests_without_http(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    requests_payload: list[Any],
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "batch_update", {"documentId": DOC_ID, "requests": requests_payload}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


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
    plugin, _ = _connected_plugin(example)
    monkeypatch.setattr(
        example, "_http_request", RecordingHttp(FakeResponse(status_code))
    )
    result = plugin.invoke_tool("list_documents", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == code
    assert result.error.retryable is retryable


def test_timeout_maps_to_retryable_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    monkeypatch.setattr(
        example, "_http_request", RecordingHttp(exc=requests.Timeout("slow"))
    )
    result = plugin.invoke_tool("list_documents", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"
    assert result.error.retryable is True


def test_invalid_json_maps_to_upstream_unavailable(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    monkeypatch.setattr(
        example, "_http_request", RecordingHttp(FakeResponse(200, json_raises=True))
    )
    result = plugin.invoke_tool("get_document", {"documentId": DOC_ID})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "upstream_unavailable"


def test_tool_without_token_is_auth_expired(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("list_documents", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


def test_unknown_tool_returns_not_found(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"


def test_http_requests_always_have_finite_timeout(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {"files": []}))
    monkeypatch.setattr(example, "_http_request", http)
    plugin.invoke_tool("list_documents", {})
    assert http.calls[0]["timeout"] == example.HTTP_TIMEOUT
    assert http.calls[0]["timeout"] > 0


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_no_token_material_in_results_or_logs(
    example: Any, mock_oauth_provider: MockOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    plugin, _, secrets, logs = _make_plugin(
        example, client_id=mock_oauth_provider.client_id, client_secret="client-secret"
    )
    _exchange(plugin)
    access = secrets.get("google_docs_access_token")
    refresh = secrets.get("google_docs_refresh_token")
    plugin.on_oauth_credentials_set(mock_oauth_provider.client_id, "client-secret")

    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(
            responses=[
                FakeResponse(200, {"files": []}),
                FakeResponse(200, {"documentId": DOC_ID, "title": "T", "text": "x"}),
            ]
        ),
    )
    results = [
        plugin.invoke_tool("whoami", {}),
        plugin.invoke_tool("list_documents", {}),
        plugin.invoke_tool("get_document", {"documentId": DOC_ID}),
    ]
    serialized = json.dumps(
        [
            {"result": r.result, "error": r.error.message if r.error else None}
            for r in results
        ]
    )
    for secret in (access, refresh, "client-secret"):
        assert isinstance(secret, str) and secret
        assert secret not in serialized
        assert secret not in " ".join(message for _, message in logs)

    hook = plugin.ctx.storage.get("oauth_credentials_hook")
    assert hook == {"stored": True, "matched": True, "has_secret": True}
    assert str(plugin.ctx.storage.values).count("client-secret") == 0
