"""Per-account health checks with a slow jittered timer.

The timer (default 900 seconds) checks one account at a time with a bounded
timeout. Status, failure counters and last-ping time are stored per account, so
a failure on one account never changes another. Cycles never overlap.
"""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime
from typing import Any

from custom_mcp.accounts import account_context
from custom_mcp.logging import get_logger
from custom_mcp.plugins.host import PluginCallError, PluginHost
from custom_mcp.plugins.manager import PluginManager
from custom_mcp.plugins.runtime import LoadState, PluginRuntime
from mcp_plugin_sdk import Status

logger = get_logger("health")

_PINGABLE_STATUSES = frozenset({Status.CONNECTED.value, Status.AUTH_EXPIRED.value})
_PING_TIMEOUT_MESSAGE = "Plugin health check failed."


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat()


def _as_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


class HealthScheduler:
    def __init__(
        self,
        manager: PluginManager,
        host: PluginHost,
        *,
        interval: float,
        timeout: float,
        threshold: int,
    ) -> None:
        if interval <= 0 or timeout <= 0:
            raise ValueError("health interval and timeout must be positive")
        if threshold < 1:
            raise ValueError("health failure threshold must be positive")
        self._manager = manager
        self._host = host
        self._interval = interval
        self._timeout = timeout
        self._threshold = threshold
        self._task: asyncio.Task[None] | None = None
        self._cycle_lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def interval(self) -> float:
        return self._interval

    @property
    def timeout(self) -> float:
        return self._timeout

    @property
    def threshold(self) -> int:
        return self._threshold

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="custom-mcp-health")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return
        except Exception:
            logger.warning("health_scheduler_failed", exc_info=True)

    async def _loop(self) -> None:
        while True:
            jitter = self._interval * random.uniform(0.85, 1.15)
            await asyncio.sleep(max(0.005, jitter))
            try:
                await self.run_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("health_cycle_failed", exc_info=True)

    async def run_cycle(self) -> None:
        """Check every eligible account sequentially, one at a time."""
        if self._cycle_lock.locked():
            return
        async with self._cycle_lock:
            runtimes = self._manager.loaded_runtimes()
            for runtime in runtimes:
                accounts = await self._accounts_for(runtime)
                for account in accounts:
                    account_id = str(account.get("id") or "default")
                    if account.get("status") not in _PINGABLE_STATUSES:
                        continue
                    try:
                        await asyncio.wait_for(
                            self._ping_one(runtime, account_id),
                            timeout=self._timeout + 1.0,
                        )
                    except asyncio.CancelledError:
                        raise
                    except (TimeoutError, Exception):
                        logger.warning(
                            "health_ping_failed",
                            extra={
                                "extra_fields": {
                                    "slug": runtime.slug,
                                    "account": account_id,
                                }
                            },
                            exc_info=True,
                        )

    async def _accounts_for(
        self, runtime: PluginRuntime
    ) -> list[dict[str, Any]]:
        if hasattr(self._manager, "list_accounts"):
            rows = await self._manager.list_accounts(runtime.slug)
            if rows is not None:
                return [dict(row) for row in rows]
        health = await self._read_health(runtime.slug, "default")
        return [{"id": "default", "status": health.get("status")}]

    async def _read_health(self, slug: str, account_id: str) -> dict[str, Any]:
        try:
            return await self._manager.read_health(slug, account_id=account_id)
        except TypeError:
            return await self._manager.read_health(slug)

    async def _apply_health(
        self,
        slug: str,
        *,
        status: Status | str,
        fail_count: int,
        transient_error_count: int,
        last_ping_at: str | None,
        last_error: str | None,
        account_id: str,
    ) -> None:
        try:
            await self._manager.apply_health(
                slug,
                status=status,
                fail_count=fail_count,
                transient_error_count=transient_error_count,
                last_ping_at=last_ping_at,
                last_error=last_error,
                account_id=account_id,
            )
        except TypeError:
            await self._manager.apply_health(
                slug,
                status=status,
                fail_count=fail_count,
                transient_error_count=transient_error_count,
                last_ping_at=last_ping_at,
                last_error=last_error,
            )

    async def check_account(self, slug: str, account_id: str) -> None:
        """On-demand health check for one account."""
        runtime = self._manager.runtime_for(slug)
        if runtime is None or runtime.instance is None:
            await self._manager.ensure_loaded(slug)
            runtime = self._manager.runtime_for(slug)
        if runtime is None or runtime.instance is None:
            return
        await self._ping_one(runtime, account_id)

    async def _ping_one(self, runtime: PluginRuntime, account_id: str) -> None:
        if not await self._eligible(runtime, account_id):
            return
        try:
            with account_context(account_id):
                result = await self._host.call(
                    runtime, "ping", timeout=self._timeout
                )
        except asyncio.CancelledError:
            raise
        except PluginCallError as exc:
            await self._record_transient(runtime, account_id, exc.safe_message)
            return
        except Exception:
            await self._record_transient(runtime, account_id, _PING_TIMEOUT_MESSAGE)
            return

        if result is Status.CONNECTED:
            await self._record_connected(runtime, account_id)
        elif result is Status.AUTH_EXPIRED:
            await self._refresh_expired(runtime, account_id)
        elif result is Status.NOT_CONNECTED:
            await self._record_hard(
                runtime,
                account_id,
                "Plugin health check reported not connected.",
                cause=None,
            )
        elif result is Status.ERROR:
            await self._record_transient(
                runtime, account_id, "Plugin health check reported an error."
            )
        else:
            await self._record_transient(
                runtime,
                account_id,
                "Plugin health check returned an unexpected status.",
            )

    async def _eligible(self, runtime: PluginRuntime, account_id: str) -> bool:
        if runtime.load_state != LoadState.LOADED or runtime.instance is None:
            return False
        if self._manager.runtime_for(runtime.slug) is not runtime:
            return False
        health = await self._read_health(runtime.slug, account_id)
        return health.get("status") in _PINGABLE_STATUSES

    async def _current_health(
        self, runtime: PluginRuntime, account_id: str
    ) -> dict[str, Any] | None:
        if runtime.load_state != LoadState.LOADED or runtime.instance is None:
            return None
        if self._manager.runtime_for(runtime.slug) is not runtime:
            return None
        health = await self._read_health(runtime.slug, account_id)
        if health.get("status") not in _PINGABLE_STATUSES:
            return None
        return health

    async def _record_connected(self, runtime: PluginRuntime, account_id: str) -> None:
        async with runtime.lock:
            health = await self._current_health(runtime, account_id)
            if health is None:
                return
            await self._apply_connected(runtime, account_id, health, _utc_now())

    async def _record_transient(
        self, runtime: PluginRuntime, account_id: str, message: str
    ) -> None:
        async with runtime.lock:
            health = await self._current_health(runtime, account_id)
            if health is None:
                return
            await self._apply_transient(runtime, account_id, health, message, _utc_now())

    async def _record_hard(
        self,
        runtime: PluginRuntime,
        account_id: str,
        message: str,
        *,
        cause: Status | None,
    ) -> None:
        async with runtime.lock:
            health = await self._current_health(runtime, account_id)
            if health is None:
                return
            await self._apply_hard(
                runtime, account_id, health, message, cause, _utc_now()
            )

    async def _refresh_expired(self, runtime: PluginRuntime, account_id: str) -> None:
        async with runtime.lock:
            health = await self._current_health(runtime, account_id)
            if health is None:
                return
            await self._manager.retain_current_secrets(runtime.slug)
            with account_context(account_id):
                try:
                    result = await self._host.call(
                        runtime, "refresh", timeout=self._timeout
                    )
                except asyncio.CancelledError:
                    raise
                except PluginCallError as exc:
                    await self._manager.retain_current_secrets(runtime.slug)
                    await self._apply_hard(
                        runtime,
                        account_id,
                        health,
                        exc.safe_message,
                        Status.AUTH_EXPIRED,
                        _utc_now(),
                    )
                    return
                except Exception:
                    await self._manager.retain_current_secrets(runtime.slug)
                    await self._apply_hard(
                        runtime,
                        account_id,
                        health,
                        "Plugin authentication could not be refreshed.",
                        Status.AUTH_EXPIRED,
                        _utc_now(),
                    )
                    return
            await self._manager.retain_current_secrets(runtime.slug)
            if result is Status.CONNECTED:
                await self._apply_connected(runtime, account_id, health, _utc_now())
                return
            await self._apply_hard(
                runtime,
                account_id,
                health,
                "Plugin authentication could not be refreshed.",
                Status.AUTH_EXPIRED,
                _utc_now(),
            )

    async def _apply_connected(
        self, runtime: PluginRuntime, account_id: str, health: dict[str, Any], now: str
    ) -> None:
        del health
        previous = str(
            (await self._read_health(runtime.slug, account_id)).get(
                "status"
            )
            or Status.NOT_CONNECTED.value
        )
        await self._apply_health(
            runtime.slug,
            status=Status.CONNECTED,
            fail_count=0,
            transient_error_count=0,
            last_ping_at=now,
            last_error=None,
            account_id=account_id,
        )
        await self._log_transition(runtime.slug, account_id, previous, Status.CONNECTED.value)

    async def _apply_transient(
        self,
        runtime: PluginRuntime,
        account_id: str,
        health: dict[str, Any],
        message: str,
        now: str,
    ) -> None:
        status = str(health.get("status") or Status.CONNECTED.value)
        await self._apply_health(
            runtime.slug,
            status=status,
            fail_count=_as_int(health.get("fail_count")),
            transient_error_count=_as_int(health.get("transient_error_count")) + 1,
            last_ping_at=now,
            last_error=message,
            account_id=account_id,
        )

    async def _apply_hard(
        self,
        runtime: PluginRuntime,
        account_id: str,
        health: dict[str, Any],
        message: str,
        cause: Status | None,
        now: str,
    ) -> None:
        previous = str(health.get("status") or Status.NOT_CONNECTED.value)
        fail_count = _as_int(health.get("fail_count")) + 1
        status = previous
        if fail_count >= self._threshold:
            status = (
                Status.AUTH_EXPIRED.value
                if cause is Status.AUTH_EXPIRED
                else Status.NOT_CONNECTED.value
            )
        await self._apply_health(
            runtime.slug,
            status=status,
            fail_count=fail_count,
            transient_error_count=_as_int(health.get("transient_error_count")),
            last_ping_at=now,
            last_error=message,
            account_id=account_id,
        )
        logger.warning(
            "plugin_health_hard_failure",
            extra={
                "extra_fields": {
                    "slug": runtime.slug,
                    "account": account_id,
                    "fail_count": fail_count,
                    "threshold": self._threshold,
                    "status": status,
                    "message": message,
                }
            },
        )
        await self._manager.log_health(runtime.slug, message, level="error")
        await self._log_transition(runtime.slug, account_id, previous, status)

    async def _log_transition(
        self, slug: str, account_id: str, previous: str, current: str
    ) -> None:
        if previous == current:
            return
        logger.info(
            "plugin_health_status_changed",
            extra={
                "extra_fields": {
                    "slug": slug,
                    "account": account_id,
                    "from": previous,
                    "to": current,
                }
            },
        )
        text = (
            f"Health status changed from {previous} to {current}."
            if account_id == "default"
            else f"Account '{account_id}' health status changed from {previous} to {current}."
        )
        await self._manager.log_health(slug, text, level="info")


__all__ = ["HealthScheduler"]
