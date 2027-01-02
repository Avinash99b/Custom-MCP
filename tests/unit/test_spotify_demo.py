"""Unit tests for the ``spotify`` connector plugin.

The plugin module is imported directly from ``plugin_examples/spotify``. OAuth
sign-in/exchange tests use the loopback ``MockOAuthProvider``; every Web API
tool test monkeypatches the single module-level ``_http_request`` helper and
asserts on the recorded calls. No external network is used.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import re
import sys
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import pytest
import requests
from jsonschema import Draft202012Validator

from mcp_plugin_sdk import AuthMode, PluginContext, Status
from tests.oauth_provider import MockOAuthProvider

EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "plugin_examples" / "spotify"
PLUGIN_PATH = EXAMPLE_DIR / "plugin.py"
MANIFEST_PATH = EXAMPLE_DIR / "manifest.json"
README_PATH = EXAMPLE_DIR / "README.md"

CALLBACK_URL = "https://mcp.example.com/mcp/spotify/oauth/callback"
AUTHORIZE_URL_ENV = "CUSTOM_MCP_SPOTIFY_AUTHORIZE_URL"
TOKEN_URL_ENV = "CUSTOM_MCP_SPOTIFY_TOKEN_URL"
API_BASE_URL_ENV = "CUSTOM_MCP_SPOTIFY_BASE_URL"

API_BASE = "https://api.test/v1"

TRACK_ID = "4uLU6hMCjMI75M1A2tKUQC"
ARTIST_ID = "0OdUWJ0sBjDrqHygGUXeCF"
ALBUM_ID = "1DFixLWuPkv3KT3TnV35m3"
PLAYLIST_ID = "37i9dQZF1DXcBWIGoYBM5M"
TRACK_URI = f"spotify:track:{TRACK_ID}"
PLAYLIST_URI = f"spotify:playlist:{PLAYLIST_ID}"

EXPECTED_TOOLS = [
    "whoami",
    "search",
    "get_track",
    "get_artist",
    "get_album",
    "list_artist_top_tracks",
    "list_playlists",
    "get_playlist",
    "list_playlist_items",
    "create_playlist",
    "add_playlist_items",
    "remove_playlist_items",
    "list_saved_tracks",
    "save_tracks",
    "remove_saved_tracks",
    "list_recently_played",
    "get_playback_state",
    "list_devices",
    "play",
    "pause",
    "skip_next",
    "skip_previous",
    "set_volume",
    "set_shuffle",
    "set_repeat",
    "seek",
    "transfer_playback",
]

SIDE_EFFECT_TOOLS = [
    "create_playlist",
    "add_playlist_items",
    "remove_playlist_items",
    "save_tracks",
    "remove_saved_tracks",
    "play",
    "pause",
    "skip_next",
    "skip_previous",
    "set_volume",
    "set_shuffle",
    "set_repeat",
    "seek",
    "transfer_playback",
]

PLAYBACK_TOOLS = [
    "play",
    "pause",
    "skip_next",
    "skip_previous",
    "set_volume",
    "set_shuffle",
    "set_repeat",
    "seek",
    "transfer_playback",
]

DESTRUCTIVE_TOOLS = ["remove_playlist_items", "remove_saved_tracks"]

# Minimal valid arguments for every tool, used to exercise shared failure paths.
TOOL_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("whoami", {}),
    ("search", {"q": "daft punk"}),
    ("get_track", {"id": TRACK_ID}),
    ("get_artist", {"id": ARTIST_ID}),
    ("get_album", {"id": ALBUM_ID}),
    ("list_artist_top_tracks", {"id": ARTIST_ID}),
    ("list_playlists", {}),
    ("get_playlist", {"id": PLAYLIST_ID}),
    ("list_playlist_items", {"id": PLAYLIST_ID}),
    ("create_playlist", {"name": "Mix"}),
    ("add_playlist_items", {"id": PLAYLIST_ID, "uris": [TRACK_URI]}),
    ("remove_playlist_items", {"id": PLAYLIST_ID, "uris": [TRACK_URI]}),
    ("list_saved_tracks", {}),
    ("save_tracks", {"ids": [TRACK_ID]}),
    ("remove_saved_tracks", {"ids": [TRACK_ID]}),
    ("list_recently_played", {}),
    ("get_playback_state", {}),
    ("list_devices", {}),
    ("play", {}),
    ("pause", {}),
    ("skip_next", {}),
    ("skip_previous", {}),
    ("set_volume", {"volume_percent": 50}),
    ("set_shuffle", {"state": True}),
    ("set_repeat", {"state": "context"}),
    ("seek", {"position_ms": 1000}),
    ("transfer_playback", {"device_ids": ["device-1"]}),
]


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
        self,
        status_code: int,
        payload: Any = None,
        *,
        json_raises: bool = False,
        content: bytes | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_raises = json_raises
        self.content = content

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
        timeout: float = 20.0,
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
        "spotify_plugin_under_test", PLUGIN_PATH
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


@pytest.fixture
def mock_oauth_provider() -> Iterator[MockOAuthProvider]:
    with MockOAuthProvider() as provider:
        yield provider


def _make_plugin(
    module: Any,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    storage = MemoryStorage()
    secrets = MemoryStorage()
    if client_id is not None:
        secrets.set("core.oauth_client_id", client_id)
    if client_secret is not None:
        secrets.set("core.oauth_client_secret", client_secret)
    logs: list[tuple[str, str]] = []
    ctx = PluginContext(
        slug="spotify",
        storage=storage,
        secrets=secrets,
        log=lambda level, message: logs.append((level, message)),
        callback_url=CALLBACK_URL,
    )
    return module.SpotifyPlugin(ctx), storage, secrets, logs


def _connected_plugin(
    module: Any, token: str = "access-1"
) -> tuple[Any, MemoryStorage, MemoryStorage, list[tuple[str, str]]]:
    plugin, storage, secrets, logs = _make_plugin(module, client_id="client-1")
    secrets.set("spotify_access_token", token)
    secrets.set("spotify_expires_at", time.time() + 3600)
    return plugin, storage, secrets, logs


def _point_at_provider(
    monkeypatch: pytest.MonkeyPatch, provider: MockOAuthProvider
) -> None:
    monkeypatch.setenv(AUTHORIZE_URL_ENV, f"{provider.base_url}/authorize")
    monkeypatch.setenv(TOKEN_URL_ENV, f"{provider.base_url}/token")


def _redirect_params(response: requests.Response) -> dict[str, str]:
    parsed = urlsplit(response.headers["Location"])
    return {key: value[0] for key, value in parse_qs(parsed.query).items()}


def _exchange(
    plugin: Any, state: str = "state-abc"
) -> tuple[Any, dict[str, str]]:
    url = plugin.get_oauth_sign_in_url(state)
    response = requests.get(url, allow_redirects=False, timeout=5)
    params = _redirect_params(response)
    return plugin.on_oauth_result(params["code"], params["state"]), params


def _expected_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _track_payload() -> dict[str, Any]:
    return {
        "id": TRACK_ID,
        "name": "One More Time",
        "uri": TRACK_URI,
        "duration_ms": 320000,
        "popularity": 80,
        "explicit": False,
        "preview_url": "https://preview.test/track",
        "external_urls": {"spotify": "https://open.spotify.com/track/x"},
        "artists": [{"id": ARTIST_ID, "name": "Daft Punk"}],
        "album": {
            "id": ALBUM_ID,
            "name": "Discovery",
            "release_date": "2001-03-12",
            "images": [{"url": "https://img.test/album.jpg"}],
        },
        "images": [{"url": "https://img.test/track.jpg"}],
    }


# ---------------------------------------------------------------------------
# Manifest, load, tool surface, packaging
# ---------------------------------------------------------------------------


def test_manifest_is_valid_json_with_oauth_mode() -> None:
    parsed = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert parsed["name"] == "spotify"
    assert parsed["display_name"] == "Spotify"
    assert parsed["entry"] == "plugin:SpotifyPlugin"
    assert parsed["auth_modes"] == ["oauth"]
    assert parsed["min_core_version"] == "0.1.0"


def test_manifest_passes_production_validator() -> None:
    from custom_mcp.plugins.manifest import parse_manifest

    manifest = parse_manifest(MANIFEST_PATH.read_bytes())
    assert manifest.name == "spotify"
    assert manifest.entry_class == "SpotifyPlugin"
    assert [mode.value for mode in manifest.auth_modes] == ["oauth"]


def test_auth_methods_is_oauth_only(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.auth_methods() == [AuthMode.OAUTH]


def test_tool_set_names_and_schemas(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = plugin.list_tools()
    assert [tool.name for tool in tools] == EXPECTED_TOOLS
    assert len({tool.name for tool in tools}) == 27
    second = {tool.name: tool.input_schema for tool in plugin.list_tools()}
    for tool in tools:
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tool.name)
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert schema is not second[tool.name]
        Draft202012Validator.check_schema(schema)


def test_tool_listing_is_credential_agnostic_and_fast(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert len(plugin.list_tools()) == 27
    # Listing must not depend on tokens or perform network calls.
    assert plugin.list_tools()[0].name == "whoami"


def test_side_effect_and_destructive_descriptions(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool for tool in plugin.list_tools()}
    for name in SIDE_EFFECT_TOOLS:
        assert "side-effect" in tools[name].description.lower(), name
    for name in DESTRUCTIVE_TOOLS:
        assert "DESTRUCTIVE" in tools[name].description.upper(), name
    for name in PLAYBACK_TOOLS:
        text = tools[name].description.lower()
        assert "premium" in text, name
        assert "active" in text and "device" in text, name


def test_package_validates_with_no_lint_warnings() -> None:
    from custom_mcp.plugins.packaging import validate_package

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(MANIFEST_PATH, "manifest.json")
        archive.write(PLUGIN_PATH, "plugin.py")
        archive.write(README_PATH, "README.md")
    validated = validate_package(buffer.getvalue(), max_size_bytes=20 * 1024 * 1024)
    assert validated.manifest.name == "spotify"
    assert validated.manifest.entry_class == "SpotifyPlugin"
    assert validated.warnings == ()


# ---------------------------------------------------------------------------
# Endpoints and environment overrides
# ---------------------------------------------------------------------------


def test_default_endpoints_and_env_overrides(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(API_BASE_URL_ENV, raising=False)
    assert example._authorize_url() == "https://accounts.spotify.com/authorize"
    assert example._token_url() == "https://accounts.spotify.com/api/token"
    assert example._api_base_url() == "https://api.spotify.com/v1"

    monkeypatch.setenv(AUTHORIZE_URL_ENV, "https://auth.test/authorize")
    monkeypatch.setenv(TOKEN_URL_ENV, "https://token.test/token")
    monkeypatch.setenv(API_BASE_URL_ENV, "https://api-override.test/v1/")
    assert example._authorize_url() == "https://auth.test/authorize"
    assert example._token_url() == "https://token.test/token"
    assert example._api_base_url() == "https://api-override.test/v1"


# ---------------------------------------------------------------------------
# OAuth flow: authorize URL and PKCE
# ---------------------------------------------------------------------------


def test_sign_in_url_shape_pkce_scopes_and_ttl(
    example: Any, mock_oauth_provider: MockOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    plugin, storage, secrets, _ = _make_plugin(
        example, client_id=mock_oauth_provider.client_id, client_secret="top-secret"
    )
    url = plugin.get_oauth_sign_in_url("state-1")
    parsed = urlsplit(url)
    query = {key: value[0] for key, value in parse_qs(parsed.query).items()}
    assert parsed.scheme == "http"
    assert parsed.path == "/authorize"
    assert query["response_type"] == "code"
    assert query["client_id"] == mock_oauth_provider.client_id
    assert query["redirect_uri"] == CALLBACK_URL
    assert query["state"] == "state-1"
    assert query["code_challenge_method"] == "S256"
    assert set(query["scope"].split(" ")) == {
        "user-read-private",
        "user-read-email",
        "playlist-read-private",
        "playlist-read-collaborative",
        "playlist-modify-private",
        "playlist-modify-public",
        "user-read-playback-state",
        "user-modify-playback-state",
        "user-read-currently-playing",
        "user-read-recently-played",
        "user-library-read",
        "user-library-modify",
    }
    verifier = storage.get("pkce:state-1")
    assert isinstance(verifier, str) and len(verifier) >= 43
    assert query["code_challenge"] == _expected_challenge(verifier)
    assert storage.ttls["pkce:state-1"] == 600
    assert "top-secret" not in url
    assert verifier not in url
    assert secrets.get("spotify_access_token") is None


def test_sign_in_url_quotes_redirect_uri(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example, client_id="c")
    url = plugin.get_oauth_sign_in_url("state-1")
    assert f"redirect_uri={quote(CALLBACK_URL, safe='')}" in urlsplit(url).query


def test_on_oauth_credentials_hook_records_booleans_only(example: Any) -> None:
    plugin, storage, secrets, _ = _make_plugin(
        example, client_id="client-id-value", client_secret="secret-value"
    )
    plugin.on_oauth_credentials_set("client-id-value", "secret-value")
    hook = storage.get("oauth_credentials_hook")
    assert hook == {"stored": True, "matched": True, "has_secret": True}
    serialized = json.dumps(storage.values)
    assert "client-id-value" not in serialized
    assert "secret-value" not in serialized
    assert secrets.get("core.oauth_client_id") == "client-id-value"


# ---------------------------------------------------------------------------
# OAuth flow: exchange and refresh
# ---------------------------------------------------------------------------


def test_full_authorization_code_exchange_connects(
    example: Any, mock_oauth_provider: MockOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    plugin, storage, secrets, _ = _make_plugin(
        example, client_id=mock_oauth_provider.client_id, client_secret="shh"
    )
    url = plugin.get_oauth_sign_in_url("state-abc")
    verifier = storage.get("pkce:state-abc")
    response = requests.get(url, allow_redirects=False, timeout=5)
    params = _redirect_params(response)
    result = plugin.on_oauth_result(params["code"], params["state"])
    assert result.status is Status.CONNECTED
    assert storage.get("pkce:state-abc") is None
    assert verifier not in json.dumps(storage.values)
    assert secrets.get("spotify_access_token") in mock_oauth_provider.active_access_tokens
    assert (
        secrets.get("spotify_refresh_token")
        in mock_oauth_provider.active_refresh_tokens
    )
    assert secrets.get("spotify_expires_at") > time.time()
    token_request = mock_oauth_provider.requests_for("/token")[0]
    assert token_request.form["grant_type"] == "authorization_code"
    assert token_request.form["client_secret"] == "shh"
    assert token_request.form["redirect_uri"] == CALLBACK_URL
    assert token_request.form["code_verifier"] == verifier
    assert token_request.form["client_id"] == mock_oauth_provider.client_id


def test_exchange_without_client_secret_omits_it(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, storage, secrets, _ = _make_plugin(example, client_id="client-1")
    plugin.get_oauth_sign_in_url("state-1")
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "access_token": "access-new",
                "refresh_token": "refresh-new",
                "expires_in": 3600,
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.on_oauth_result("code-1", "state-1")
    assert result.status is Status.CONNECTED
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == example.DEFAULT_TOKEN_URL
    assert "client_secret" not in call["data"]
    assert call["data"]["grant_type"] == "authorization_code"
    assert call["data"]["code"] == "code-1"
    assert call["data"]["client_id"] == "client-1"
    assert call["data"]["redirect_uri"] == CALLBACK_URL
    assert call["timeout"] == example.TOKEN_TIMEOUT
    assert call["timeout"] > 0
    assert storage.get("pkce:state-1") is None
    assert secrets.get("spotify_access_token") == "access-new"
    assert secrets.get("spotify_refresh_token") == "refresh-new"


def test_exchange_with_client_secret_includes_it(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(
        example, client_id="client-1", client_secret="secret-1"
    )
    plugin.get_oauth_sign_in_url("state-1")
    http = RecordingHttp(
        FakeResponse(
            200,
            {"access_token": "a", "refresh_token": "r", "expires_in": 100},
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    assert plugin.on_oauth_result("code-1", "state-1").status is Status.CONNECTED
    assert http.calls[0]["data"]["client_secret"] == "secret-1"


def test_exchange_missing_verifier_is_auth_expired_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="c")
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    assert plugin.on_oauth_result("code-1", "never-started").status is Status.AUTH_EXPIRED
    assert http.calls == []
    assert secrets.get("spotify_access_token") is None


@pytest.mark.parametrize("status_code", [400, 401, 403])
def test_exchange_auth_rejections_are_auth_expired(
    example: Any, monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    plugin, storage, secrets, _ = _make_plugin(example, client_id="c")
    plugin.get_oauth_sign_in_url("state-1")
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(FakeResponse(status_code, {"error": "invalid_grant"})),
    )
    assert plugin.on_oauth_result("code-1", "state-1").status is Status.AUTH_EXPIRED
    assert storage.get("pkce:state-1") is None
    assert secrets.get("spotify_access_token") is None


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_exchange_unexpected_status_is_error(
    example: Any, monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    plugin, storage, _, _ = _make_plugin(example, client_id="c")
    plugin.get_oauth_sign_in_url("state-1")
    monkeypatch.setattr(
        example, "_http_request", RecordingHttp(FakeResponse(status_code, {}))
    )
    result = plugin.on_oauth_result("code-1", "state-1")
    assert result.status is Status.ERROR
    assert storage.get("pkce:state-1") is None


def test_exchange_network_and_malformed_are_error(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="c")
    plugin.get_oauth_sign_in_url("state-1")
    monkeypatch.setattr(
        example, "_http_request", RecordingHttp(exc=requests.Timeout("slow"))
    )
    assert plugin.on_oauth_result("code-1", "state-1").status is Status.ERROR

    plugin.get_oauth_sign_in_url("state-2")
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(FakeResponse(200, json_raises=True)),
    )
    assert plugin.on_oauth_result("code-1", "state-2").status is Status.ERROR

    plugin.get_oauth_sign_in_url("state-3")
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(FakeResponse(200, {"refresh_token": "r"})),
    )
    assert plugin.on_oauth_result("code-1", "state-3").status is Status.ERROR
    assert secrets.get("spotify_access_token") is None


def test_refresh_rotation_writes_refresh_before_access(
    example: Any, mock_oauth_provider: MockOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    plugin, _, secrets, _ = _make_plugin(
        example, client_id=mock_oauth_provider.client_id, client_secret="shh"
    )
    _exchange(plugin)
    access_before = secrets.get("spotify_access_token")
    refresh_before = secrets.get("spotify_refresh_token")

    writes: list[str] = []
    original_set = secrets.set

    def recording_set(key: str, value: Any, ttl: int | None = None) -> None:
        writes.append(key)
        original_set(key, value, ttl)

    secrets.set = recording_set  # type: ignore[method-assign]
    assert plugin.refresh() is Status.CONNECTED
    assert writes[:2] == ["spotify_refresh_token", "spotify_access_token"]
    access_after = secrets.get("spotify_access_token")
    refresh_after = secrets.get("spotify_refresh_token")
    assert access_after != access_before
    assert refresh_after != refresh_before
    assert access_after in mock_oauth_provider.active_access_tokens
    assert refresh_before not in mock_oauth_provider.active_refresh_tokens


def test_refresh_keeps_existing_refresh_token_when_omitted(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="client-1")
    secrets.set("spotify_access_token", "old-access")
    secrets.set("spotify_refresh_token", "keep-refresh")
    secrets.set("spotify_expires_at", time.time() - 1)
    http = RecordingHttp(
        FakeResponse(200, {"access_token": "fresh-access", "expires_in": 3600})
    )
    monkeypatch.setattr(example, "_http_request", http)
    assert plugin.refresh() is Status.CONNECTED
    assert secrets.get("spotify_access_token") == "fresh-access"
    assert secrets.get("spotify_refresh_token") == "keep-refresh"
    assert secrets.get("spotify_expires_at") > time.time()
    data = http.calls[0]["data"]
    assert data["grant_type"] == "refresh_token"
    assert data["refresh_token"] == "keep-refresh"
    assert data["client_id"] == "client-1"
    assert "client_secret" not in data
    assert http.calls[0]["timeout"] == example.TOKEN_TIMEOUT


def test_refresh_without_refresh_token_is_auth_expired_without_http(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example, client_id="c")
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    assert plugin.refresh() is Status.AUTH_EXPIRED
    assert http.calls == []


def test_refresh_invalid_grant_clears_dead_tokens(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="client-1")
    secrets.set("spotify_access_token", "old-access")
    secrets.set("spotify_refresh_token", "revoked-refresh")
    secrets.set("spotify_expires_at", time.time() - 1)
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(FakeResponse(400, {"error": "invalid_grant"})),
    )
    assert plugin.refresh() is Status.AUTH_EXPIRED
    assert secrets.get("spotify_access_token") is None
    assert secrets.get("spotify_refresh_token") is None
    assert secrets.get("spotify_expires_at") is None


def test_refresh_client_config_error_preserves_refresh_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="client-1")
    secrets.set("spotify_access_token", "old-access")
    secrets.set("spotify_refresh_token", "refresh-1")
    secrets.set("spotify_expires_at", time.time() - 1)
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(FakeResponse(401, {"error": "invalid_client"})),
    )
    assert plugin.refresh() is Status.ERROR
    assert plugin.connect().status is Status.ERROR
    assert secrets.get("spotify_refresh_token") == "refresh-1"


def test_refresh_transient_failures_preserve_refresh_token(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for fake in (
        RecordingHttp(FakeResponse(503, {"error": "temporarily_unavailable"})),
        RecordingHttp(FakeResponse(429, {"error": "rate_limited"})),
        RecordingHttp(exc=requests.Timeout("slow")),
        RecordingHttp(FakeResponse(200, json_raises=True)),
    ):
        plugin, _, secrets, _ = _make_plugin(example, client_id="client-1")
        secrets.set("spotify_access_token", "old-access")
        secrets.set("spotify_refresh_token", "refresh-1")
        secrets.set("spotify_expires_at", time.time() - 1)
        monkeypatch.setattr(example, "_http_request", fake)
        assert plugin.refresh() is Status.ERROR
        assert secrets.get("spotify_refresh_token") == "refresh-1"
        assert plugin.connect().status is Status.AUTH_EXPIRED
        assert secrets.get("spotify_refresh_token") == "refresh-1"


# ---------------------------------------------------------------------------
# connect() / ping() / disconnect
# ---------------------------------------------------------------------------


def test_connect_matrix(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example, client_id="c")
    assert plugin.connect().status is Status.OAUTH_REQUIRED

    plugin, _, secrets, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    assert plugin.connect().status is Status.CONNECTED
    assert http.calls == []

    plugin, _, secrets, _ = _make_plugin(example, client_id="c")
    secrets.set("spotify_access_token", "old")
    secrets.set("spotify_refresh_token", "refresh-1")
    secrets.set("spotify_expires_at", time.time() - 1)
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(
            FakeResponse(
                200,
                {"access_token": "new", "refresh_token": "r2", "expires_in": 3600},
            )
        ),
    )
    assert plugin.connect().status is Status.CONNECTED

    plugin, _, secrets, _ = _make_plugin(example, client_id="c")
    secrets.set("spotify_access_token", "old")
    secrets.set("spotify_refresh_token", "refresh-1")
    secrets.set("spotify_expires_at", time.time() - 1)
    monkeypatch.setattr(
        example,
        "_http_request",
        RecordingHttp(FakeResponse(400, {"error": "invalid_grant"})),
    )
    assert plugin.connect().status is Status.OAUTH_REQUIRED
    assert secrets.get("spotify_refresh_token") is None

    plugin, _, secrets, _ = _make_plugin(example, client_id="c")
    secrets.set("spotify_access_token", "old")
    secrets.set("spotify_refresh_token", "refresh-1")
    secrets.set("spotify_expires_at", time.time() - 1)
    monkeypatch.setattr(
        example, "_http_request", RecordingHttp(exc=requests.ConnectionError("down"))
    )
    assert plugin.connect().status is Status.AUTH_EXPIRED
    assert secrets.get("spotify_refresh_token") == "refresh-1"


def test_connect_expired_without_refresh_requires_sign_in(example: Any) -> None:
    plugin, _, secrets, _ = _make_plugin(example, client_id="c")
    secrets.set("spotify_access_token", "old")
    secrets.set("spotify_expires_at", time.time() - 1)
    assert plugin.connect().status is Status.OAUTH_REQUIRED


def test_ping_matrix(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _make_plugin(example)
    assert plugin.ping() is Status.NOT_CONNECTED

    plugin, _, secrets, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {"id": "u"}))
    monkeypatch.setattr(example, "_http_request", http)
    assert plugin.ping() is Status.CONNECTED
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == f"{API_BASE}/me"
    assert http.calls[0]["headers"]["Authorization"] == "Bearer access-1"
    assert http.calls[0]["timeout"] == example.PROBE_TIMEOUT == 5.0

    for fake, expected in (
        (RecordingHttp(FakeResponse(401, {})), Status.AUTH_EXPIRED),
        (RecordingHttp(FakeResponse(403, {})), Status.AUTH_EXPIRED),
        (RecordingHttp(FakeResponse(503, {})), Status.ERROR),
        (RecordingHttp(FakeResponse(429, {})), Status.ERROR),
        (RecordingHttp(exc=requests.Timeout("slow")), Status.ERROR),
    ):
        plugin, _, _, _ = _connected_plugin(example)
        monkeypatch.setattr(example, "_http_request", fake)
        assert plugin.ping() is expected

    plugin, _, secrets, _ = _make_plugin(example, client_id="c")
    secrets.set("spotify_access_token", "old")
    secrets.set("spotify_expires_at", time.time() - 1)
    secrets.set("spotify_refresh_token", "refresh-1")
    assert plugin.ping() is Status.AUTH_EXPIRED

    plugin, _, secrets, _ = _make_plugin(example, client_id="c")
    secrets.set("spotify_access_token", "old")
    secrets.set("spotify_expires_at", time.time() - 1)
    assert plugin.ping() is Status.NOT_CONNECTED


def test_on_disconnect_clears_derived_tokens_only(example: Any) -> None:
    plugin, _, secrets, _ = _connected_plugin(example)
    secrets.set("spotify_refresh_token", "refresh-1")
    plugin.on_disconnect()
    assert secrets.get("spotify_access_token") is None
    assert secrets.get("spotify_refresh_token") is None
    assert secrets.get("spotify_expires_at") is None
    assert secrets.get("core.oauth_client_id") == "client-1"


# ---------------------------------------------------------------------------
# Every tool: success cases
# ---------------------------------------------------------------------------


def test_whoami_success_returns_safe_profile(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "id": "user-1",
                "display_name": "Test User",
                "email": "test@example.com",
                "product": "premium",
                "country": "US",
                "followers": {"total": 12},
                "access_token": "must-not-leak",
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("whoami", {})
    assert result.ok is True
    assert result.result == {
        "id": "user-1",
        "display_name": "Test User",
        "email": "test@example.com",
        "product": "premium",
        "country": "US",
        "followers": 12,
    }
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/me"
    assert call["headers"]["Authorization"] == "Bearer access-1"
    assert call["timeout"] == example.API_TIMEOUT == 20.0


def test_search_success_and_clamping(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "tracks": {
                    "total": 1,
                    "items": [_track_payload()],
                },
                "artists": {
                    "total": 1,
                    "items": [{"id": ARTIST_ID, "name": "Daft Punk"}],
                },
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "search",
        {
            "q": "daft punk",
            "type": "track,artist",
            "limit": 1000,
            "offset": 5,
            "market": "us",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["query"] == "daft punk"
    assert result.result["type"] == "track,artist"
    assert result.result["limit"] == 50
    assert result.result["offset"] == 5
    assert result.result["tracks"][0]["id"] == TRACK_ID
    assert result.result["tracks"][0]["artists"] == ["Daft Punk"]
    assert result.result["tracks_total"] == 1
    assert result.result["artists"][0]["id"] == ARTIST_ID
    call = http.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == f"{API_BASE}/search"
    assert call["params"] == {
        "q": "daft punk",
        "type": "track,artist",
        "limit": 50,
        "offset": 5,
        "market": "US",
    }
    assert call["timeout"] == example.API_TIMEOUT


def test_search_defaults_to_track(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {"tracks": {"items": []}}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("search", {"q": "muse"})
    assert result.ok is True
    assert result.result is not None
    assert result.result["tracks"] == []
    assert http.calls[0]["params"]["type"] == "track"
    assert http.calls[0]["params"]["limit"] == 20
    assert "market" not in http.calls[0]["params"]


def test_get_track_success(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, _track_payload()))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("get_track", {"id": TRACK_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["id"] == TRACK_ID
    assert result.result["name"] == "One More Time"
    assert result.result["album"]["name"] == "Discovery"
    assert http.calls[0]["url"] == f"{API_BASE}/tracks/{TRACK_ID}"


def test_get_artist_success(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "id": ARTIST_ID,
                "name": "Daft Punk",
                "genres": ["electro"],
                "followers": {"total": 100},
                "popularity": 90,
                "uri": f"spotify:artist:{ARTIST_ID}",
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("get_artist", {"id": ARTIST_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["id"] == ARTIST_ID
    assert result.result["followers"] == 100
    assert result.result["genres"] == ["electro"]
    assert http.calls[0]["url"] == f"{API_BASE}/artists/{ARTIST_ID}"


def test_get_album_success(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "id": ALBUM_ID,
                "name": "Discovery",
                "album_type": "album",
                "release_date": "2001-03-12",
                "total_tracks": 14,
                "artists": [{"name": "Daft Punk"}],
                "uri": f"spotify:album:{ALBUM_ID}",
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("get_album", {"id": ALBUM_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["id"] == ALBUM_ID
    assert result.result["total_tracks"] == 14
    assert result.result["artists"] == ["Daft Punk"]
    assert http.calls[0]["url"] == f"{API_BASE}/albums/{ALBUM_ID}"


def test_list_artist_top_tracks_success(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {"tracks": [_track_payload()]}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "list_artist_top_tracks", {"id": ARTIST_ID, "market": "GB"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["tracks"][0]["id"] == TRACK_ID
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/artists/{ARTIST_ID}/top-tracks"
    assert call["params"] == {"market": "GB"}


def test_list_playlists_success(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "items": [
                    {
                        "id": PLAYLIST_ID,
                        "name": "Chill",
                        "public": True,
                        "collaborative": False,
                        "owner": {"id": "user-1", "display_name": "User"},
                        "tracks": {"total": 5},
                        "snapshot_id": "snap-1",
                    }
                ],
                "total": 1,
                "limit": 20,
                "offset": 0,
                "next": "https://api.test/v1/me/playlists?offset=20",
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("list_playlists", {"limit": 20, "offset": 0})
    assert result.ok is True
    assert result.result is not None
    assert result.result["playlists"][0]["id"] == PLAYLIST_ID
    assert result.result["total"] == 1
    assert result.result["next"].endswith("offset=20")
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/me/playlists"
    assert call["params"] == {"limit": 20, "offset": 0}


def test_get_playlist_success(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "id": PLAYLIST_ID,
                "name": "Chill",
                "description": "desc",
                "public": False,
                "collaborative": True,
                "owner": {"id": "user-1", "display_name": "User"},
                "tracks": {"total": 3},
                "snapshot_id": "snap-1",
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "get_playlist", {"id": PLAYLIST_ID, "market": "FR"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["id"] == PLAYLIST_ID
    assert result.result["owner"]["id"] == "user-1"
    assert result.result["tracks_total"] == 3
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/playlists/{PLAYLIST_ID}"
    assert call["params"] == {"market": "FR"}


def test_list_playlist_items_success(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "items": [
                    {
                        "added_at": "2026-01-01T00:00:00Z",
                        "added_by": {"id": "user-1"},
                        "is_local": False,
                        "track": _track_payload(),
                    }
                ],
                "total": 1,
                "limit": 50,
                "offset": 0,
                "next": "https://api.test/v1/playlists/next",
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("list_playlist_items", {"id": PLAYLIST_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"][0]["track"]["id"] == TRACK_ID
    assert result.result["items"][0]["added_by"] == "user-1"
    assert result.result["offset"] == 0
    assert result.result["next"].endswith("/next")
    assert result.result["total"] == 1
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/playlists/{PLAYLIST_ID}/tracks"
    assert call["params"] == {"limit": 50, "offset": 0}


def test_create_playlist_success_fetches_me_then_posts(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        responses=[
            FakeResponse(200, {"id": "user-1"}),
            FakeResponse(
                201,
                {
                    "id": PLAYLIST_ID,
                    "name": "Road Trip",
                    "description": "Songs",
                    "public": False,
                    "collaborative": True,
                    "snapshot_id": "snap-new",
                },
            ),
        ]
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "create_playlist",
        {
            "name": "Road Trip",
            "description": "Songs",
            "public": False,
            "collaborative": True,
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["id"] == PLAYLIST_ID
    assert result.result["snapshot_id"] == "snap-new"
    assert len(http.calls) == 2
    assert http.calls[0]["method"] == "GET"
    assert http.calls[0]["url"] == f"{API_BASE}/me"
    assert http.calls[1]["method"] == "POST"
    assert http.calls[1]["url"] == f"{API_BASE}/users/user-1/playlists"
    assert http.calls[1]["json"] == {
        "name": "Road Trip",
        "public": False,
        "collaborative": True,
        "description": "Songs",
    }


def test_add_playlist_items_success(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(201, {"snapshot_id": "snap-2"}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "add_playlist_items",
        {"id": PLAYLIST_ID, "uris": [TRACK_URI], "position": 2},
    )
    assert result.ok is True
    assert result.result == {"snapshot_id": "snap-2"}
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == f"{API_BASE}/playlists/{PLAYLIST_ID}/tracks"
    assert call["json"] == {"uris": [TRACK_URI], "position": 2}


def test_remove_playlist_items_success(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {"snapshot_id": "snap-3"}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "remove_playlist_items",
        {"id": PLAYLIST_ID, "uris": [TRACK_URI], "snapshot_id": "snap-2"},
    )
    assert result.ok is True
    assert result.result == {"snapshot_id": "snap-3"}
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/playlists/{PLAYLIST_ID}/tracks"
    assert call["json"] == {
        "tracks": [{"uri": TRACK_URI}],
        "snapshot_id": "snap-2",
    }


def test_list_saved_tracks_success(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "items": [
                    {
                        "added_at": "2026-01-01T00:00:00Z",
                        "track": _track_payload(),
                    }
                ],
                "total": 1,
                "limit": 20,
                "offset": 0,
                "next": None,
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "list_saved_tracks", {"limit": 20, "offset": 0, "market": "DE"}
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"][0]["track"]["id"] == TRACK_ID
    assert result.result["total"] == 1
    assert result.result["next"] is None
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/me/tracks"
    assert call["params"] == {"limit": 20, "offset": 0, "market": "DE"}


def test_save_tracks_success(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(204, None, json_raises=True))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("save_tracks", {"ids": [TRACK_ID]})
    assert result.ok is True
    assert result.result == {"saved": True, "count": 1}
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_BASE}/me/tracks"
    assert call["json"] == {"ids": [TRACK_ID]}


def test_remove_saved_tracks_success(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(204, None, json_raises=True))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("remove_saved_tracks", {"ids": [TRACK_ID]})
    assert result.ok is True
    assert result.result == {"removed": True, "count": 1}
    call = http.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{API_BASE}/me/tracks"
    assert call["json"] == {"ids": [TRACK_ID]}


def test_list_recently_played_success(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "items": [
                    {
                        "played_at": "2026-01-01T00:00:00Z",
                        "track": _track_payload(),
                    }
                ],
                "next": "https://api.test/v1/me/player/recently-played?before=x",
                "cursors": {"after": "1", "before": "2"},
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "list_recently_played",
        {
            "limit": 10,
            "after": "2026-01-01T00:00:00Z",
            "before": "2026-02-01T00:00:00Z",
        },
    )
    assert result.ok is True
    assert result.result is not None
    assert result.result["items"][0]["track"]["id"] == TRACK_ID
    assert result.result["cursors"] == {"after": "1", "before": "2"}
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/me/player/recently-played"
    assert call["params"] == {
        "limit": 10,
        "after": "2026-01-01T00:00:00Z",
        "before": "2026-02-01T00:00:00Z",
    }


def test_get_playback_state_success_and_204(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "device": {"id": "dev-1", "name": "Speaker", "is_active": True},
                "shuffle_state": False,
                "repeat_state": "off",
                "progress_ms": 1000,
                "is_playing": True,
                "currently_playing_type": "track",
                "item": _track_payload(),
                "context": {"type": "playlist", "uri": PLAYLIST_URI},
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("get_playback_state", {"market": "US"})
    assert result.ok is True
    assert result.result is not None
    playback = result.result["playback"]
    assert playback["is_playing"] is True
    assert playback["device"]["name"] == "Speaker"
    assert playback["item"]["id"] == TRACK_ID
    assert playback["context"]["uri"] == PLAYLIST_URI
    call = http.calls[0]
    assert call["url"] == f"{API_BASE}/me/player"
    assert call["params"] == {"market": "US"}

    http = RecordingHttp(FakeResponse(204, None, json_raises=True))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("get_playback_state", {})
    assert result.ok is True
    assert result.result == {"playback": None}


def test_list_devices_success(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        FakeResponse(
            200,
            {
                "devices": [
                    {
                        "id": "dev-1",
                        "name": "Speaker",
                        "type": "Speaker",
                        "is_active": True,
                        "is_private_session": False,
                        "is_restricted": False,
                        "volume_percent": 55,
                    }
                ]
            },
        )
    )
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("list_devices", {})
    assert result.ok is True
    assert result.result is not None
    assert result.result["devices"][0]["id"] == "dev-1"
    assert result.result["devices"][0]["volume_percent"] == 55
    assert http.calls[0]["url"] == f"{API_BASE}/me/player/devices"


def test_play_success_with_uris_and_offset(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(204, None, json_raises=True))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "play",
        {
            "device_id": "dev-1",
            "uris": [TRACK_URI],
            "offset": {"position": 0},
            "position_ms": 100,
        },
    )
    assert result.ok is True
    assert result.result == {"ok": True}
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == f"{API_BASE}/me/player/play"
    assert call["params"] == {"device_id": "dev-1"}
    assert call["json"] == {
        "uris": [TRACK_URI],
        "offset": {"position": 0},
        "position_ms": 100,
    }


def test_play_success_with_context_and_uri_offset(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(204, None, json_raises=True))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "play", {"context_uri": PLAYLIST_URI, "offset": TRACK_URI}
    )
    assert result.ok is True
    assert http.calls[0]["json"] == {
        "context_uri": PLAYLIST_URI,
        "offset": {"uri": TRACK_URI},
    }


def test_player_control_tools_success_and_204(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases: list[tuple[str, dict[str, Any], str, str, dict[str, Any] | None, Any]] = [
        ("pause", {"device_id": "dev-1"}, "PUT", "/me/player/pause", None, None),
        ("skip_next", {}, "POST", "/me/player/next", None, None),
        (
            "skip_previous",
            {"device_id": "dev-1"},
            "POST",
            "/me/player/previous",
            None,
            None,
        ),
        (
            "set_volume",
            {"volume_percent": 100, "device_id": "dev-1"},
            "PUT",
            "/me/player/volume",
            {"volume_percent": 100, "device_id": "dev-1"},
            None,
        ),
        (
            "set_shuffle",
            {"state": False},
            "PUT",
            "/me/player/shuffle",
            {"state": "false"},
            None,
        ),
        (
            "set_repeat",
            {"state": "track"},
            "PUT",
            "/me/player/repeat",
            {"state": "track"},
            None,
        ),
        (
            "seek",
            {"position_ms": 5000, "device_id": "dev-1"},
            "PUT",
            "/me/player/seek",
            {"position_ms": 5000, "device_id": "dev-1"},
            None,
        ),
        (
            "transfer_playback",
            {"device_ids": ["dev-1"], "play": True},
            "PUT",
            "/me/player",
            None,
            {"device_ids": ["dev-1"], "play": True},
        ),
    ]
    for name, args, method, path, params, body in cases:
        plugin, _, _, _ = _connected_plugin(example)
        http = RecordingHttp(FakeResponse(204, None, json_raises=True))
        monkeypatch.setattr(example, "_http_request", http)
        result = plugin.invoke_tool(name, args)
        assert result.ok is True, name
        assert result.result == {"ok": True}, name
        call = http.calls[0]
        assert call["method"] == method, name
        assert call["url"] == f"{API_BASE}{path}", name
        if params is not None:
            assert call["params"] == params, name
        if body is not None:
            assert call["json"] == body, name


# ---------------------------------------------------------------------------
# Every tool: shared HTTP failure mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("tool_name", "args"), TOOL_CALLS)
@pytest.mark.parametrize(
    ("kind", "expected_code", "retryable"),
    [
        ("401", "auth_expired", False),
        ("403", "auth_expired", False),
        ("404", "not_found", False),
        ("429", "rate_limited", True),
        ("503", "upstream_unavailable", True),
        ("timeout", "upstream_unavailable", True),
        ("malformed", "upstream_unavailable", True),
        ("400", "upstream_error", False),
    ],
)
def test_every_tool_maps_http_failures(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: dict[str, Any],
    kind: str,
    expected_code: str,
    retryable: bool,
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    if kind == "timeout":
        http = RecordingHttp(exc=requests.Timeout("slow"))
    elif kind == "malformed":
        http = RecordingHttp(FakeResponse(200, json_raises=True))
    else:
        http = RecordingHttp(FakeResponse(int(kind), {"error": "secret body"}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is False, tool_name
    assert result.error is not None, tool_name
    assert result.error.code == expected_code, tool_name
    assert result.error.retryable is retryable, tool_name
    assert "secret body" not in result.error.message
    assert http.calls, tool_name


@pytest.mark.parametrize(("tool_name", "args"), TOOL_CALLS)
def test_every_tool_requires_an_access_token_without_http(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _make_plugin(example, client_id="c")
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"
    assert http.calls == []


def test_tool_with_missing_token_returns_auth_expired(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    result = plugin.invoke_tool("list_playlists", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "auth_expired"


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("play", {}),
        ("pause", {}),
        ("skip_next", {"device_id": "dev-1"}),
        ("skip_previous", {}),
        ("set_volume", {"volume_percent": 10}),
        ("set_shuffle", {"state": True}),
        ("set_repeat", {"state": "off"}),
        ("seek", {"position_ms": 0}),
        ("transfer_playback", {"device_ids": ["dev-1"]}),
        ("get_playback_state", {}),
    ],
)
def test_controls_handle_204_no_content(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(204, None, json_raises=True))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is True
    if tool_name == "get_playback_state":
        assert result.result == {"playback": None}
    else:
        assert result.result == {"ok": True}


def test_unknown_tool_returns_not_found(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _make_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("missing", {})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "not_found"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Schema boundaries and defensive input validation (no HTTP)
# ---------------------------------------------------------------------------


def test_schema_boundaries_reject_bad_arguments(example: Any) -> None:
    plugin, _, _, _ = _make_plugin(example)
    tools = {tool.name: tool.input_schema for tool in plugin.list_tools()}

    def invalid(name: str, args: dict[str, Any]) -> None:
        validator = Draft202012Validator(tools[name])
        assert list(validator.iter_errors(args)), (name, args)

    invalid("whoami", {"extra": 1})
    invalid("search", {})
    invalid("search", {"q": 123})
    invalid("search", {"q": "x", "limit": 0})
    invalid("search", {"q": "x", "limit": 51})
    invalid("search", {"q": "x", "offset": -1})
    invalid("search", {"q": "x", "market": "USA"})
    invalid("search", {"q": "x", "extra": True})
    invalid("get_track", {})
    invalid("get_track", {"id": "short"})
    invalid("get_track", {"id": "../" + TRACK_ID})
    invalid("get_track", {"id": TRACK_ID, "extra": 1})
    invalid("list_playlist_items", {"id": PLAYLIST_ID, "limit": 101})
    invalid("create_playlist", {})
    invalid("create_playlist", {"name": "x" * 101})
    invalid("create_playlist", {"name": "x", "description": "d" * 301})
    invalid("create_playlist", {"name": "x", "public": "yes"})
    invalid("add_playlist_items", {"id": PLAYLIST_ID, "uris": []})
    invalid("add_playlist_items", {"id": PLAYLIST_ID, "uris": ["bad"]})
    invalid("add_playlist_items", {"id": PLAYLIST_ID, "uris": [TRACK_URI] * 101})
    invalid("remove_playlist_items", {"uris": [TRACK_URI]})
    invalid("remove_saved_tracks", {"ids": []})
    invalid("save_tracks", {"ids": [TRACK_ID] * 51})
    invalid("list_recently_played", {"after": "x" * 65})
    invalid("play", {"context_uri": "bad"})
    invalid("play", {"uris": ["bad"]})
    invalid("play", {"position_ms": -1})
    invalid("play", {"offset": {"position": -1}})
    invalid("set_volume", {"volume_percent": 101})
    invalid("set_shuffle", {"state": "true"})
    invalid("set_repeat", {"state": "all"})
    invalid("seek", {"position_ms": -1})
    invalid("transfer_playback", {"device_ids": []})
    invalid("transfer_playback", {"device_ids": ["x"] * 51})
    invalid("transfer_playback", {"device_ids": [""]})


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("search", {"q": ""}),
        ("search", {"q": "   "}),
        ("search", {"q": "x" * 501}),
        ("search", {"q": "x", "type": "track,bogus"}),
        ("search", {"q": "x", "type": ","}),
        ("search", {"q": "x", "market": "USA"}),
        ("search", {"q": "x", "limit": "big"}),
        ("search", {"q": "x", "offset": -1}),
        ("get_track", {"id": "short"}),
        ("get_track", {"id": "../" + TRACK_ID}),
        ("get_track", {"id": TRACK_ID + "X"}),
        ("get_artist", {"id": TRACK_ID.replace("4", "/")}),
        ("get_album", {"id": ""}),
        ("list_artist_top_tracks", {"id": ARTIST_ID, "market": "USA"}),
        ("get_playlist", {"id": PLAYLIST_ID, "market": "1A"}),
        ("list_playlist_items", {"id": PLAYLIST_ID, "offset": -2}),
        ("create_playlist", {"name": "   "}),
        ("create_playlist", {"name": "x" * 101}),
        ("create_playlist", {"name": "x", "description": "d" * 301}),
        ("create_playlist", {"name": "x", "public": "yes"}),
        ("create_playlist", {"name": "x", "collaborative": 1}),
        ("add_playlist_items", {"id": PLAYLIST_ID, "uris": []}),
        ("add_playlist_items", {"id": PLAYLIST_ID, "uris": ["not-a-uri"]}),
        ("add_playlist_items", {"id": PLAYLIST_ID, "uris": [TRACK_URI], "position": -1}),
        ("add_playlist_items", {"id": PLAYLIST_ID, "uris": [TRACK_URI] * 101}),
        ("remove_playlist_items", {"id": PLAYLIST_ID, "uris": [TRACK_ID]}),
        ("remove_playlist_items", {"id": PLAYLIST_ID, "uris": [TRACK_URI], "snapshot_id": ""}),
        ("list_saved_tracks", {"offset": -1}),
        ("save_tracks", {"ids": []}),
        ("save_tracks", {"ids": [TRACK_ID] * 51}),
        ("save_tracks", {"ids": ["short"]}),
        ("remove_saved_tracks", {"ids": [TRACK_ID, "../bad"]}),
        ("list_recently_played", {"after": "not-a-date"}),
        ("list_recently_played", {"before": "2026-01-01T00:00:00Z\n"}),
        ("play", {"context_uri": PLAYLIST_URI, "uris": [TRACK_URI]}),
        ("play", {"context_uri": "spotify:album:short"}),
        ("play", {"uris": ["spotify:album:" + ALBUM_ID]}),
        ("play", {"offset": {"position": -1}}),
        ("play", {"offset": {"uri": "bad"}}),
        ("play", {"offset": {"position": 0, "uri": TRACK_URI}}),
        ("play", {"position_ms": -1}),
        ("play", {"device_id": "bad device"}),
        ("pause", {"device_id": ""}),
        ("skip_next", {"device_id": "bad/device"}),
        ("set_volume", {"volume_percent": 101}),
        ("set_volume", {"volume_percent": True}),
        ("set_shuffle", {"state": "true"}),
        ("set_repeat", {"state": "all"}),
        ("seek", {"position_ms": -1}),
        ("transfer_playback", {"device_ids": []}),
        ("transfer_playback", {"device_ids": ["x"] * 51}),
        ("transfer_playback", {"device_ids": [""]}),
        ("transfer_playback", {"device_ids": ["bad\nid"]}),
        ("transfer_playback", {"device_ids": ["dev-1"], "play": "yes"}),
    ],
)
def test_invalid_input_makes_no_http_call(
    example: Any,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: dict[str, Any],
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(tool_name, args)
    assert result.ok is False, (tool_name, args)
    assert result.error is not None
    assert result.error.code == "invalid_arguments", (tool_name, args)
    assert http.calls == [], (tool_name, args)


def test_alias_id_arguments_are_accepted(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        responses=[
            FakeResponse(200, _track_payload()),
            FakeResponse(200, {"id": ARTIST_ID, "name": "A"}),
            FakeResponse(200, {"id": ALBUM_ID, "name": "B"}),
            FakeResponse(200, {"id": PLAYLIST_ID, "name": "P"}),
        ]
    )
    monkeypatch.setattr(example, "_http_request", http)
    assert plugin.invoke_tool("get_track", {"track_id": TRACK_ID}).ok
    assert plugin.invoke_tool("get_artist", {"artist_id": ARTIST_ID}).ok
    assert plugin.invoke_tool("get_album", {"album_id": ALBUM_ID}).ok
    assert plugin.invoke_tool("get_playlist", {"playlist_id": PLAYLIST_ID}).ok


def test_clamping_of_page_limits(example: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(
        responses=[
            FakeResponse(200, {"items": []}),
            FakeResponse(200, {"items": []}),
        ]
    )
    monkeypatch.setattr(example, "_http_request", http)
    assert plugin.invoke_tool(
        "list_playlist_items", {"id": PLAYLIST_ID, "limit": 1000}
    ).ok
    assert http.calls[0]["params"]["limit"] == 100
    assert plugin.invoke_tool("list_saved_tracks", {"limit": 0}).ok
    assert http.calls[1]["params"]["limit"] == 1


@pytest.mark.parametrize(
    "bad_id",
    [
        "../tracks",
        "abc/../../x",
        "abc?fields=name",
        "abc#frag",
        "abc%2F..",
        "a b",
        "a" * 21,
        "a" * 23,
        "",
        "   ",
    ],
)
def test_ids_that_would_reshape_urls_are_rejected(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("get_track", {"id": bad_id})
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


@pytest.mark.parametrize(
    "bad_uri",
    [
        "bad",
        f"spotify:album:{ALBUM_ID}",
        "spotify:track:short",
        "spotify:track:" + "a" * 23,
        f"spotify:track:{TRACK_ID} extra",
        "",
    ],
)
def test_track_uri_validation_rejects_bad_uris(
    example: Any, monkeypatch: pytest.MonkeyPatch, bad_uri: str
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    for tool_name, args in (
        ("add_playlist_items", {"id": PLAYLIST_ID, "uris": [bad_uri]}),
        ("remove_playlist_items", {"id": PLAYLIST_ID, "uris": [bad_uri]}),
        ("play", {"uris": [bad_uri]}),
    ):
        result = plugin.invoke_tool(tool_name, args)
        assert result.ok is False
        assert result.error is not None
        assert result.error.code == "invalid_arguments"
    assert http.calls == []


def test_ambiguous_id_arguments_are_rejected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, {}))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool(
        "get_track", {"id": TRACK_ID, "track_id": TRACK_ID}
    )
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "invalid_arguments"
    assert http.calls == []


# ---------------------------------------------------------------------------
# Timeouts, output bounding, secrets, and isolation
# ---------------------------------------------------------------------------


def test_timeouts_are_finite_and_expected(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect

    signature = inspect.signature(example._http_request)
    default_timeout = signature.parameters["timeout"].default
    assert isinstance(default_timeout, float)
    assert default_timeout > 0 and default_timeout == example.API_TIMEOUT
    assert example.API_TIMEOUT == 20.0
    assert example.PROBE_TIMEOUT == 5.0
    assert example.TOKEN_TIMEOUT > 0

    plugin, _, _, _ = _connected_plugin(example)
    http = RecordingHttp(FakeResponse(200, _track_payload()))
    monkeypatch.setattr(example, "_http_request", http)
    plugin.invoke_tool("get_track", {"id": TRACK_ID})
    assert http.calls[0]["timeout"] == example.API_TIMEOUT
    assert http.calls[0]["timeout"] > 0

    http = RecordingHttp(FakeResponse(200, {"id": "u"}))
    monkeypatch.setattr(example, "_http_request", http)
    plugin.ping()
    assert http.calls[0]["timeout"] == example.PROBE_TIMEOUT
    assert http.calls[0]["timeout"] > 0

    plugin, _, _, _ = _make_plugin(example, client_id="c")
    plugin.get_oauth_sign_in_url("state-1")
    http = RecordingHttp(
        FakeResponse(200, {"access_token": "a", "refresh_token": "r", "expires_in": 1})
    )
    monkeypatch.setattr(example, "_http_request", http)
    plugin.on_oauth_result("code-1", "state-1")
    assert http.calls[0]["timeout"] == example.TOKEN_TIMEOUT
    assert http.calls[0]["timeout"] > 0


def test_large_results_are_bounded(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example)
    huge = _track_payload()
    huge["name"] = "x" * 200_000
    http = RecordingHttp(FakeResponse(200, huge))
    monkeypatch.setattr(example, "_http_request", http)
    result = plugin.invoke_tool("get_track", {"id": TRACK_ID})
    assert result.ok is True
    assert result.result is not None
    assert result.result.get("truncated") is True
    serialized = json.dumps(result.result)
    assert len(serialized) <= example.MAX_RESULT_CHARS


def test_no_secret_material_in_results_descriptions_schemas_storage_or_logs(
    example: Any, mock_oauth_provider: MockOAuthProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_at_provider(monkeypatch, mock_oauth_provider)
    client_secret = "CLIENT_SECRET_SENTINEL_123"
    plugin, storage, secrets, logs = _make_plugin(
        example,
        client_id=mock_oauth_provider.client_id,
        client_secret=client_secret,
    )
    plugin.on_oauth_credentials_set(mock_oauth_provider.client_id, client_secret)
    url = plugin.get_oauth_sign_in_url("state-leak")
    verifier = storage.get("pkce:state-leak")
    response = requests.get(url, allow_redirects=False, timeout=5)
    params = _redirect_params(response)
    code = params["code"]
    exchange = plugin.on_oauth_result(code, params["state"])
    assert exchange.status is Status.CONNECTED
    access = secrets.get("spotify_access_token")
    refresh = secrets.get("spotify_refresh_token")
    assert isinstance(access, str) and isinstance(refresh, str)

    plugin_obj, _, _, _ = _connected_plugin(example, token=access)
    http = RecordingHttp(
        responses=[
            FakeResponse(200, {"files": []}),
            FakeResponse(200, _track_payload()),
        ]
    )
    monkeypatch.setattr(example, "_http_request", http)
    results = [
        plugin_obj.invoke_tool("whoami", {}),
        plugin_obj.invoke_tool("get_track", {"id": TRACK_ID}),
        plugin.invoke_tool("get_track", {"id": "bad"}),
    ]
    serialized_results = json.dumps(
        [
            {
                "result": item.result,
                "error": item.error.message if item.error else None,
            }
            for item in results
        ]
    )
    tools = plugin.list_tools()
    serialized_tools = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in tools
        ]
    )
    serialized_data = json.dumps(storage.values)
    serialized_logs = json.dumps(logs)
    for secret in (
        access,
        refresh,
        client_secret,
        mock_oauth_provider.client_id,
        code,
        verifier,
    ):
        assert isinstance(secret, str) and secret
        assert secret not in serialized_results
        assert secret not in serialized_tools
        assert secret not in serialized_data
        assert secret not in serialized_logs
        assert exchange.message is None or secret not in exchange.message
    assert secrets.get("core.oauth_client_id") == mock_oauth_provider.client_id


def test_no_account_state_on_instance_or_module_globals(
    example: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, _, _, _ = _connected_plugin(example, token="token-A")
    assert set(vars(plugin)) == {"ctx"}
    assert not hasattr(example, "_statuses")
    assert "token-A" not in repr(
        {key: value for key, value in vars(example).items() if not key.startswith("__")}
    )

    plugin_two, _, _, _ = _connected_plugin(example, token="token-B")
    http = RecordingHttp(
        responses=[
            FakeResponse(200, {"id": "user-a"}),
            FakeResponse(200, {"id": "user-b"}),
        ]
    )
    monkeypatch.setattr(example, "_http_request", http)
    assert plugin.invoke_tool("whoami", {}).ok
    assert plugin_two.invoke_tool("whoami", {}).ok
    assert http.calls[0]["headers"]["Authorization"] == "Bearer token-A"
    assert http.calls[1]["headers"]["Authorization"] == "Bearer token-B"


def test_oauth_client_id_not_leaked_in_generated_descriptions(example: Any) -> None:
    secret_id = "CLIENT_ID_SENTINEL_456"
    plugin, _, _, _ = _make_plugin(example, client_id=secret_id)
    payload = json.dumps(
        [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in plugin.list_tools()
        ]
    )
    assert secret_id not in payload
    sign_in_url = plugin.get_oauth_sign_in_url("s")
    assert f"client_id={secret_id}" in sign_in_url
    assert "client_secret" not in sign_in_url
