"""Application factory, HTTP routes and the uvicorn entry point."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from custom_mcp.api.auth import auth_routes
from custom_mcp.api.backup import backup_routes
from custom_mcp.api.errors import (
    error_response,
    http_exception_handler,
    unhandled_exception_handler,
)
from custom_mcp.api.examples import examples_routes
from custom_mcp.api.oauth import oauth_routes
from custom_mcp.api.plugins import plugin_routes
from custom_mcp.auth.base import Authenticator
from custom_mcp.auth.middleware import AuthMiddleware
from custom_mcp.auth.ratelimit import LoginRateLimiter
from custom_mcp.auth.secret import SecretAuthenticator
from custom_mcp.auth.sessions import SessionService
from custom_mcp.backup import BackupService, RestoreService
from custom_mcp.config import Settings, get_settings
from custom_mcp.health import HealthScheduler
from custom_mcp.logging import RequestContextMiddleware, configure_logging, get_logger
from custom_mcp.mcp.results import StateResultStore
from custom_mcp.mcp.router import MCPRouter
from custom_mcp.mcp.scripting import ScriptLimits
from custom_mcp.plugins.host import PluginHost
from custom_mcp.plugins.loader import PluginLoader
from custom_mcp.plugins.logs import PluginLogs
from custom_mcp.plugins.manager import PluginManager
from custom_mcp.resources import read_memory_usage_mb
from custom_mcp.storage.manager import StorageManager
from custom_mcp.storage.state import AsyncStateStore, StateStore, create_state_store

logger = get_logger("main")

STATIC_DIR = Path(__file__).parent / "static"

#: Extra time, on top of ``TOOL_TIMEOUT_SECONDS``, that the router may spend
#: draining a retiring generation. ``MCPRouter`` is built with this margin so a
#: tool call that hits its own cap is still fully drained.
DRAIN_MARGIN_SECONDS = 5.0
#: Time the router allows for a mounted app's lifespan to close after draining.
READY_TIMEOUT_SECONDS = 10.0
#: Time a single plugin's ``shutdown`` hook may take. Must match the
#: ``shutdown_timeout`` the app gives :class:`~custom_mcp.plugins.host.PluginHost`;
#: ``PluginManager`` derives its shared teardown budget (3x this) from the host.
PLUGIN_SHUTDOWN_SECONDS = 5.0
#: Budget for tearing every plugin down at exit. It is shared across all slugs,
#: so it covers a few slow hooks rather than scaling with the plugin count.
PLUGIN_TEARDOWN_SECONDS = 3 * PLUGIN_SHUTDOWN_SECONDS


def connection_drain_seconds(tool_timeout: int) -> float:
    """Bound on uvicorn's wait for open connections, before the lifespan stops.

    This is the phase that lets a legitimate in-flight tool call finish. It also
    stops an idle client holding a streamable-HTTP SSE stream open from blocking
    exit: uvicorn force-closes whatever is left when the budget expires.
    """
    return float(tool_timeout) + DRAIN_MARGIN_SECONDS


def lifespan_shutdown_seconds() -> float:
    """Bound on the lifespan shutdown that runs after connections are drained.

    ``MCPRouter.shutdown`` closes every mounted generation under one shared
    close budget, then ``PluginManager.shutdown_all`` tears the plugins down
    under one shared teardown budget. Both are shared across plugins, so this
    does not scale with the number of installed plugins.
    """
    return READY_TIMEOUT_SECONDS + PLUGIN_TEARDOWN_SECONDS


def graceful_shutdown_seconds(tool_timeout: int) -> float:
    """Upper bound on the whole clean-shutdown sequence (both phases).

    The phases run one after the other, so their bounds add:

    1. uvicorn waits for open connections -- :func:`connection_drain_seconds`;
    2. the lifespan shutdown retires the MCP generations and the plugins --
       :func:`lifespan_shutdown_seconds`.

    The container's ``stop_grace_period`` (``docker-compose.yml``) is sized from
    this value with a margin, so the process exits on its own instead of being
    SIGKILLed mid-write.
    """
    return connection_drain_seconds(tool_timeout) + lifespan_shutdown_seconds()


def _read_static(name: str) -> str:
    return (STATIC_DIR / name).read_text(encoding="utf-8")


async def _close_owned_async(state: AsyncStateStore) -> None:
    """Close an app-owned async state facade, never masking the original error."""
    try:
        await state.aclose()
    except Exception:
        logger.warning("error closing async state store")


def _close_owned_sync(state: StateStore) -> None:
    """Close an app-owned SQLite state store, always attempted after the async one."""
    try:
        state.close()
    except Exception:
        logger.warning("error closing state store")


async def _settle(coro: Coroutine[Any, Any, Any]) -> tuple[Any, bool]:
    """Run ``coro`` to completion even while the caller is being cancelled.

    Returns ``(result, was_cancelled)``. ``was_cancelled`` records whether an
    external cancellation was observed while waiting, so the caller can finish
    every owned cleanup step and then re-raise instead of swallowing it.
    """
    task = asyncio.ensure_future(coro)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            return result, cancelled
        except asyncio.CancelledError:
            # Record the observed external cancellation *before* the done-check:
            # a cancel delivered coincident with the inner task finishing must
            # still propagate, never be swallowed as a clean result.
            cancelled = True
            if task.done():
                return task.result(), cancelled
            continue


async def dashboard(request: Request) -> Response:
    """Serve the authenticated dashboard shell."""
    return HTMLResponse(_read_static("index.html"))


async def login_page(request: Request) -> Response:
    """Serve the login page shell."""
    return HTMLResponse(_read_static("login.html"))


async def healthz(request: Request) -> Response:
    """Report health, verifying SQLite state connectivity."""
    state: AsyncStateStore = request.app.state.state_async
    try:
        ok = await state.ping()
    except Exception:
        logger.warning("state_health_check_failed", exc_info=True)
        return error_response(503, "unavailable", "State storage is unavailable.")
    if not ok:
        return error_response(503, "unavailable", "State storage is unavailable.")
    return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})


def _routes(mcp_router: MCPRouter) -> list[Route | Mount]:
    return [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/login", login_page, methods=["GET"]),
        Route("/", dashboard, methods=["GET"]),
        *auth_routes,
        *plugin_routes,
        *backup_routes,
        *examples_routes,
        # The public OAuth callback must precede the ``/mcp`` catchall so a
        # provider callback is never dispatched as MCP traffic.
        *oauth_routes,
        # The MCP router is a raw ASGI app mounted once at ``/mcp``; it resolves
        # ``{slug}`` itself and forwards to the matching FastMCP app. Bearer auth
        # is enforced by ``AuthMiddleware`` before any MCP path reaches here.
        Mount("/mcp", app=mcp_router, name="mcp"),
        Mount("/static", app=StaticFiles(directory=STATIC_DIR), name="static"),
    ]


async def _idle_loop(manager: PluginManager, idle_seconds: float) -> None:
    """Unload idle plugin instances periodically without dropping cached tools."""
    interval = max(1.0, min(60.0, idle_seconds / 2.0))
    while True:
        await asyncio.sleep(interval)
        try:
            await manager.unload_idle(idle_seconds)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("plugin_idle_sweep_failed", exc_info=True)


async def _cleanup_loop(state: AsyncStateStore) -> None:
    """Periodically remove expired rows and enforce result caps."""
    while True:
        await asyncio.sleep(60)
        try:
            await state.cleanup_expired()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("state_cleanup_failed", exc_info=True)


def _configured_uvicorn_workers() -> int:
    """Return a configured worker count from argv or the environment (default 1)."""
    workers = 1
    env_value = os.environ.get("WEB_CONCURRENCY") or os.environ.get("UVICORN_WORKERS")
    if env_value:
        with suppress(ValueError):
            workers = max(workers, int(env_value))
    argv = sys.argv[1:]
    for index, token in enumerate(argv):
        if token in ("--workers", "-w") and index + 1 < len(argv):
            with suppress(ValueError):
                workers = max(workers, int(argv[index + 1]))
        elif token.startswith("--workers="):
            with suppress(ValueError):
                workers = max(workers, int(token.split("=", 1)[1]))
    return workers


def create_app(
    *,
    settings: Settings | None = None,
    state_async: AsyncStateStore | None = None,
    state_sync: StateStore | None = None,
    authenticator: Authenticator | None = None,
    plugin_host: PluginHost | None = None,
    plugin_loader: PluginLoader | None = None,
    plugin_storage: StorageManager | None = None,
    plugin_logs: PluginLogs | None = None,
    mcp_router: MCPRouter | None = None,
) -> Starlette:
    """Build the ASGI application.

    Settings, the SQLite state store and the plugin runtime collaborators can
    be injected for tests. Stores created here are owned by the app and closed
    on shutdown; injected ones are not. A ``PluginHost`` created here owns its
    thread pool and is closed on shutdown; an injected host owns its own. An
    ``mcp_router`` may be injected; otherwise one is built around the host.
    """
    if _configured_uvicorn_workers() > 1:
        raise RuntimeError(
            "Custom MCP supports exactly one uvicorn worker and one app instance"
        )
    resolved = settings if settings is not None else get_settings()
    # The master key is read exactly once; plugin code (trusted in-process code)
    # must not be able to find it in the environment afterwards.
    os.environ.pop("CREDENTIALS_MASTER_KEY", None)
    owns_sync = state_sync is None and state_async is None
    if state_sync is None:
        if state_async is not None:
            sync_state = state_async.sync
        else:
            sync_state = create_state_store(
                resolved.DATA_DIR,
                master_key=resolved.CREDENTIALS_MASTER_KEY,
                result_max_bytes=resolved.RESULT_TOTAL_MAX_MB * 1024 * 1024,
            )
    else:
        sync_state = state_sync
    async_state = (
        state_async if state_async is not None else AsyncStateStore(sync_state)
    )
    try:
        sync_state.verify_credentials()
    except Exception:
        if owns_sync:
            sync_state.close()
        raise
    if plugin_loader is not None and plugin_host is None:
        raise ValueError(
            "plugin_loader requires an explicit plugin_host to avoid an orphaned executor"
        )
    owns_host = plugin_host is None

    sessions = SessionService(
        async_state,
        ttl_seconds=resolved.session_ttl_seconds,
        cookie_secure=resolved.COOKIE_SECURE,
    )
    auth = authenticator if authenticator is not None else SecretAuthenticator(
        resolved.MCP_SECRET, resolved.DASHBOARD_PASS, sessions
    )
    limiter = LoginRateLimiter()

    logs = plugin_logs if plugin_logs is not None else PluginLogs(sync_state, async_state)
    storage = (
        plugin_storage
        if plugin_storage is not None
        else StorageManager(sync_state, async_state)
    )
    host = (
        plugin_host
        if plugin_host is not None
        else PluginHost(
            worker_threads=resolved.WORKER_THREADS,
            per_plugin_concurrency=resolved.PER_PLUGIN_CONCURRENCY,
            call_timeout=resolved.PLUGIN_CALL_TIMEOUT_SECONDS,
            tool_timeout=resolved.TOOL_TIMEOUT_SECONDS,
            shutdown_timeout=5.0,
            log=logs.write,
            max_tool_calls=resolved.MAX_TOOL_CALLS,
            tool_queue_max=resolved.TOOL_QUEUE_MAX,
            tool_queue_wait_seconds=float(resolved.TOOL_QUEUE_WAIT_SECONDS),
        )
    )
    loader = (
        plugin_loader
        if plugin_loader is not None
        else PluginLoader(
            host,
            load_timeout=float(resolved.PLUGIN_CALL_TIMEOUT_SECONDS),
            sanitize_error=logs.redact,
            log=logs.write,
        )
    )
    plugin_manager = PluginManager(
        async_state,
        data_dir=resolved.DATA_DIR,
        max_plugin_zip_bytes=resolved.MAX_PLUGIN_ZIP_MB * 1024 * 1024,
        base_url=resolved.BASE_URL,
        host=host,
        loader=loader,
        storage=storage,
        logs=logs,
        per_plugin_concurrency=resolved.PER_PLUGIN_CONCURRENCY,
    )
    def _over_memory_limit() -> bool:
        return read_memory_usage_mb() > float(resolved.MEMORY_SOFT_LIMIT_MB)

    async def _relieve_memory() -> bool:
        if not _over_memory_limit():
            return True
        await plugin_manager.unload_idle(force=True)
        return not _over_memory_limit()

    if plugin_host is None and hasattr(host, "set_memory_guard"):
        host.set_memory_guard(_over_memory_limit, _relieve_memory)

    router = (
        mcp_router
        if mcp_router is not None
        else MCPRouter(
            host,
            # The drain before a swap must outlast any legitimate in-flight tool
            # call so its writes land before the old generation is sealed and the
            # replacement snapshots storage (see ``MCPRouter.drain``). The host
            # already caps a call at ``TOOL_TIMEOUT_SECONDS``; allow a small
            # margin so a call that hits that cap is fully drained too. The budget
            # is charged once per generation, and ``shutdown`` shares a single
            # budget across every mounted generation, so the total stays bounded.
            drain_timeout=float(resolved.TOOL_TIMEOUT_SECONDS) + DRAIN_MARGIN_SECONDS,
            ready_timeout=READY_TIMEOUT_SECONDS,
            secret_strings=logs.redaction_strings,
            redact=logs.redact_secrets,
            # Let the root ``/mcp`` multiplexer honour each plugin's opt-out
            # flag. The callable reads live Redis metadata per request.
            multiplex_enabled=plugin_manager.multiplex_enabled,
            results=StateResultStore(
                async_state,
                ttl_seconds=resolved.RESULT_TTL_SECONDS,
                max_bytes=resolved.RESULT_MAX_KB * 1024,
                files_dir=str(Path(resolved.DATA_DIR) / "results"),
            ),
            script_limits=ScriptLimits(
                timeout_seconds=resolved.SCRIPT_TIMEOUT_SECONDS,
                cpu_seconds=resolved.SCRIPT_CPU_SECONDS,
                memory_mb=resolved.SCRIPT_MEMORY_MB,
                max_calls=resolved.SCRIPT_MAX_CALLS,
                max_concurrent=resolved.SCRIPT_MAX_CONCURRENT,
            ),
            ensure_loaded=plugin_manager.ensure_loaded,
            memory_guard=_relieve_memory,
        )
    )
    backup_service = BackupService(plugin_manager, sync_state)
    restore_service = RestoreService(plugin_manager, storage, host, state_sync=sync_state)
    health_scheduler = HealthScheduler(
        plugin_manager,
        host,
        interval=resolved.PING_INTERVAL_SECONDS,
        timeout=resolved.PING_TIMEOUT_SECONDS,
        threshold=resolved.PING_FAIL_THRESHOLD,
    )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        cleanup_task: asyncio.Task[None] | None = None
        idle_task: asyncio.Task[None] | None = None
        lock_acquired = False
        try:
            sync_state.acquire_instance_lock()
            lock_acquired = True
            try:
                ok = await async_state.ping()
            except Exception:
                logger.error("startup state check failed")
                raise
            if not ok:
                raise RuntimeError("state store ping returned a falsy result")
            if os.environ.get("REDIS_URL") and await async_state.is_empty():
                logger.warning(
                    "legacy_redis_settings_detected",
                    extra={
                        "extra_fields": {
                            "message": (
                                "REDIS_URL is set but this version stores state in "
                                "SQLite. Before upgrading, download a backup from the "
                                "old version and restore it into the new version; see "
                                "docs/DEPLOYMENT.md."
                            )
                        }
                    },
                )
            await async_state.cleanup_expired()
            await plugin_manager.startup()
            # Keep the router in sync with live lifecycle changes from here on,
            # then mount every runtime the manager already loaded during startup
            # (the hook is installed afterwards so startup does not double-mount).
            plugin_manager.on_runtime_change = router.on_runtime_change
            plugin_manager.on_runtime_drain = router.drain
            for summary in await plugin_manager.summaries():
                slug = summary.get("slug")
                if not isinstance(slug, str):
                    continue
                runtime = plugin_manager.runtime_for(slug)
                if runtime is not None:
                    await router.mount(runtime)
            await health_scheduler.start()
            cleanup_task = asyncio.create_task(
                _cleanup_loop(async_state), name="custom-mcp-cleanup"
            )
            idle_task = asyncio.create_task(
                _idle_loop(plugin_manager, float(resolved.PLUGIN_IDLE_SECONDS)),
                name="custom-mcp-idle",
            )
            logger.info("startup complete")
            yield
        finally:
            # Shut down in an order that keeps the total time bounded: retire
            # every mounted MCP generation first, under one shared drain + close
            # budget (``MCPRouter.shutdown``), so an open streamable-HTTP SSE
            # stream or a hung POST cannot multiply the budget by the number of
            # plugins. Then tear the plugins down -- their apps are already gone,
            # so each ``unmount`` is a no-op and pays no second drain. Finally
            # close only the host executor this app owns, then the owned Redis
            # clients. Cleanup settles to completion even if the lifespan task is
            # being cancelled, and a pending cancellation is re-raised after the
            # remaining steps rather than swallowed.
            cancelled: BaseException | None = None
            # Stop health pings and cleanup before plugins are torn down so no
            # background task can race shutdown or run after the host closes.
            for background in (cleanup_task, idle_task):
                if background is not None:
                    background.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await background
            try:
                _, was = await _settle(health_scheduler.stop())
                if was and cancelled is None:
                    cancelled = asyncio.CancelledError()
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
            except Exception:
                logger.warning("error stopping health scheduler")
            try:
                _, was = await _settle(router.shutdown())
                if was and cancelled is None:
                    cancelled = asyncio.CancelledError()
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
            except Exception:
                logger.warning("error shutting down mcp router")
            try:
                _, was = await _settle(plugin_manager.shutdown_all())
                if was and cancelled is None:
                    cancelled = asyncio.CancelledError()
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
            except Exception:
                logger.warning("error shutting down plugins")
            if owns_host:
                try:
                    _, was = await _settle(host.aclose())
                    if was and cancelled is None:
                        cancelled = asyncio.CancelledError()
                except asyncio.CancelledError as exc:
                    cancelled = cancelled or exc
                except Exception:
                    logger.warning("error closing plugin host")
            if owns_sync:
                try:
                    _, was = await _settle(_close_owned_async(async_state))
                    if was and cancelled is None:
                        cancelled = asyncio.CancelledError()
                except asyncio.CancelledError as exc:
                    cancelled = cancelled or exc
                _close_owned_sync(sync_state)
            elif lock_acquired:
                sync_state.release_instance_lock()
            if cancelled is not None:
                raise cancelled

    app = Starlette(
        routes=_routes(router),
        lifespan=lifespan,
        exception_handlers={
            HTTPException: http_exception_handler,
            Exception: unhandled_exception_handler,
        },
    )
    app.state.settings = resolved
    app.state.state_async = async_state
    app.state.state_sync = sync_state
    app.state.sessions = sessions
    app.state.authenticator = auth
    app.state.login_rate_limiter = limiter
    app.state.plugin_manager = plugin_manager
    app.state.plugin_host = host
    app.state.plugin_loader = loader
    app.state.plugin_storage = storage
    app.state.plugin_logs = logs
    app.state.mcp_router = router
    app.state.backup = backup_service
    app.state.restore = restore_service
    app.state.health = health_scheduler

    app.add_middleware(AuthMiddleware, settings=resolved, authenticator=auth)
    app.add_middleware(RequestContextMiddleware)
    return app


def run() -> None:
    """Console-script entry point: configure logging and serve with uvicorn."""
    import uvicorn

    if _configured_uvicorn_workers() > 1:
        raise RuntimeError(
            "Custom MCP supports exactly one uvicorn worker and one app instance"
        )
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)
    app = create_app(settings=settings)
    uvicorn.run(
        app,
        workers=1,
        host=settings.HOST,
        port=settings.PORT,
        log_config=None,
        access_log=False,
        log_level=settings.LOG_LEVEL.lower(),
        # Bound the graceful wait so a client holding an SSE stream open cannot
        # keep the process alive past the container's stop grace period.
        timeout_graceful_shutdown=int(
            graceful_shutdown_seconds(settings.TOOL_TIMEOUT_SECONDS)
        ),
    )


__all__ = [
    "DRAIN_MARGIN_SECONDS",
    "PLUGIN_SHUTDOWN_SECONDS",
    "READY_TIMEOUT_SECONDS",
    "create_app",
    "dashboard",
    "graceful_shutdown_seconds",
    "healthz",
    "login_page",
    "run",
]
