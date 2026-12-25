"""Wire and engine tests for run_script, result handles and script limits."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest

from custom_mcp.mcp.results import RESULT_KEY_PREFIX, StateResultStore
from custom_mcp.mcp.router import MCPRouter
from custom_mcp.mcp.scripting import (
    DispatchError,
    ScriptEngine,
    ScriptFailure,
    ScriptLimits,
)
from custom_mcp.plugins.host import PluginCallError, PluginHost
from custom_mcp.plugins.runtime import PluginRuntime
from custom_mcp.storage.state import AsyncStateStore
from mcp_plugin_sdk import Tool, ToolResult
from tests.mcp.test_multiplexer import (
    ECHO_SCHEMA,
    EMPTY_SCHEMA,
    _app,
    _mount_echo,
    _runtime,
    _StubHost,
    _text,
    _wire,
)


def _store(state_async: AsyncStateStore, **kwargs: Any) -> StateResultStore:
    return StateResultStore(state_async, **kwargs)


async def _script(session: Any, script: str, save: bool = False) -> Any:
    return await session.call_tool("run_script", {"script": script, "save": save})


async def test_sequential_chaining_and_logs(state_async: AsyncStateStore) -> None:
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host), results=_store(state_async))
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await _script(
            session,
            """
            const a = await callTool("alpha.echo", {text: "one"});
            const b = await callTool("alpha.echo", {text: a.args.text + "-two"});
            console.log("done", b.args.text);
            return {first: a.args.text, second: b.args.text};
            """,
        )
    assert result.isError is False
    payload = result.structuredContent
    assert payload is not None
    assert payload["value"] == {"first": "one", "second": "one-two"}
    assert payload["logs"] == ['done one-two']
    assert payload["calls"] == 2
    assert host.calls == [
        ("alpha", "echo", {"text": "one"}),
        ("alpha", "echo", {"text": "one-two"}),
    ]


async def test_loop_and_promise_all(state_async: AsyncStateStore) -> None:
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host), results=_store(state_async))
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        loop = await _script(
            session,
            """
            const out = [];
            for (let i = 0; i < 4; i++) {
              out.push((await callTool("alpha.echo", {text: String(i)})).args.text);
            }
            return out;
            """,
        )
        parallel = await _script(
            session,
            """
            const items = [1, 2, 3];
            const all = await Promise.all(items.map(n =>
              callTool("alpha.echo", {text: "p" + n})));
            return all.map(r => r.args.text);
            """,
        )
    assert loop.isError is False and parallel.isError is False
    assert loop.structuredContent["value"] == ["0", "1", "2", "3"]
    assert loop.structuredContent["calls"] == 4
    assert parallel.structuredContent["value"] == ["p1", "p2", "p3"]
    assert parallel.structuredContent["calls"] == 3


async def test_try_catch_tool_error(state_async: AsyncStateStore) -> None:
    host = _StubHost()
    host.failure = PluginCallError("timeout", "upstream timed out")
    router = MCPRouter(cast("PluginHost", host), results=_store(state_async))
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await _script(
            session,
            """
            try {
              await callTool("alpha.echo", {text: "x"});
              return "no error";
            } catch (e) {
              return {code: e.code, message: e.message, retryable: e.retryable};
            }
            """,
        )
    assert result.isError is False
    assert result.structuredContent["value"] == {
        "code": "timeout",
        "message": "upstream timed out",
        "retryable": True,
    }
    assert result.structuredContent["calls"] == 1


async def test_uncaught_failure_reports_calls_logs_and_line(
    state_async: AsyncStateStore,
) -> None:
    host = _StubHost()
    host.failure = PluginCallError("exception", "boom")
    router = MCPRouter(cast("PluginHost", host), results=_store(state_async))
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await _script(
            session,
            'console.log("before");\nawait callTool("alpha.echo", {text: "x"});\n',
        )
    assert result.isError is True
    text = _text(result)
    assert text.startswith("[exception] boom")
    assert "logs:" in text and "before" in text
    assert '{"name": "alpha.echo", "ok": false}' in text


async def test_save_and_ref_across_requests(state_async: AsyncStateStore) -> None:
    host = _StubHost()
    store = _store(state_async)
    router = MCPRouter(cast("PluginHost", host), results=store)
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        saved = await _script(
            session, 'return {text: "stored-value", nested: {id: 7}};', save=True
        )
        assert saved.isError is False
        saved_payload = saved.structuredContent
        assert saved_payload is not None
        result_id = saved_payload["result_id"]
        assert result_id.startswith("res_")
        assert "stored-value" in saved_payload["preview"]
        assert "value" not in saved_payload
        assert await state_async.ttl(RESULT_KEY_PREFIX + result_id) > 0

        used = await session.call_tool(
            "call_tool",
            {
                "tool": "alpha.echo",
                "arguments": {"text": {"$ref": result_id + ".text"}},
            },
        )
        assert used.isError is False
        assert host.calls[-1] == ("alpha", "echo", {"text": "stored-value"})

        called = await session.call_tool(
            "call_tool",
            {
                "tool": "alpha.echo",
                "arguments": {"text": "saved-call"},
                "save": True,
            },
        )
        assert called.isError is False
        assert called.structuredContent is not None
        call_id = called.structuredContent["result_id"]
        ref = await session.call_tool(
            "call_tool",
            {
                "tool": "alpha.echo",
                "arguments": {"text": {"$ref": call_id + ".args.text"}},
            },
        )
        assert ref.isError is False
        assert host.calls[-1] == ("alpha", "echo", {"text": "saved-call"})


async def test_save_result_get_result_and_expired_ref(
    state_async: AsyncStateStore,
) -> None:
    host = _StubHost()
    store = _store(state_async)
    router = MCPRouter(cast("PluginHost", host), results=store)
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        first = await _script(
            session,
            'const id = await saveResult({x: 41}); return await getResult(id);',
        )
        assert first.isError is False
        assert first.structuredContent["value"] == {"x": 41}

        saved = await _script(session, "return 123;", save=True)
        assert saved.structuredContent is not None
        result_id = saved.structuredContent["result_id"]
        await state_async.delete(RESULT_KEY_PREFIX + result_id)
        bad = await session.call_tool(
            "call_tool",
            {
                "tool": "alpha.echo",
                "arguments": {"text": {"$ref": result_id + ".text"}},
            },
        )
        assert bad.isError is True
        assert _text(bad).startswith("[invalid_arguments]")
        assert host.calls == []


async def test_opted_out_plugin_unreachable_from_script(
    state_async: AsyncStateStore,
) -> None:
    async def enabled(slug: str) -> bool:
        return slug != "beta"

    host = _StubHost()
    router = MCPRouter(
        cast("PluginHost", host),
        multiplex_enabled=enabled,
        results=_store(state_async),
    )
    await _mount_echo(router, "alpha")
    await router.mount(
        _runtime(
            [Tool(name="solve", description="", input_schema=EMPTY_SCHEMA)],
            slug="beta",
        )
    )
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await _script(
            session,
            """
            try {
              await callTool("beta.solve", {});
              return "reached";
            } catch (e) {
              return {code: e.code};
            }
            """,
        )
    assert result.isError is False
    assert result.structuredContent["value"] == {"code": "not_found"}
    assert host.calls == []


class _GenHost:
    """Host double that records the generation each dispatch ran against.

    The first call blocks until ``release_first`` is set, so a test can mount a
    replacement runtime between the script's first and second calls without
    relying on a wall-clock race inside JavaScript.
    """

    def __init__(self) -> None:
        self.calls: list[int] = []
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()

    async def call(self, runtime: PluginRuntime, method: str, *args: Any) -> Any:
        name, arguments = args
        self.calls.append(runtime.generation)
        if len(self.calls) == 1:
            self.first_started.set()
            await self.release_first.wait()
        return ToolResult.success(
            {"generation": runtime.generation, "tool": name, "args": arguments}
        )


async def test_plugin_reload_during_script(state_async: AsyncStateStore) -> None:
    host = _GenHost()
    router = MCPRouter(cast("PluginHost", host), results=_store(state_async))
    old = _runtime(
        [Tool(name="echo", description="", input_schema=ECHO_SCHEMA)],
        slug="alpha",
        generation=1,
    )
    assert await router.mount(old) is True
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        task = asyncio.create_task(
            _script(
                session,
                """
                const a = await callTool("alpha.echo", {text: "one"});
                const b = await callTool("alpha.echo", {text: "two"});
                return [a.generation, b.generation];
                """,
            )
        )
        await host.first_started.wait()
        new = _runtime(
            [Tool(name="echo", description="", input_schema=ECHO_SCHEMA)],
            slug="alpha",
            generation=2,
        )
        await router.mount(new)
        host.release_first.set()
        result = await task
    assert result.isError is False
    assert result.structuredContent is not None
    assert result.structuredContent["value"] == [1, 2]


# --- engine-level limit tests ----------------------------------------------


async def test_script_timeout_limit() -> None:
    async def dispatch(name: str, args: Any) -> dict[str, Any]:
        await asyncio.sleep(5)
        return {}

    engine = ScriptEngine(
        dispatch=dispatch,
        results=None,
        limits=ScriptLimits(timeout_seconds=0.3, cpu_seconds=5, max_calls=10),
    )
    with pytest.raises(ScriptFailure) as exc:
        await engine.run('return await callTool("x.y", {});')
    assert exc.value.code == "script_timeout"


async def test_script_cpu_limit() -> None:
    async def dispatch(name: str, args: Any) -> dict[str, Any]:
        return {}

    engine = ScriptEngine(
        dispatch=dispatch,
        results=None,
        limits=ScriptLimits(timeout_seconds=5, cpu_seconds=1, max_calls=10),
    )
    with pytest.raises(ScriptFailure) as exc:
        await engine.run("while (true) {}")
    assert exc.value.code == "script_cpu"


async def test_script_memory_limit() -> None:
    async def dispatch(name: str, args: Any) -> dict[str, Any]:
        return {}

    engine = ScriptEngine(
        dispatch=dispatch,
        results=None,
        limits=ScriptLimits(timeout_seconds=5, cpu_seconds=5, memory_mb=8),
    )
    with pytest.raises(ScriptFailure) as exc:
        await engine.run(
            "const a = []; while (true) { a.push(new Array(100000).fill(1)); }"
        )
    assert exc.value.code == "script_memory"


async def test_script_max_calls_limit() -> None:
    calls: list[str] = []

    async def dispatch(name: str, args: Any) -> dict[str, Any]:
        calls.append(name)
        return {"ok": True}

    engine = ScriptEngine(
        dispatch=dispatch,
        results=None,
        limits=ScriptLimits(max_calls=2),
    )
    with pytest.raises(ScriptFailure) as exc:
        await engine.run(
            'for (let i = 0; i < 3; i++) { await callTool("x.y", {}); } return 1;'
        )
    assert exc.value.code == "script_limit"
    assert calls == ["x.y", "x.y"]


async def test_script_max_concurrent_limit() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def dispatch(name: str, args: Any) -> dict[str, Any]:
        started.set()
        await release.wait()
        return {"ok": True}

    engine = ScriptEngine(
        dispatch=dispatch,
        results=None,
        limits=ScriptLimits(max_concurrent=1, timeout_seconds=5),
    )
    first = asyncio.create_task(engine.run('return await callTool("x.y", {});'))
    await started.wait()
    with pytest.raises(ScriptFailure) as exc:
        await engine.run("return 1;")
    assert exc.value.code == "script_busy"
    release.set()
    await first


async def test_script_stalled_and_bad_ref() -> None:
    async def dispatch(name: str, args: Any) -> dict[str, Any]:
        raise DispatchError("not_found", "No tool.")

    engine = ScriptEngine(dispatch=dispatch, results=None, limits=ScriptLimits())
    with pytest.raises(ScriptFailure) as exc:
        await engine.run("await new Promise(() => {});")
    assert exc.value.code == "script_stalled"
    with pytest.raises(ScriptFailure) as exc2:
        await engine.run('return await callTool("missing", {});')
    assert exc2.value.code == "not_found"
