"""Wire tests for the root ``/mcp`` multiplexer (search/call/run_script).

Requests are driven through a real ``mcp`` streamable-HTTP client bound to the
router with an injected ``httpx.AsyncClient`` factory, exactly like
``tests/mcp/test_router.py``. The host is a deterministic in-loop double, so a
call can be asserted against the exact ``(slug, tool, arguments)`` it received.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

import httpx
import pytest
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import CallToolResult
from starlette.applications import Starlette
from starlette.routing import Mount

from custom_mcp.mcp.router import MCPRouter
from custom_mcp.plugins.host import PluginCallError, PluginHost
from custom_mcp.plugins.manifest import Manifest
from custom_mcp.plugins.runtime import LoadState, PluginRuntime
from mcp import ClientSession
from mcp_plugin_sdk import (
    AuthMode,
    ConnectResult,
    MCPPlugin,
    PluginContext,
    Status,
    Tool,
    ToolResult,
)

BASE_URL = "https://mcp.example.com"

ECHO_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}

EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


class _Storage:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.data[key] = value

    def delete(self, key: str) -> bool:
        return self.data.pop(key, None) is not None

    def list_keys(self, prefix: str = "") -> list[str]:
        return sorted(key for key in self.data if key.startswith(prefix))


class _Plugin(MCPPlugin):
    """A plugin whose methods must never be reached (the host double runs)."""

    def auth_methods(self) -> list[AuthMode]:
        return [AuthMode.NONE]

    def list_tools(self) -> list[Tool]:
        return []

    def connect(self) -> ConnectResult:
        return ConnectResult(status=Status.NOT_CONNECTED)

    def ping(self) -> Status:
        return Status.NOT_CONNECTED

    def invoke_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("multiplexer bypassed the host and called the plugin")


class _StubHost:
    """Deterministic in-loop host double; optionally raises a plugin failure."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.failure: PluginCallError | None = None

    async def call(self, runtime: PluginRuntime, method: str, *args: Any) -> Any:
        if method != "invoke_tool":
            raise AssertionError(f"unexpected host call: {method}")
        name, arguments = args
        self.calls.append((runtime.slug, name, arguments))
        if self.failure is not None:
            raise self.failure
        return ToolResult.success(
            {"slug": runtime.slug, "tool": name, "args": arguments}
        )


class _GatedHost(_StubHost):
    """Host double whose ``invoke_tool`` blocks until ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def call(self, runtime: PluginRuntime, method: str, *args: Any) -> Any:
        self.started.set()
        await self.release.wait()
        return await super().call(runtime, method, *args)


def _context(slug: str) -> PluginContext:
    return PluginContext(
        slug=slug,
        storage=_Storage(),
        secrets=_Storage(),
        log=lambda level, message: None,
        callback_url=f"{BASE_URL}/mcp/{slug}/oauth/callback",
    )


def _manifest(slug: str) -> Manifest:
    return Manifest(
        name=slug,
        version="1.0.0",
        entry="plugin:Plugin",
        auth_modes=(AuthMode.NONE,),
        display_name=slug,
        description="",
    )


def _runtime(
    tools: list[Tool],
    *,
    slug: str = "demo",
    generation: int = 0,
    status: Status = Status.CONNECTED,
) -> PluginRuntime:
    context = _context(slug)
    return PluginRuntime(
        slug=slug,
        manifest=_manifest(slug),
        context=context,
        lock=asyncio.Lock(),
        sem=asyncio.Semaphore(4),
        generation=generation,
        load_state=LoadState.LOADED,
        instance=_Plugin(context),
        tools=tools,
        status=status,
    )


def _app(router: MCPRouter) -> Starlette:
    return Starlette(routes=[Mount("/mcp", app=router)])


def _client_factory(transport: httpx.ASGITransport) -> Callable[..., httpx.AsyncClient]:
    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {"transport": transport, "base_url": BASE_URL}
        if headers is not None:
            kwargs["headers"] = headers
        if timeout is not None:
            kwargs["timeout"] = timeout
        if auth is not None:
            kwargs["auth"] = auth
        return httpx.AsyncClient(**kwargs)

    return factory


@asynccontextmanager
async def _wire(app: Starlette, path: str) -> AsyncIterator[ClientSession]:
    transport = httpx.ASGITransport(app=app)
    url = f"{BASE_URL}{path}"
    async with streamablehttp_client(
        url, httpx_client_factory=_client_factory(transport)
    ) as (read, write, _), ClientSession(read, write) as session:
        yield session


def _text(result: CallToolResult) -> str:
    for block in result.content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            return text
    raise AssertionError("tool result had no text content block")


async def _mount_echo(router: MCPRouter, slug: str = "alpha") -> PluginRuntime:
    runtime = _runtime(
        [Tool(name="echo", description="Echo text.", input_schema=ECHO_SCHEMA)],
        slug=slug,
    )
    assert await router.mount(runtime) is True
    return runtime


# --- initialize: exactly two meta-tools -------------------------------------


@pytest.mark.parametrize("path", ["/mcp/", "/mcp"])
async def test_initialize_exposes_exactly_three_tools(path: str) -> None:
    router = MCPRouter(cast("PluginHost", _StubHost()))
    app = _app(router)
    async with _wire(app, path) as session:
        init = await session.initialize()
        assert init.serverInfo.name == "custom-mcp"
        tools = {tool.name for tool in (await session.list_tools()).tools}
    assert tools == {"search_tool", "call_tool", "run_script"}


# --- search_tool ------------------------------------------------------------


async def test_search_loose_matching_and_exact_schema() -> None:
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host))
    await router.mount(
        _runtime(
            [Tool(name="echo", description="Echo text.", input_schema=ECHO_SCHEMA)],
            slug="alpha",
        )
    )
    await router.mount(
        _runtime(
            [
                Tool(
                    name="summarize",
                    description="Summarize a document.",
                    input_schema=ECHO_SCHEMA,
                )
            ],
            slug="beta",
        )
    )
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await session.call_tool("search_tool", {"query": "echo"})

    assert result.isError is False
    payload = result.structuredContent
    assert payload is not None
    assert [hit["name"] for hit in payload["tools"]] == ["alpha.echo"]
    hit = payload["tools"][0]
    assert hit["plugin"] == "alpha"
    assert hit["tool"] == "echo"
    assert hit["description"] == "Echo text."
    assert hit["parameters"] == ECHO_SCHEMA
    assert hit["required"] == ["text"]
    assert payload["total"] == 1


async def test_search_pagination() -> None:
    tools = [
        Tool(name=f"tool_{index:02d}", description="", input_schema=EMPTY_SCHEMA)
        for index in range(23)
    ]
    router = MCPRouter(cast("PluginHost", _StubHost()))
    await router.mount(_runtime(tools, slug="big"))
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        page1 = (
            await session.call_tool("search_tool", {"query": ""})
        ).structuredContent
        page2 = (
            await session.call_tool("search_tool", {"query": "", "page": 2})
        ).structuredContent
        page3 = (
            await session.call_tool("search_tool", {"query": "", "page": 3})
        ).structuredContent

    assert page1 is not None and page2 is not None and page3 is not None
    assert page1["total"] == 23
    assert page1["total_pages"] == 3
    assert page1["page_size"] == 10
    assert len(page1["tools"]) == 10
    assert page1["has_more"] is True
    assert len(page2["tools"]) == 10
    assert page2["has_more"] is True
    assert len(page3["tools"]) == 3
    assert page3["has_more"] is False


# --- call_tool --------------------------------------------------------------


async def test_call_tool_qualified_name() -> None:
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host))
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await session.call_tool(
            "call_tool", {"tool": "alpha.echo", "arguments": {"text": "hi"}}
        )

    assert result.isError is False
    assert host.calls == [("alpha", "echo", {"text": "hi"})]
    assert result.structuredContent == {
        "slug": "alpha",
        "tool": "echo",
        "args": {"text": "hi"},
    }


async def test_call_tool_bare_ambiguous_and_unknown() -> None:
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host))
    await router.mount(
        _runtime(
            [
                Tool(name="echo", description="", input_schema=ECHO_SCHEMA),
                Tool(name="unique", description="", input_schema=EMPTY_SCHEMA),
            ],
            slug="alpha",
        )
    )
    await router.mount(
        _runtime(
            [Tool(name="echo", description="", input_schema=ECHO_SCHEMA)],
            slug="beta",
        )
    )
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        unique = await session.call_tool(
            "call_tool", {"tool": "unique", "arguments": {}}
        )
        ambiguous = await session.call_tool("call_tool", {"tool": "echo"})
        unknown = await session.call_tool("call_tool", {"tool": "nope"})

    assert unique.isError is False
    assert host.calls == [("alpha", "unique", {})]

    assert ambiguous.isError is True
    ambiguous_text = _text(ambiguous)
    assert ambiguous_text.startswith("[not_found]")
    assert "alpha.echo" in ambiguous_text
    assert "beta.echo" in ambiguous_text

    assert unknown.isError is True
    assert _text(unknown).startswith("[not_found]")


async def test_call_tool_invalid_arguments_never_calls_host() -> None:
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host))
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await session.call_tool(
            "call_tool", {"tool": "alpha.echo", "arguments": {}}
        )

    assert result.isError is True
    text = _text(result)
    assert text.startswith(
        "[invalid_arguments] Invalid arguments for tool 'alpha.echo':"
    )
    assert host.calls == []


async def test_call_tool_not_connected() -> None:
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host))
    runtime = _runtime(
        [Tool(name="echo", description="", input_schema=ECHO_SCHEMA)],
        slug="alpha",
        status=Status.NOT_CONNECTED,
    )
    assert await router.mount(runtime) is True
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await session.call_tool(
            "call_tool", {"tool": "alpha.echo", "arguments": {"text": "hi"}}
        )

    assert result.isError is True
    assert _text(result) == (
        "[not_connected] Plugin 'alpha' is not connected. "
        "Reconnect it in the dashboard."
    )
    assert host.calls == []


async def test_call_tool_plugin_failure_is_redacted() -> None:
    secret = "super-secret-token"
    host = _StubHost()
    host.failure = PluginCallError(
        "exception", f"Upstream rejected Bearer {secret}"
    )
    router = MCPRouter(
        cast("PluginHost", host),
        secret_strings=_secrets(secret),
        redact=_redact,
    )
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await session.call_tool(
            "call_tool", {"tool": "alpha.echo", "arguments": {"text": "hi"}}
        )

    assert result.isError is True
    text = _text(result)
    assert text.startswith("[exception]")
    assert secret not in text
    assert "***" in text


def _secrets(secret: str) -> Callable[[str], Any]:
    async def provider(slug: str) -> tuple[str, ...]:
        return (secret,)

    return provider


def _redact(text: str, secrets: Any) -> str:
    for secret in secrets:
        text = text.replace(secret, "***")
    return text


# --- coexistence with per-slug endpoints -----------------------------------


async def test_per_slug_endpoint_still_works() -> None:
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host))
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/alpha/") as session:
        await session.initialize()
        tools = {tool.name for tool in (await session.list_tools()).tools}
        result = await session.call_tool("echo", {"text": "hi"})

    assert tools == {"echo"}
    assert result.isError is False
    assert result.structuredContent == {
        "slug": "alpha",
        "tool": "echo",
        "args": {"text": "hi"},
    }


# --- enable/disable filtering ----------------------------------------------


async def test_multiplexed_call_is_drained_before_generation_retirement() -> None:
    """A mux call in flight must hold the target generation open for a swap.

    The multiplexer dispatches directly through the host, so it must count the
    call against the target slug's generation; otherwise a reload could seal the
    runtime while the call is still writing.
    """
    host = _GatedHost()
    router = MCPRouter(cast("PluginHost", host), drain_timeout=2.0)
    alpha = _runtime(
        [Tool(name="echo", description="", input_schema=ECHO_SCHEMA)],
        slug="alpha",
        generation=1,
    )
    assert await router.mount(alpha) is True
    app = _app(router)

    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        call = asyncio.create_task(
            session.call_tool(
                "call_tool", {"tool": "alpha.echo", "arguments": {"text": "x"}}
            )
        )
        await host.started.wait()

        beta = _runtime(
            [Tool(name="echo", description="", input_schema=ECHO_SCHEMA)],
            slug="alpha",
            generation=2,
        )
        swap = asyncio.create_task(router.mount(beta))
        for _ in range(100):
            if router.current("alpha") is beta:
                break
            await asyncio.sleep(0)

        assert router.current("alpha") is beta
        assert swap.done() is False
        assert alpha.mounted is not None
        assert alpha.mounted.task.done() is False

        host.release.set()
        await swap
        result = await call

    assert result.isError is False
    assert alpha.mounted.task.done() is True


class _GatedSecrets:
    """Secret provider that blocks so a test can observe the capture window."""

    def __init__(self, secret: str = "s3cret-token") -> None:
        self.secret = secret
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, slug: str) -> tuple[str, ...]:
        self.started.set()
        await self.release.wait()
        return (self.secret,)


async def test_call_is_counted_before_secret_capture_await() -> None:
    """The in-flight count must be taken before any await after resolution.

    Otherwise a reload could drain (seeing zero), seal the runtime, and only
    then let the multiplexed call run against a torn-down generation.
    """
    secrets = _GatedSecrets()
    router = MCPRouter(
        cast("PluginHost", _StubHost()),
        drain_timeout=2.0,
        secret_strings=secrets,
        redact=_redact,
    )
    alpha = _runtime(
        [Tool(name="echo", description="", input_schema=ECHO_SCHEMA)], slug="alpha"
    )
    assert await router.mount(alpha) is True
    app = _app(router)

    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        call = asyncio.create_task(
            session.call_tool(
                "call_tool", {"tool": "alpha.echo", "arguments": {"text": "hi"}}
            )
        )
        await secrets.started.wait()

        assert alpha.mounted is not None
        assert alpha.mounted.inflight > 0
        # A concurrent drain must wait for the call, not return immediately.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(router.drain("alpha"), timeout=0.1)

        secrets.release.set()
        result = await call

    assert result.isError is False


class _GatedEnabled:
    """Enabled-provider double that blocks so a test can unmount meanwhile."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, slug: str) -> bool:
        self.started.set()
        await self.release.wait()
        return True


async def test_catalog_snapshot_is_taken_after_enabled_await() -> None:
    """A plugin unmounted during the enabled lookup must not be dispatched.

    The final catalog snapshot is taken after every await, so a generation that
    disappeared while the flags were being read is never used.
    """
    enabled = _GatedEnabled()
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host), multiplex_enabled=enabled)
    await _mount_echo(router)
    app = _app(router)

    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        call = asyncio.create_task(
            session.call_tool(
                "call_tool", {"tool": "alpha.echo", "arguments": {"text": "hi"}}
            )
        )
        await enabled.started.wait()
        await router.unmount("alpha")
        enabled.release.set()
        result = await call

    assert result.isError is True
    assert _text(result).startswith("[not_found]")
    assert host.calls == []


async def test_disabled_plugin_is_hidden_and_reenabled() -> None:
    enabled = {"alpha": True, "beta": False}

    async def provider(slug: str) -> bool:
        return enabled[slug]

    host = _StubHost()
    router = MCPRouter(
        cast("PluginHost", host), multiplex_enabled=provider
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
        listing = (
            await session.call_tool("search_tool", {"query": ""})
        ).structuredContent
        hidden = await session.call_tool("call_tool", {"tool": "beta.solve"})

    assert listing is not None
    assert [hit["name"] for hit in listing["tools"]] == ["alpha.echo"]
    assert hidden.isError is True
    hidden_text = _text(hidden)
    assert hidden_text.startswith("[not_found]")
    assert "No tool named 'beta.solve' is available." in hidden_text

    enabled["beta"] = True
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        listing = (
            await session.call_tool("search_tool", {"query": "solve"})
        ).structuredContent
        restored = await session.call_tool(
            "call_tool", {"tool": "beta.solve", "arguments": {}}
        )

    assert listing is not None
    assert [hit["name"] for hit in listing["tools"]] == ["beta.solve"]
    assert restored.isError is False


async def test_enabled_provider_failure_keeps_plugin_visible() -> None:
    async def provider(slug: str) -> bool:
        raise RuntimeError("redis blip")

    router = MCPRouter(
        cast("PluginHost", _StubHost()), multiplex_enabled=provider
    )
    await _mount_echo(router)
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        listing = (
            await session.call_tool("search_tool", {"query": "echo"})
        ).structuredContent

    assert listing is not None
    assert [hit["name"] for hit in listing["tools"]] == ["alpha.echo"]


# --- shutdown ---------------------------------------------------------------


async def test_shutdown_retires_multiplexer_owner_task() -> None:
    router = MCPRouter(cast("PluginHost", _StubHost()))
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        task = router.multiplexer_task
        assert task is not None
        assert task.done() is False

    await router.shutdown()
    assert task.done() is True
    assert router.multiplexer_task is None


async def test_search_tolerates_natural_language_filler_tokens() -> None:
    host = _StubHost()
    router = MCPRouter(cast("PluginHost", host))
    await router.mount(
        _runtime(
            [
                Tool(
                    name="list_messages",
                    description=(
                        "List message ids in the mailbox/inbox matching an "
                        "optional Gmail search query."
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {"q": {"type": "string"}},
                    },
                ),
                Tool(
                    name="list_labels",
                    description="List the mailbox labels.",
                    input_schema=EMPTY_SCHEMA,
                ),
            ],
            slug="gmail",
        )
    )
    await router.mount(
        _runtime(
            [
                Tool(
                    name="search_issues",
                    description="Search repository issues.",
                    input_schema=EMPTY_SCHEMA,
                )
            ],
            slug="github",
        )
    )
    app = _app(router)
    async with _wire(app, "/mcp/") as session:
        await session.initialize()
        result = await session.call_tool(
            "search_tool",
            {"query": "gmail list messages inbox search", "page_size": 30},
        )

    assert result.isError is False
    payload = result.structuredContent
    assert payload is not None
    names = [hit["name"] for hit in payload["tools"]]
    assert names[0] == "gmail.list_messages"
    assert "github.search_issues" not in names
    assert payload["total"] >= 1
