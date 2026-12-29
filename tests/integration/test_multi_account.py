"""Multi-account endpoints, schema injection, call routing and concurrency."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from mcp.client.streamable_http import streamablehttp_client
from starlette.applications import Starlette

from custom_mcp.accounts import account_context
from custom_mcp.backup import InvalidBackupError, validate_archive
from custom_mcp.crypto import CredentialCipher
from custom_mcp.storage.state import StateStore
from mcp import ClientSession
from tests.helpers import TEST_BASE_URL, TEST_SECRET, build_plugin_zip

AUTH = {"Authorization": f"Bearer {TEST_SECRET}"}
SLUG = "acctdemo"

_SOURCE = '''\
from __future__ import annotations

import time

from mcp_plugin_sdk import AuthMode, ConnectResult, MCPPlugin, Status, Tool, ToolResult


class Plugin(MCPPlugin):
    def auth_methods(self):
        return [AuthMode.API_KEY]

    def list_tools(self):
        tools = [
            Tool(
                name="whoami",
                description="Return the active account credential.",
                input_schema={
                    "type": "object",
                    "properties": {"slow": {"type": "boolean"}},
                },
            ),
            Tool(
                name="clash",
                description="Plugin already declares account.",
                input_schema={
                    "type": "object",
                    "properties": {"account": {"type": "string"}},
                    "required": ["account"],
                    "additionalProperties": False,
                },
            ),
        ]
        if self.ctx.secrets.get("core.api_key"):
            tools.append(
                Tool(
                    name="gated",
                    description="Only listed when the active account has a key.",
                    input_schema={"type": "object", "properties": {}},
                )
            )
        return tools

    def connect(self):
        if self.ctx.secrets.get("core.api_key"):
            return ConnectResult(status=Status.CONNECTED)
        return ConnectResult(status=Status.NOT_CONNECTED)

    def ping(self):
        return self.ping_status()

    def ping_status(self):
        if self.ctx.secrets.get("core.api_key"):
            return Status.CONNECTED
        return Status.NOT_CONNECTED

    def invoke_tool(self, name, args):
        before = self.ctx.secrets.get("core.api_key")
        if args.get("slow"):
            time.sleep(0.08)
        after = self.ctx.secrets.get("core.api_key")
        if name == "whoami":
            return ToolResult.success(
                {
                    "account": self.ctx.account_id,
                    "before": before,
                    "after": after,
                }
            )
        if name == "clash":
            return ToolResult.success(
                {"plugin_account": args["account"], "key": after}
            )
        if name == "gated":
            return ToolResult.success({"account": self.ctx.account_id, "key": after})
        return ToolResult.failure("not_found", "unknown tool")
'''


@asynccontextmanager
async def _running(app: Starlette) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=TEST_BASE_URL
        ) as client:
            yield client


@pytest_asyncio.fixture
async def plugin_client(app: Starlette) -> AsyncIterator[httpx.AsyncClient]:
    async with _running(app) as client:
        yield client


@asynccontextmanager
async def _wire(app: Starlette, path: str = "/mcp/") -> AsyncIterator[ClientSession]:
    transport = httpx.ASGITransport(app=app)

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "transport": transport,
            "base_url": TEST_BASE_URL,
            "timeout": httpx.Timeout(30.0),
        }
        if headers is not None:
            kwargs["headers"] = headers
        if timeout is not None:
            kwargs["timeout"] = timeout
        if auth is not None:
            kwargs["auth"] = auth
        return httpx.AsyncClient(**kwargs)

    url = f"{TEST_BASE_URL}{path}"
    async with streamablehttp_client(
        url, headers=AUTH, httpx_client_factory=factory
    ) as (read, write, _), ClientSession(read, write) as session:
        yield session


async def _import(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/plugins/import",
        files={
            "file": (
                "plugin.zip",
                build_plugin_zip(
                    slug=SLUG,
                    auth_modes=("api_key",),
                    plugin_source=_SOURCE,
                ),
                "application/zip",
            )
        },
        headers=AUTH,
    )
    assert response.status_code == 201, response.text


async def _connect(client: httpx.AsyncClient, account: str, key: str) -> None:
    path = (
        f"/api/plugins/{SLUG}/connect"
        if account == "default"
        else f"/api/plugins/{SLUG}/accounts/{account}/connect"
    )
    response = await client.post(
        path,
        json={"mode": "api_key", "credentials": {"api_key": key}},
        headers=AUTH,
    )
    assert response.status_code == 200, response.text


async def test_account_crud_schema_injection_and_call_routing(
    plugin_client: httpx.AsyncClient, app: Starlette, state_sync: StateStore
) -> None:
    await _import(plugin_client)
    # With one account the argument is optional.
    detail = (await plugin_client.get(f"/api/plugins/{SLUG}", headers=AUTH)).json()
    whoami = next(t for t in detail["tools"] if t["name"] == "whoami")
    assert "account" in whoami["input_schema"]["properties"]
    assert "account" not in whoami["input_schema"].get("required", [])

    created = await plugin_client.post(
        f"/api/plugins/{SLUG}/accounts",
        json={"id": "work", "label": "Work", "note": "Work account"},
        headers=AUTH,
    )
    assert created.status_code == 201
    assert created.json()["secret_names"] == []
    dup = await plugin_client.post(
        f"/api/plugins/{SLUG}/accounts",
        json={"id": "work", "label": "Again"},
        headers=AUTH,
    )
    assert dup.status_code == 422
    bad = await plugin_client.post(
        f"/api/plugins/{SLUG}/accounts",
        json={"id": "Bad_ID", "label": "Bad"},
        headers=AUTH,
    )
    assert bad.status_code == 422
    updated = await plugin_client.patch(
        f"/api/plugins/{SLUG}/accounts/work",
        json={"label": "Work Two", "note": "Updated note"},
        headers=AUTH,
    )
    assert updated.status_code == 200
    assert updated.json()["label"] == "Work Two"

    detail = (await plugin_client.get(f"/api/plugins/{SLUG}", headers=AUTH)).json()
    assert {a["id"] for a in detail["accounts"]} == {"default", "work"}
    whoami = next(t for t in detail["tools"] if t["name"] == "whoami")
    assert "Work Two" in whoami["description"]
    assert "Updated note" in whoami["description"]
    assert "default" in whoami["description"]
    assert "work" in whoami["input_schema"]["properties"]["account"]["enum"]
    assert "account" in whoami["input_schema"]["required"]
    clash = next(t for t in detail["tools"] if t["name"] == "clash")
    props = clash["input_schema"]["properties"]
    assert "account" in props and "mcp_account" in props
    assert "mcp_account" in clash["input_schema"]["required"]

    # Connecting only a non-default account must still refresh the union of
    # plugin tools (including tools gated on that account's stored key).
    await _connect(plugin_client, "work", "work-secret-key")
    after_work_connect = (
        await plugin_client.get(f"/api/plugins/{SLUG}", headers=AUTH)
    ).json()
    assert "gated" in {t["name"] for t in after_work_connect["tools"]}
    await _connect(plugin_client, "default", "default-secret-key")
    after_connect = (
        await plugin_client.get(f"/api/plugins/{SLUG}", headers=AUTH)
    ).json()
    assert "gated" in {t["name"] for t in after_connect["tools"]}

    # Root multiplexer: search sees injected schema, call routing validates and strips.
    async with _wire(app, "/mcp/") as mux:
        await mux.initialize()
        search = await mux.call_tool("search_tool", {"query": "acctdemo"})
        assert search.structuredContent is not None
        hit = next(
            t for t in search.structuredContent["tools"] if t["tool"] == "whoami"
        )
        assert "account" in hit["parameters"]["required"]

        missing = await mux.call_tool(
            "call_tool",
            {"tool": f"{SLUG}.whoami", "arguments": {}},
        )
        assert missing.isError is True
        assert "account_required" in missing.content[0].text  # type: ignore[union-attr]
        assert "default" in missing.content[0].text  # type: ignore[union-attr]
        assert "work" in missing.content[0].text  # type: ignore[union-attr]

        unknown = await mux.call_tool(
            "call_tool",
            {"tool": f"{SLUG}.whoami", "arguments": {"account": "nope"}},
        )
        assert unknown.isError is True
        assert "unknown_account" in unknown.content[0].text  # type: ignore[union-attr]
        assert "work" in unknown.content[0].text  # type: ignore[union-attr]

        ok = await mux.call_tool(
            "call_tool",
            {"tool": f"{SLUG}.whoami", "arguments": {"account": "work"}},
        )
        assert ok.isError is False
        assert ok.structuredContent is not None
        assert ok.structuredContent["after"] == "work-secret-key"

        clash_result = await mux.call_tool(
            "call_tool",
            {
                "tool": f"{SLUG}.clash",
                "arguments": {"account": "plugin-value", "mcp_account": "work"},
            },
        )
        assert clash_result.isError is False
        assert clash_result.structuredContent is not None
        assert clash_result.structuredContent["plugin_account"] == "plugin-value"
        assert clash_result.structuredContent["key"] == "work-secret-key"

        # run_script callTool carries the account argument and stays account-scoped.
        script = await mux.call_tool(
            "run_script",
            {
                "script": (
                    'const a = await callTool("acctdemo.whoami", '
                    '{account: "default", slow: true});\n'
                    'const b = await callTool("acctdemo.whoami", '
                    '{account: "work", slow: true});\n'
                    "return {a: a.after, b: b.after};"
                )
            },
        )
        assert script.isError is False
        assert script.structuredContent is not None
        assert script.structuredContent["value"] == {
            "a": "default-secret-key",
            "b": "work-secret-key",
        }

    # Direct per-slug endpoint also validates and strips the injected argument.
    async with _wire(app, f"/mcp/{SLUG}/") as direct:
        await direct.initialize()
        tools = await direct.list_tools()
        assert "account" in next(
            t for t in tools.tools if t.name == "whoami"
        ).inputSchema["properties"]
        missing_direct = await direct.call_tool("whoami", {})
        assert missing_direct.isError is True
        assert "account_required" in missing_direct.content[0].text  # type: ignore[union-attr]
        ok_direct = await direct.call_tool("whoami", {"account": "default"})
        assert ok_direct.isError is False
        assert ok_direct.structuredContent is not None
        assert ok_direct.structuredContent["after"] == "default-secret-key"

    # Concurrent direct host calls on two accounts must never cross secrets.
    runtime = app.state.plugin_manager.runtime_for(SLUG)
    assert runtime is not None
    host = app.state.plugin_host

    async def call(account: str) -> dict[str, Any]:
        with account_context(account):
            result = await host.call(
                runtime, "invoke_tool", "whoami", {"slow": True}
            )
        assert result.ok and result.result is not None
        return dict(result.result)

    results = await asyncio.gather(*(call(a) for a in ("default", "work") * 4))
    for item in results:
        expected = "default-secret-key" if item["account"] == "default" else "work-secret-key"
        assert item["before"] == expected
        assert item["after"] == expected

    # Disconnect and delete clean up the account state and secrets.
    disconnected = await plugin_client.post(
        f"/api/plugins/{SLUG}/accounts/work/disconnect", headers=AUTH
    )
    assert disconnected.status_code == 200
    assert state_sync.plugin_get(SLUG, "work", "secret", "core.api_key") is None
    deleted = await plugin_client.delete(
        f"/api/plugins/{SLUG}/accounts/work", headers=AUTH
    )
    assert deleted.status_code == 204
    accounts = await plugin_client.get(
        f"/api/plugins/{SLUG}/accounts", headers=AUTH
    )
    assert [a["id"] for a in accounts.json()["accounts"]] == ["default"]


async def test_new_backup_restores_accounts_and_rejects_wrong_key(
    plugin_client: httpx.AsyncClient,
    app: Starlette,
    state_sync: StateStore,
    settings: Any,
) -> None:
    await _import(plugin_client)
    await plugin_client.post(
        f"/api/plugins/{SLUG}/accounts",
        json={"id": "work", "label": "Work"},
        headers=AUTH,
    )
    await _connect(plugin_client, "default", "backup-default-key")
    await _connect(plugin_client, "work", "backup-work-key")
    backup = await plugin_client.get("/api/backup", headers=AUTH)
    assert backup.status_code == 200
    archive = backup.content
    assert b"backup-work-key" not in archive

    # Wrong key fails validation before touching live state.
    import base64

    other_key = base64.urlsafe_b64encode(b"z" * 32).decode()
    wrong_store = StateStore(
        Path(settings.DATA_DIR) / "wrong.db",
        cipher=CredentialCipher.from_secret(other_key),
    )
    try:
        with pytest.raises(InvalidBackupError, match="master key"):
            validate_archive(
                archive,
                max_plugin_zip_bytes=20 * 1024 * 1024,
                core_version="0.1.0",
                verify_check=wrong_store.verify_backup_check,
                verify_secret=wrong_store.verify_encrypted_secret,
            )
    finally:
        wrong_store.close()

    # Tamper archive then restore with correct key after deleting live account.
    assert (await plugin_client.delete(f"/api/plugins/{SLUG}", headers=AUTH)).status_code == 204
    restored = await plugin_client.post(
        "/api/restore",
        params={"mode": "skip"},
        files={"file": ("backup.zip", archive, "application/zip")},
        headers=AUTH,
    )
    assert restored.status_code == 200, restored.text
    detail = (await plugin_client.get(f"/api/plugins/{SLUG}", headers=AUTH)).json()
    assert {a["id"] for a in detail["accounts"]} == {"default", "work"}
    work = next(a for a in detail["accounts"] if a["id"] == "work")
    assert work["label"] == "Work"
    assert work["secret_names"] == ["core.api_key"]
    assert state_sync.plugin_get(SLUG, "work", "secret", "core.api_key") == json.dumps(
        "backup-work-key"
    )
