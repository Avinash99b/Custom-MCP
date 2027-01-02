"""Integration tests for the Plugin Examples GitHub scanner API."""

from __future__ import annotations

import json
import zipfile
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import requests
from starlette.applications import Starlette

from custom_mcp import examples as examples_module
from custom_mcp.config import Settings
from custom_mcp.examples import (
    EXAMPLES_STATE_KEY,
    NOT_FOUND_MESSAGE,
    RATE_LIMITED_MESSAGE,
    TREE_TRUNCATED_WARNING,
    UPSTREAM_ERROR_MESSAGE,
    GitHubResponse,
)
from custom_mcp.plugins.manager import PluginExistsError
from custom_mcp.plugins.packaging import InvalidPluginError, PackageTooLargeError
from custom_mcp.storage.state import AsyncStateStore
from tests.helpers import (
    PLUGIN_SOURCE,
    TEST_BASE_URL,
    TEST_DASHBOARD_PASS,
    TEST_SECRET,
    build_plugin_zip,
)

AUTH = {"Authorization": f"Bearer {TEST_SECRET}"}
OWNER = "acme"
REPO = "tools"
BRANCH = "trunk"
REPO_URL = f"https://github.com/{OWNER}/{REPO}"
META_URL = f"https://api.github.com/repos/{OWNER}/{REPO}"
TREE_URL = (
    f"https://api.github.com/repos/{OWNER}/{REPO}/git/trees/"
    f"{BRANCH}?recursive=1"
)


@asynccontextmanager
async def _running(app: Starlette) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=TEST_BASE_URL
        ) as client:
            yield client


@pytest_asyncio.fixture
async def examples_client(app: Starlette) -> AsyncIterator[httpx.AsyncClient]:
    async with _running(app) as client:
        yield client


def _json_response(payload: Any, status: int = 200) -> GitHubResponse:
    return GitHubResponse(
        status_code=status,
        content=json.dumps(payload).encode("utf-8"),
    )


def _text_response(text: str, status: int = 200) -> GitHubResponse:
    return GitHubResponse(status_code=status, content=text.encode("utf-8"))


def _raw_url(slug: str, rel: str = "manifest.json") -> str:
    return (
        f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{BRANCH}/"
        f"plugin_examples/{slug}/{rel}"
    )


def _manifest(
    slug: str,
    *,
    version: str = "1.0.0",
    auth_modes: list[str] | None = None,
    display_name: str | None = None,
    description: str = "",
    entry: str = "plugin:Plugin",
) -> str:
    payload: dict[str, Any] = {
        "name": slug,
        "version": version,
        "entry": entry,
        "auth_modes": auth_modes if auth_modes is not None else ["none"],
        "description": description,
    }
    if display_name is not None:
        payload["display_name"] = display_name
    return json.dumps(payload)


def _install_fake(
    monkeypatch: pytest.MonkeyPatch,
    routes: Mapping[str, GitHubResponse | Exception],
) -> list[str]:
    calls: list[str] = []

    def fake_get(
        url: str, *, max_bytes: int = examples_module.DEFAULT_MAX_RESPONSE_BYTES
    ) -> GitHubResponse:
        calls.append(url)
        result = routes.get(url)
        if result is None:
            return _json_response({"message": "Not Found"}, status=404)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(examples_module, "github_get", fake_get)
    return calls


async def _configure(
    client: httpx.AsyncClient, url: str = REPO_URL
) -> None:
    response = await client.put(
        "/api/examples/settings", json={"repo_url": url}, headers=AUTH
    )
    assert response.status_code == 200


def _standard_routes(
    *,
    truncated: bool = False,
    extra_entries: list[dict[str, str]] | None = None,
    manifest_overrides: Mapping[str, GitHubResponse] | None = None,
    file_overrides: Mapping[str, GitHubResponse] | None = None,
) -> dict[str, GitHubResponse | Exception]:
    tree_entries: list[dict[str, str]] = [
        {"path": "README.md", "type": "blob"},
        {"path": "plugin_examples", "type": "tree"},
        {"path": "plugin_examples/sentry", "type": "tree"},
        {"path": "plugin_examples/sentry/manifest.json", "type": "blob"},
        {"path": "plugin_examples/sentry/plugin.py", "type": "blob"},
        {"path": "plugin_examples/sentry/README.md", "type": "blob"},
        {"path": "plugin_examples/sentry/nested/util.py", "type": "blob"},
        {"path": "plugin_examples/sentry/__pycache__/cached.pyc", "type": "blob"},
        {"path": "plugin_examples/sentry/compiled.pyc", "type": "blob"},
        {"path": "plugin_examples/sentry/archive.zip", "type": "blob"},
        {"path": "plugin_examples/sentry/.hidden", "type": "blob"},
        {"path": "plugin_examples/sentry/.git/config", "type": "blob"},
        {"path": "plugin_examples/sentry/../escape.py", "type": "blob"},
        {"path": "plugin_examples/broken/manifest.json", "type": "blob"},
        {"path": "plugin_examples/empty/README.md", "type": "blob"},
        {"path": "plugin_examples/NotSlug/manifest.json", "type": "blob"},
        {"path": "plugin_examples/bad_dir/manifest.json", "type": "blob"},
    ]
    if extra_entries:
        tree_entries.extend(extra_entries)
    routes: dict[str, GitHubResponse | Exception] = {
        META_URL: _json_response({"default_branch": BRANCH}),
        TREE_URL: _json_response(
            {"tree": tree_entries, "truncated": truncated}
        ),
        _raw_url("sentry"): _text_response(
            _manifest(
                "sentry",
                version="1.2.3",
                auth_modes=["api_key"],
                display_name="Sentry",
                description="Errors",
            )
        ),
        _raw_url("broken"): _text_response(
            '{"name":"broken","version":"1.0","RAW_MANIFEST_SECRET":true}'
        ),
    }
    if manifest_overrides:
        routes.update(manifest_overrides)
    if file_overrides:
        routes.update(file_overrides)
    return routes


def _simple_routes(
    *,
    version: str = "1.0.0",
    file_overrides: Mapping[str, GitHubResponse] | None = None,
) -> dict[str, GitHubResponse | Exception]:
    tree_entries = [
        {"path": "plugin_examples", "type": "tree"},
        {"path": "plugin_examples/simple", "type": "tree"},
        {"path": "plugin_examples/simple/manifest.json", "type": "blob"},
        {"path": "plugin_examples/simple/plugin.py", "type": "blob"},
        {"path": "plugin_examples/simple/README.md", "type": "blob"},
        {"path": "plugin_examples/simple/nested/util.py", "type": "blob"},
        {"path": "plugin_examples/simple/__pycache__/x.pyc", "type": "blob"},
        {"path": "plugin_examples/simple/compiled.pyc", "type": "blob"},
        {"path": "plugin_examples/simple/archive.zip", "type": "blob"},
        {"path": "plugin_examples/simple/.hidden", "type": "blob"},
        {"path": "plugin_examples/simple/.git/config", "type": "blob"},
        {"path": "plugin_examples/simple/../escape.py", "type": "blob"},
    ]
    routes: dict[str, GitHubResponse | Exception] = {
        META_URL: _json_response({"default_branch": BRANCH}),
        TREE_URL: _json_response({"tree": tree_entries, "truncated": False}),
        _raw_url("simple"): _text_response(
            _manifest(
                "simple",
                version=version,
                display_name="Simple",
                description="Simple plugin",
            )
        ),
        _raw_url("simple", "plugin.py"): _text_response(PLUGIN_SOURCE),
        _raw_url("simple", "README.md"): _text_response("# Simple\n"),
        _raw_url("simple", "nested/util.py"): _text_response("VALUE = 1\n"),
        # These must never be fetched because the scanner filters them out.
        _raw_url("simple", "__pycache__/x.pyc"): _text_response("RAW_CACHE_SECRET"),
        _raw_url("simple", "compiled.pyc"): _text_response("RAW_PYC_SECRET"),
        _raw_url("simple", "archive.zip"): _text_response("RAW_ZIP_SECRET"),
        _raw_url("simple", ".hidden"): _text_response("RAW_HIDDEN_SECRET"),
        _raw_url("simple", ".git/config"): _text_response("RAW_GIT_SECRET"),
        _raw_url("simple", "../escape.py"): _text_response("RAW_ESCAPE_SECRET"),
    }
    if file_overrides:
        routes.update(file_overrides)
    return routes


# --- settings ----------------------------------------------------------------


async def test_settings_unconfigured_and_auth_required(
    examples_client: httpx.AsyncClient,
) -> None:
    unauthenticated = await examples_client.get("/api/examples/settings")
    assert unauthenticated.status_code == 401
    assert unauthenticated.json()["error"]["code"] == "unauthorized"
    assert unauthenticated.headers["cache-control"] == "no-store"

    unauthenticated_put = await examples_client.put(
        "/api/examples/settings", json={"repo_url": REPO_URL}
    )
    assert unauthenticated_put.status_code == 401

    response = await examples_client.get("/api/examples/settings", headers=AUTH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"repo_url": None}

    # PUT only: POST must not be accepted.
    post = await examples_client.post(
        "/api/examples/settings", json={"repo_url": REPO_URL}, headers=AUTH
    )
    assert post.status_code == 405


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://github.com/acme/tools", "https://github.com/acme/tools"),
        ("HTTPS://GITHUB.COM/acme/tools/", "https://github.com/acme/tools"),
        ("https://GitHub.COM/acme/tools.git", "https://github.com/acme/tools"),
        ("https://github.com/Acme/Tools.git/", "https://github.com/Acme/Tools"),
    ],
)
async def test_settings_put_normalizes_and_persists(
    examples_client: httpx.AsyncClient,
    state_async: AsyncStateStore,
    raw_url: str,
    expected: str,
) -> None:
    response = await examples_client.put(
        "/api/examples/settings", json={"repo_url": raw_url}, headers=AUTH
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"repo_url": expected}
    assert await state_async.get(EXAMPLES_STATE_KEY) == expected

    fetched = await examples_client.get("/api/examples/settings", headers=AUTH)
    assert fetched.status_code == 200
    assert fetched.json() == {"repo_url": expected}


async def test_settings_clear_variants(
    examples_client: httpx.AsyncClient, state_async: AsyncStateStore
) -> None:
    for body in ({"repo_url": ""}, {"repo_url": None}, {}):
        assert (
            await examples_client.put(
                "/api/examples/settings", json={"repo_url": REPO_URL}, headers=AUTH
            )
        ).status_code == 200
        assert await state_async.get(EXAMPLES_STATE_KEY) == REPO_URL

        cleared = await examples_client.put(
            "/api/examples/settings", json=body, headers=AUTH
        )
        assert cleared.status_code == 200
        assert cleared.json() == {"repo_url": None}
        assert await state_async.get(EXAMPLES_STATE_KEY) is None

    fetched = await examples_client.get("/api/examples/settings", headers=AUTH)
    assert fetched.json() == {"repo_url": None}


@pytest.mark.parametrize(
    "raw_url",
    [
        "http://github.com/acme/tools",
        "https://gitlab.com/acme/tools",
        "https://github.com/acme/tools?tab=readme",
        "https://github.com/acme/tools?",
        "https://github.com/acme/tools#readme",
        "https://github.com/acme/tools#",
        "https://github.com/acme/tools/extra",
        "https://user:pass@github.com/acme/tools",
        "https://github.com:443/acme/tools",
        "https://github.com/acme",
        "https://github.com/acme/",
        "https://github.com/acme/.git",
        "https://github.com/acme/..",
        "https://github.com/acme/.",
        "https://github.com/-bad/tools",
        "https://github.com/bad-/tools",
        "https://github.com/" + "a" * 40 + "/tools",
        "https://github.com/acme/" + "b" * 101,
        " https://github.com/acme/tools",
        "https://github.com/acme/tools ",
        "https://github.com/acme/tools\n",
        "https://github.com/acme/to\x00ols",
        "github.com/acme/tools",
        "https://github.com/acme/tools//",
        "https://github.com/acme/tools\\evil",
        "https://github.com/acm e/tools",
        123,
        ["https://github.com/acme/tools"],
        True,
    ],
)
async def test_settings_rejects_invalid_urls_without_storing(
    examples_client: httpx.AsyncClient,
    state_async: AsyncStateStore,
    raw_url: object,
) -> None:
    response = await examples_client.put(
        "/api/examples/settings", json={"repo_url": raw_url}, headers=AUTH
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    assert response.headers["cache-control"] == "no-store"
    assert await state_async.get(EXAMPLES_STATE_KEY) is None

    # An invalid update must not wipe an existing valid setting.
    assert (
        await examples_client.put(
            "/api/examples/settings", json={"repo_url": REPO_URL}, headers=AUTH
        )
    ).status_code == 200
    rejected = await examples_client.put(
        "/api/examples/settings", json={"repo_url": raw_url}, headers=AUTH
    )
    assert rejected.status_code == 422
    assert await state_async.get(EXAMPLES_STATE_KEY) == REPO_URL


async def test_settings_body_validation_and_bounds(
    examples_client: httpx.AsyncClient, state_async: AsyncStateStore
) -> None:
    malformed = await examples_client.put(
        "/api/examples/settings",
        content=b"{not json",
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert malformed.status_code == 422
    assert malformed.json()["error"]["code"] == "invalid_request"

    not_object = await examples_client.put(
        "/api/examples/settings", json=["https://github.com/acme/tools"], headers=AUTH
    )
    assert not_object.status_code == 422

    oversized = await examples_client.put(
        "/api/examples/settings",
        content=json.dumps({"repo_url": "x" * 9000}).encode("utf-8"),
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert oversized.status_code == 413
    assert oversized.json()["error"]["code"] == "payload_too_large"
    assert await state_async.get(EXAMPLES_STATE_KEY) is None


async def test_settings_csrf_with_dashboard_session(
    examples_client: httpx.AsyncClient,
) -> None:
    login = await examples_client.post(
        "/login",
        json={"secret": TEST_DASHBOARD_PASS},
        headers={"Accept": "application/json"},
    )
    assert login.status_code == 200

    get_response = await examples_client.get("/api/examples/settings")
    assert get_response.status_code == 200

    no_origin = await examples_client.put(
        "/api/examples/settings", json={"repo_url": REPO_URL}
    )
    assert no_origin.status_code == 403
    assert no_origin.json()["error"]["code"] == "forbidden"

    with_origin = await examples_client.put(
        "/api/examples/settings",
        json={"repo_url": REPO_URL},
        headers={"Origin": TEST_BASE_URL},
    )
    assert with_origin.status_code == 200
    assert with_origin.json() == {"repo_url": REPO_URL}

    install_no_origin = await examples_client.post(
        "/api/examples/install", json={"slugs": ["simple"]}
    )
    assert install_no_origin.status_code == 403

    cleared = await examples_client.put(
        "/api/examples/settings",
        json={"repo_url": ""},
        headers={"Origin": TEST_BASE_URL},
    )
    assert cleared.status_code == 200
    install_with_origin = await examples_client.post(
        "/api/examples/install",
        json={"slugs": ["simple"]},
        headers={"Origin": TEST_BASE_URL},
    )
    assert install_with_origin.status_code == 422
    assert install_with_origin.json()["error"]["code"] == "invalid_request"


# --- scan --------------------------------------------------------------------


async def test_scan_unconfigured_is_empty_and_does_not_call_network(
    examples_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_get(url: str, **kwargs: Any) -> GitHubResponse:
        raise AssertionError(f"network must not be called: {url}")

    monkeypatch.setattr(examples_module, "github_get", fail_get)
    response = await examples_client.get("/api/examples", headers=AUTH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "configured": False,
        "repo_url": None,
        "branch": None,
        "examples": [],
        "warnings": [],
    }


async def test_scan_success_metadata_installed_and_filtering(
    examples_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    imported = await examples_client.post(
        "/api/plugins/import?mode=reject",
        files={
            "file": (
                "plugin.zip",
                build_plugin_zip(slug="sentry", version="0.9.0"),
                "application/zip",
            )
        },
        headers=AUTH,
    )
    assert imported.status_code == 201
    await _configure(examples_client)

    calls = _install_fake(monkeypatch, _standard_routes())
    response = await examples_client.get("/api/examples", headers=AUTH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["configured"] is True
    assert body["repo_url"] == REPO_URL
    assert body["branch"] == BRANCH
    assert body["warnings"] == []
    assert [item["slug"] for item in body["examples"]] == [
        "bad_dir",
        "broken",
        "sentry",
    ]

    sentry = body["examples"][2]
    assert sentry == {
        "slug": "sentry",
        "display_name": "Sentry",
        "description": "Errors",
        "version": "1.2.3",
        "auth_modes": ["api_key"],
        "path": "plugin_examples/sentry",
        "directory": "sentry",
        "files": ["README.md", "manifest.json", "nested/util.py", "plugin.py"],
        "installed": True,
        "installed_version": "0.9.0",
        "valid": True,
        "error": None,
    }

    broken = body["examples"][1]
    assert broken["slug"] == "broken"
    assert broken["valid"] is False
    assert broken["error"]
    assert broken["version"] is None
    assert broken["auth_modes"] == []
    assert broken["files"] == ["manifest.json"]
    assert broken["installed"] is False
    assert broken["installed_version"] is None

    assert all("NotSlug" not in url for url in calls)
    assert _raw_url("sentry") in calls
    assert _raw_url("broken") in calls
    assert _raw_url("bad_dir") in calls
    assert all(
        url.startswith(("https://api.github.com/", "https://raw.githubusercontent.com/"))
        for url in calls
    )


async def test_scan_supports_directory_and_manifest_slug_mismatch(
    examples_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    imported = await examples_client.post(
        "/api/plugins/import?mode=reject",
        files={
            "file": (
                "plugin.zip",
                build_plugin_zip(slug="apikey-demo", version="0.5.0"),
                "application/zip",
            )
        },
        headers=AUTH,
    )
    assert imported.status_code == 201
    await _configure(examples_client)
    routes = _standard_routes(
        extra_entries=[
            {"path": "plugin_examples/apikey_demo", "type": "tree"},
            {
                "path": "plugin_examples/apikey_demo/manifest.json",
                "type": "blob",
            },
            {"path": "plugin_examples/apikey_demo/plugin.py", "type": "blob"},
        ],
        manifest_overrides={
            _raw_url("apikey_demo"): _text_response(
                _manifest("apikey-demo", display_name="API Key Demo")
            )
        },
    )
    _install_fake(monkeypatch, routes)
    response = await examples_client.get("/api/examples", headers=AUTH)
    assert response.status_code == 200
    examples = {item["slug"]: item for item in response.json()["examples"]}
    demo = examples["apikey-demo"]
    assert demo["valid"] is True
    assert demo["path"] == "plugin_examples/apikey_demo"
    assert demo["directory"] == "apikey_demo"
    assert demo["installed"] is True
    assert demo["installed_version"] == "0.5.0"


async def test_scan_tree_truncated_warning_and_missing_manifest(
    examples_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _configure(examples_client)
    routes = _standard_routes(
        truncated=True,
        extra_entries=[
            {"path": "plugin_examples/ghost/manifest.json", "type": "blob"}
        ],
    )
    _install_fake(monkeypatch, routes)
    response = await examples_client.get("/api/examples", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["warnings"] == [TREE_TRUNCATED_WARNING]
    examples = {item["slug"]: item for item in body["examples"]}
    assert examples["ghost"]["valid"] is False
    assert examples["ghost"]["error"] == "Plugin manifest could not be loaded."


async def test_scan_branch_with_slash_is_url_encoded(
    examples_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _configure(examples_client)
    branch = "release/1.0"
    routes = _standard_routes()
    routes.pop(TREE_URL)
    routes.pop(META_URL)
    routes.pop(_raw_url("sentry"))
    routes.pop(_raw_url("broken"))
    routes[f"https://api.github.com/repos/{OWNER}/{REPO}"] = _json_response(
        {"default_branch": branch}
    )
    routes[
        f"https://api.github.com/repos/{OWNER}/{REPO}/git/trees/release%2F1.0?recursive=1"
    ] = _json_response(
        {
            "tree": [
                {"path": "plugin_examples/sentry/manifest.json", "type": "blob"}
            ],
            "truncated": False,
        }
    )
    routes[
        f"https://raw.githubusercontent.com/{OWNER}/{REPO}/release%2F1.0/"
        "plugin_examples/sentry/manifest.json"
    ] = _text_response(_manifest("sentry"))
    _install_fake(monkeypatch, routes)
    response = await examples_client.get("/api/examples", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["branch"] == branch
    assert response.json()["examples"][0]["slug"] == "sentry"


@pytest.mark.parametrize(
    ("scenario", "status", "code", "message"),
    [
        ("metadata_404", 404, "not_found", NOT_FOUND_MESSAGE),
        ("tree_404", 404, "not_found", NOT_FOUND_MESSAGE),
        ("missing_folder", 404, "not_found", NOT_FOUND_MESSAGE),
        ("rate_403", 429, "rate_limited", RATE_LIMITED_MESSAGE),
        ("rate_429", 429, "rate_limited", RATE_LIMITED_MESSAGE),
        ("server_500", 502, "upstream_error", UPSTREAM_ERROR_MESSAGE),
        ("network_error", 502, "upstream_error", UPSTREAM_ERROR_MESSAGE),
        ("malformed_json", 502, "upstream_error", UPSTREAM_ERROR_MESSAGE),
        ("missing_branch", 502, "upstream_error", UPSTREAM_ERROR_MESSAGE),
        ("bad_branch", 502, "upstream_error", UPSTREAM_ERROR_MESSAGE),
        ("malformed_tree", 502, "upstream_error", UPSTREAM_ERROR_MESSAGE),
        ("malformed_entry", 502, "upstream_error", UPSTREAM_ERROR_MESSAGE),
        ("manifest_rate_limit", 429, "rate_limited", RATE_LIMITED_MESSAGE),
        ("manifest_server_error", 502, "upstream_error", UPSTREAM_ERROR_MESSAGE),
    ],
)
async def test_scan_errors_are_safe(
    examples_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    status: int,
    code: str,
    message: str,
) -> None:
    await _configure(examples_client)
    marker = "RAW_UPSTREAM_SECRET_BODY"
    routes: dict[str, GitHubResponse | Exception] = _standard_routes()
    if scenario == "metadata_404":
        routes[META_URL] = _json_response({"message": marker}, status=404)
    elif scenario == "tree_404":
        routes[TREE_URL] = _json_response({"message": marker}, status=404)
    elif scenario == "missing_folder":
        routes[TREE_URL] = _json_response(
            {"tree": [{"path": "README.md", "type": "blob"}], "truncated": False}
        )
    elif scenario == "rate_403":
        routes[META_URL] = _json_response({"message": marker}, status=403)
    elif scenario == "rate_429":
        routes[TREE_URL] = _json_response({"message": marker}, status=429)
    elif scenario == "server_500":
        routes[META_URL] = _json_response({"message": marker}, status=500)
    elif scenario == "network_error":
        routes[META_URL] = requests.Timeout(marker)
    elif scenario == "malformed_json":
        routes[META_URL] = GitHubResponse(status_code=200, content=marker.encode())
    elif scenario == "missing_branch":
        routes[META_URL] = _json_response({"name": marker})
    elif scenario == "bad_branch":
        routes[META_URL] = _json_response({"default_branch": ""})
    elif scenario == "malformed_tree":
        routes[TREE_URL] = _json_response({"tree": marker})
    elif scenario == "malformed_entry":
        routes[TREE_URL] = _json_response({"tree": [{"path": 3}], "truncated": False})
    elif scenario == "manifest_rate_limit":
        routes[_raw_url("sentry")] = _json_response({"message": marker}, status=429)
    elif scenario == "manifest_server_error":
        routes[_raw_url("sentry")] = _json_response({"message": marker}, status=500)
    _install_fake(monkeypatch, routes)

    response = await examples_client.get("/api/examples", headers=AUTH)
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body == {"error": {"code": code, "message": message}}
    assert marker not in response.text


# --- install -----------------------------------------------------------------


async def test_install_real_plugin_and_filters_files(
    examples_client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _configure(examples_client)
    calls = _install_fake(monkeypatch, _simple_routes())
    response = await examples_client.post(
        "/api/examples/install",
        json={"slugs": ["simple"]},
        headers=AUTH,
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body == {
        "results": [
            {
                "slug": "simple",
                "outcome": "installed",
                "message": "Added simple.",
                "detail": {
                    "slug": "simple",
                    "version": "1.0.0",
                    "load_state": "loaded",
                },
            }
        ],
        "summary": {"installed": 1, "replaced": 0, "exists": 0, "failed": 0},
    }

    data_dir = Path(settings.DATA_DIR)
    stored_zip = data_dir / "packages" / "simple.zip"
    assert stored_zip.is_file()
    with zipfile.ZipFile(stored_zip) as archive:
        assert sorted(archive.namelist()) == [
            "README.md",
            "manifest.json",
            "nested/util.py",
            "plugin.py",
        ]
    plugin_dir = data_dir / "plugins" / "simple"
    assert (plugin_dir / "manifest.json").is_file()
    assert (plugin_dir / "plugin.py").is_file()
    assert (plugin_dir / "README.md").is_file()
    assert (plugin_dir / "nested" / "util.py").is_file()
    for excluded in (
        "compiled.pyc",
        "archive.zip",
        ".hidden",
        ".git",
        "escape.py",
    ):
        assert not (plugin_dir / excluded).exists()
    # The loader may create its own __pycache__ when importing plugin.py, but
    # the upstream cached file must never have been packaged or extracted.
    assert not (plugin_dir / "__pycache__" / "x.pyc").exists()

    detail = await examples_client.get("/api/plugins/simple", headers=AUTH)
    assert detail.status_code == 200
    assert detail.json()["manifest"]["version"] == "1.0.0"
    assert detail.json()["load_state"] == "loaded"

    for secret_marker in (
        "RAW_CACHE_SECRET",
        "RAW_PYC_SECRET",
        "RAW_ZIP_SECRET",
        "RAW_HIDDEN_SECRET",
        "RAW_GIT_SECRET",
        "RAW_ESCAPE_SECRET",
    ):
        assert secret_marker not in response.text
    fetched_raw_files = [url for url in calls if url.startswith("https://raw.")]
    assert sorted(fetched_raw_files) == sorted(
        [
            _raw_url("simple"),
            _raw_url("simple", "manifest.json"),
            _raw_url("simple", "plugin.py"),
            _raw_url("simple", "README.md"),
            _raw_url("simple", "nested/util.py"),
        ]
    )


async def test_install_directory_name_differs_from_plugin_slug(
    examples_client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _configure(examples_client)
    routes: dict[str, GitHubResponse | Exception] = {
        META_URL: _json_response({"default_branch": BRANCH}),
        TREE_URL: _json_response(
            {
                "tree": [
                    {"path": "plugin_examples/apikey_demo", "type": "tree"},
                    {
                        "path": "plugin_examples/apikey_demo/manifest.json",
                        "type": "blob",
                    },
                    {
                        "path": "plugin_examples/apikey_demo/plugin.py",
                        "type": "blob",
                    },
                ],
                "truncated": False,
            }
        ),
        _raw_url("apikey_demo"): _text_response(_manifest("apikey-demo")),
        _raw_url("apikey_demo", "plugin.py"): _text_response(PLUGIN_SOURCE),
    }
    calls = _install_fake(monkeypatch, routes)
    response = await examples_client.post(
        "/api/examples/install",
        json={"slugs": ["apikey-demo"]},
        headers=AUTH,
    )
    assert response.status_code == 200
    assert response.json()["results"][0]["outcome"] == "installed"
    assert response.json()["results"][0]["detail"]["slug"] == "apikey-demo"
    assert (Path(settings.DATA_DIR) / "packages" / "apikey-demo.zip").is_file()
    assert _raw_url("apikey_demo", "plugin.py") in calls
    assert not any("apikey-demo" in url for url in calls if "raw." in url)


async def test_install_exists_without_replace_and_replaces_when_requested(
    examples_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    imported = await examples_client.post(
        "/api/plugins/import?mode=reject",
        files={
            "file": (
                "plugin.zip",
                build_plugin_zip(slug="simple", version="0.5.0"),
                "application/zip",
            )
        },
        headers=AUTH,
    )
    assert imported.status_code == 201
    await _configure(examples_client)
    calls = _install_fake(monkeypatch, _simple_routes(version="1.0.0"))

    skipped = await examples_client.post(
        "/api/examples/install",
        json={"slugs": ["simple"], "replace": False},
        headers=AUTH,
    )
    assert skipped.status_code == 200
    skipped_body = skipped.json()
    assert skipped_body["results"] == [
        {
            "slug": "simple",
            "outcome": "exists",
            "message": "simple is already installed.",
        }
    ]
    assert skipped_body["summary"] == {
        "installed": 0,
        "replaced": 0,
        "exists": 1,
        "failed": 0,
    }
    assert _raw_url("simple", "plugin.py") not in calls
    detail = await examples_client.get("/api/plugins/simple", headers=AUTH)
    assert detail.json()["manifest"]["version"] == "0.5.0"

    replaced = await examples_client.post(
        "/api/examples/install",
        json={"slugs": ["simple"], "replace": True},
        headers=AUTH,
    )
    assert replaced.status_code == 200
    replaced_body = replaced.json()
    assert replaced_body["results"] == [
        {
            "slug": "simple",
            "outcome": "replaced",
            "message": "Replaced simple.",
            "detail": {
                "slug": "simple",
                "version": "1.0.0",
                "load_state": "loaded",
            },
        }
    ]
    assert replaced_body["summary"] == {
        "installed": 0,
        "replaced": 1,
        "exists": 0,
        "failed": 0,
    }
    detail = await examples_client.get("/api/plugins/simple", headers=AUTH)
    assert detail.json()["manifest"]["version"] == "1.0.0"


async def test_install_missing_and_invalid_examples_fail_safely(
    examples_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _configure(examples_client)
    _install_fake(monkeypatch, _standard_routes())
    response = await examples_client.post(
        "/api/examples/install",
        json={"slugs": ["missing", "broken"]},
        headers=AUTH,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["results"] == [
        {
            "slug": "missing",
            "outcome": "failed",
            "message": "No matching plugin example was found.",
            "error": "not_found",
        },
        {
            "slug": "broken",
            "outcome": "failed",
            "message": "The plugin example is invalid.",
            "error": "invalid_example",
        },
    ]
    assert body["summary"] == {
        "installed": 0,
        "replaced": 0,
        "exists": 0,
        "failed": 2,
    }
    assert "RAW_MANIFEST_SECRET" not in response.text


async def test_install_raw_download_failure_is_safe(
    examples_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _configure(examples_client)
    marker = "RAW_DOWNLOAD_SECRET_BODY"
    routes = _simple_routes(
        file_overrides={
            _raw_url("simple", "plugin.py"): _json_response(
                {"message": marker}, status=500
            )
        }
    )
    _install_fake(monkeypatch, routes)
    response = await examples_client.post(
        "/api/examples/install", json={"slugs": ["simple"]}, headers=AUTH
    )
    assert response.status_code == 200
    body = response.json()
    assert body["results"][0]["outcome"] == "failed"
    assert body["results"][0]["error"] == "upstream_error"
    assert body["summary"]["failed"] == 1
    assert marker not in response.text
    assert "third-party" not in response.text.lower()


async def test_install_validation_and_unconfigured(
    examples_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fail_get(url: str, **kwargs: Any) -> GitHubResponse:
        calls.append(url)
        raise AssertionError("network must not be called")

    monkeypatch.setattr(examples_module, "github_get", fail_get)

    unconfigured = await examples_client.post(
        "/api/examples/install", json={"slugs": ["simple"]}, headers=AUTH
    )
    assert unconfigured.status_code == 422
    assert unconfigured.json()["error"]["code"] == "invalid_request"

    await _configure(examples_client)
    invalid_bodies: list[Any] = [
        {},
        {"slugs": []},
        {"slugs": ["simple", "simple"]},
        {"slugs": ["Bad"]},
        {"slugs": ["../evil"]},
        {"slugs": ["a" * 41]},
        {"slugs": [f"slug-{index}" for index in range(51)]},
        {"slugs": ["simple"], "replace": "yes"},
        {"slugs": ["simple"], "replace": None},
        {"slugs": "simple"},
        {"slugs": [123]},
    ]
    for body in invalid_bodies:
        response = await examples_client.post(
            "/api/examples/install", json=body, headers=AUTH
        )
        assert response.status_code == 422, body
        assert response.json()["error"]["code"] == "invalid_request"

    malformed = await examples_client.post(
        "/api/examples/install",
        content=b"{not json",
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert malformed.status_code == 422
    assert malformed.json()["error"]["code"] == "invalid_request"

    oversized = await examples_client.post(
        "/api/examples/install",
        content=json.dumps({"slugs": ["simple"], "pad": "x" * 70000}).encode("utf-8"),
        headers={**AUTH, "Content-Type": "application/json"},
    )
    assert oversized.status_code == 413
    assert oversized.json()["error"]["code"] == "payload_too_large"
    assert calls == []


async def test_install_manager_failures_and_exists_race_are_safe(
    examples_client: httpx.AsyncClient,
    app: Starlette,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _configure(examples_client)
    _install_fake(monkeypatch, _simple_routes())
    manager = app.state.plugin_manager

    async def raise_runtime(zip_bytes: bytes, *, mode: str = "reject") -> Any:
        raise RuntimeError("EXCEPTION_SECRET_TOKEN")

    monkeypatch.setattr(manager, "install", raise_runtime)
    failed = await examples_client.post(
        "/api/examples/install", json={"slugs": ["simple"]}, headers=AUTH
    )
    assert failed.status_code == 200
    result = failed.json()["results"][0]
    assert result == {
        "slug": "simple",
        "outcome": "failed",
        "message": "The plugin could not be installed.",
        "error": "install_failed",
    }
    assert "EXCEPTION_SECRET_TOKEN" not in failed.text

    async def raise_invalid(zip_bytes: bytes, *, mode: str = "reject") -> Any:
        raise InvalidPluginError("The package is invalid.")

    monkeypatch.setattr(manager, "install", raise_invalid)
    invalid = await examples_client.post(
        "/api/examples/install", json={"slugs": ["simple"]}, headers=AUTH
    )
    assert invalid.json()["results"][0]["outcome"] == "failed"
    assert invalid.json()["results"][0]["error"] == "invalid_plugin"

    async def raise_too_large(zip_bytes: bytes, *, mode: str = "reject") -> Any:
        raise PackageTooLargeError("too large")

    monkeypatch.setattr(manager, "install", raise_too_large)
    large = await examples_client.post(
        "/api/examples/install", json={"slugs": ["simple"]}, headers=AUTH
    )
    assert large.json()["results"][0]["outcome"] == "failed"
    assert large.json()["results"][0]["error"] == "payload_too_large"

    async def raise_exists(zip_bytes: bytes, *, mode: str = "reject") -> Any:
        raise PluginExistsError("simple")

    monkeypatch.setattr(manager, "install", raise_exists)
    exists = await examples_client.post(
        "/api/examples/install", json={"slugs": ["simple"]}, headers=AUTH
    )
    assert exists.status_code == 200
    assert exists.json()["results"][0]["outcome"] == "exists"
    assert exists.json()["summary"]["exists"] == 1


async def test_examples_routes_require_auth(
    examples_client: httpx.AsyncClient,
) -> None:
    for method, path, kwargs in (
        ("GET", "/api/examples", {}),
        ("GET", "/api/examples/settings", {}),
        ("PUT", "/api/examples/settings", {"json": {"repo_url": REPO_URL}}),
        ("POST", "/api/examples/install", {"json": {"slugs": ["simple"]}}),
    ):
        response = await examples_client.request(method, path, **kwargs)
        assert response.status_code == 401, path
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["error"]["code"] == "unauthorized"


__all__: list[str] = []
