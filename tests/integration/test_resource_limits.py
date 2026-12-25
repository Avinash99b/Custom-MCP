"""Lazy loading, idle unloading, tool queue busy errors and memory guard."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from custom_mcp.main import create_app
from custom_mcp.mcp.scripting import ScriptEngine, ScriptFailure
from custom_mcp.plugins.host import PluginCallError, PluginHost
from custom_mcp.plugins.runtime import PluginRuntime
from custom_mcp.storage.state import AsyncStateStore, StateStore
from tests.helpers import TEST_BASE_URL, TEST_SECRET, build_plugin_zip

AUTH = {"Authorization": f"Bearer {TEST_SECRET}"}

_LAZY_SOURCE = '''\
from mcp_plugin_sdk import AuthMode, ConnectResult, MCPPlugin, Status, Tool, ToolResult


class Plugin(MCPPlugin):
    def __init__(self, ctx):
        super().__init__(ctx)
        n = ctx.storage.get("constructed", 0)
        ctx.storage.set("constructed", int(n) + 1)

    def auth_methods(self):
        return [AuthMode.NONE]

    def list_tools(self):
        return [
            Tool(
                name="hello",
                description="Say hi.",
                input_schema={"type": "object", "properties": {}},
            )
        ]

    def connect(self):
        return ConnectResult(status=Status.CONNECTED)

    def ping(self):
        return Status.CONNECTED

    def invoke_tool(self, name, args):
        return ToolResult.success({"ok": True})
'''

_BLOCK_SOURCE = '''\
import threading

from mcp_plugin_sdk import AuthMode, ConnectResult, MCPPlugin, Status, Tool, ToolResult

STARTED = threading.Event()
RELEASE = threading.Event()


class Plugin(MCPPlugin):
    def auth_methods(self):
        return [AuthMode.NONE]

    def list_tools(self):
        return [
            Tool(
                name="hold",
                description="Hold.",
                input_schema={"type": "object", "properties": {}},
            )
        ]

    def connect(self):
        return ConnectResult(status=Status.CONNECTED)

    def ping(self):
        return Status.CONNECTED

    def invoke_tool(self, name, args):
        STARTED.set()
        RELEASE.wait(10)
        return ToolResult.success({"ok": True})
'''


@asynccontextmanager
async def _running(app: Starlette) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=TEST_BASE_URL
        ) as client:
            yield client


async def test_lazy_loading_listing_and_search_do_not_import_plugin(
    settings: Any, state_async: AsyncStateStore, state_sync: StateStore
) -> None:
    app1 = create_app(settings=settings, state_async=state_async, state_sync=state_sync)
    async with _running(app1) as client:
        imported = await client.post(
            "/api/plugins/import",
            files={
                "file": (
                    "p.zip",
                    build_plugin_zip(slug="lazy", plugin_source=_LAZY_SOURCE),
                    "application/zip",
                )
            },
            headers=AUTH,
        )
        assert imported.status_code == 201
    assert await state_async.get("plugin:lazy:data:constructed") == "1"

    app2 = create_app(settings=settings, state_async=state_async, state_sync=state_sync)
    async with _running(app2) as client:
        listing = await client.get("/api/plugins", headers=AUTH)
        assert listing.status_code == 200
        detail = await client.get("/api/plugins/lazy", headers=AUTH)
        assert detail.status_code == 200
        assert detail.json()["load_state"] == "unloaded"
        assert [t["name"] for t in detail.json()["tools"]] == ["hello"]
        assert await state_async.get("plugin:lazy:data:constructed") == "1"
        runtime = app2.state.plugin_manager.runtime_for("lazy")
        assert runtime is not None and runtime.instance is None

        # Multiplexer search uses cached schemas without loading code.
        search = await client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {},
            },
            headers={**AUTH, "Accept": "application/json, text/event-stream"},
        )
        assert search.status_code in (200, 406)
        assert await state_async.get("plugin:lazy:data:constructed") == "1"

        loaded = await app2.state.plugin_manager.ensure_loaded("lazy")
        assert loaded is not None and loaded.instance is not None
        assert await state_async.get("plugin:lazy:data:constructed") == "2"


async def test_idle_unload_keeps_cached_tools_and_never_unloads_in_flight(
    app: Starlette, state_async: AsyncStateStore
) -> None:
    async with _running(app) as client:
        imported = await client.post(
            "/api/plugins/import",
            files={
                "file": (
                    "p.zip",
                    build_plugin_zip(slug="lazy", plugin_source=_LAZY_SOURCE),
                    "application/zip",
                )
            },
            headers=AUTH,
        )
        assert imported.status_code == 201
        manager = app.state.plugin_manager
        runtime = manager.runtime_for("lazy")
        assert runtime is not None and runtime.instance is not None
        assert await manager.unload_idle(idle_seconds=0) == ["lazy"]
        assert runtime.instance is None
        detail = (await client.get("/api/plugins/lazy", headers=AUTH)).json()
        assert detail["load_state"] == "unloaded"
        assert [t["name"] for t in detail["tools"]] == ["hello"]
        await manager.ensure_loaded("lazy")
        assert runtime.instance is not None

        # In-flight call blocks idle unload.
        host = app.state.plugin_host
        # Install a blocking plugin for the in-flight check.
        imported2 = await client.post(
            "/api/plugins/import",
            files={
                "file": (
                    "b.zip",
                    build_plugin_zip(slug="blocker", plugin_source=_BLOCK_SOURCE),
                    "application/zip",
                )
            },
            headers=AUTH,
        )
        assert imported2.status_code == 201
        blocker = manager.runtime_for("blocker")
        assert blocker is not None and blocker.instance is not None
        started = sys.modules["mcp_plugin_blocker.plugin"].STARTED
        release_event = sys.modules["mcp_plugin_blocker.plugin"].RELEASE
        release_event.clear()
        task = asyncio.create_task(
            host.call(blocker, "invoke_tool", "hold", {})
        )
        assert await asyncio.to_thread(started.wait, 5)
        unloaded = await manager.unload_idle(idle_seconds=0)
        assert "blocker" not in unloaded
        assert blocker.instance is not None
        release_event.set()
        await task
        assert await manager.unload_idle(idle_seconds=0) == ["blocker"]


async def test_global_tool_queue_returns_retryable_busy() -> None:
    host = PluginHost(
        worker_threads=8,
        per_plugin_concurrency=8,
        max_tool_calls=2,
        tool_queue_max=1,
        tool_queue_wait_seconds=1.0,
    )
    try:
        async with _make_runtime("blocker", _BLOCK_SOURCE) as runtime:
            plugin_module = sys.modules["mcp_plugin_blocker.plugin"]
            plugin_module.RELEASE.clear()
            calls = [
                asyncio.create_task(
                    host.call(runtime, "invoke_tool", "hold", {})
                )
                for _ in range(4)
            ]
            assert await asyncio.to_thread(plugin_module.STARTED.wait, 5)
            await asyncio.sleep(0.05)
            busy = [c for c in calls if c.done() and c.exception() is not None]
            assert busy, "queue overflow should fail fast with busy"
            err = busy[0].exception()
            assert isinstance(err, PluginCallError)
            assert err.kind == "busy"
            assert "busy" in err.safe_message.lower()
            plugin_module.RELEASE.set()
            await asyncio.gather(*calls, return_exceptions=True)
    finally:
        await host.aclose()


@asynccontextmanager
async def _make_runtime(slug: str, source: str) -> AsyncIterator[PluginRuntime]:
    import tempfile
    from pathlib import Path

    from custom_mcp.plugins.loader import PluginLoader

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data_dir = root / "data"
        from custom_mcp.plugins.logs import PluginLogs
        from custom_mcp.plugins.manager import PluginManager
        from custom_mcp.storage.manager import StorageManager
        from custom_mcp.storage.state import create_state_store
        from tests.helpers import TEST_MASTER_KEY

        store = create_state_store(
            data_dir, master_key=TEST_MASTER_KEY
        )
        async_store = AsyncStateStore(store)
        host = PluginHost(worker_threads=8, per_plugin_concurrency=8)
        logs = PluginLogs(store, async_store)
        storage = StorageManager(store, async_store)
        loader = PluginLoader(host, load_timeout=5.0)
        manager = PluginManager(
            async_store,
            data_dir=data_dir,
            max_plugin_zip_bytes=2 * 1024 * 1024,
            base_url=TEST_BASE_URL,
            host=host,
            loader=loader,
            storage=storage,
            logs=logs,
            per_plugin_concurrency=8,
        )
        try:
            await manager.startup()
            await manager.install(
                build_plugin_zip(slug=slug, plugin_source=source)
            )
            runtime = manager.runtime_for(slug)
            assert runtime is not None
            yield runtime
        finally:
            await manager.shutdown_all()
            await host.aclose()
            store.close()


async def test_memory_guard_busy_and_script_refusal() -> None:
    host = PluginHost(worker_threads=4, per_plugin_concurrency=4)
    relieved = {"n": 0}

    async def relieve() -> bool:
        relieved["n"] += 1
        return False

    host.set_memory_guard(lambda: True, relieve)
    # Build a runtime with a trivial tool using the manager helper.
    async with _make_runtime("blocker", _BLOCK_SOURCE) as runtime:
        with pytest.raises(PluginCallError) as caught:
            await host.call(runtime, "invoke_tool", "hold", {})
        assert caught.value.kind == "busy"
        assert relieved["n"] == 1
    await host.aclose()

    async def before_run() -> bool:
        return False

    engine = ScriptEngine(dispatch=lambda *_: None, results=None, before_run=before_run)  # type: ignore[arg-type]
    with pytest.raises(ScriptFailure) as failure:
        await engine.run("return 1;")
    assert failure.value.code == "script_busy"
