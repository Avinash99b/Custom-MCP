"""QuickJS-based JavaScript tool chaining engine for the root multiplexer.

Each run owns a fresh :class:`quickjs.Context` on a dedicated single thread.
No other thread ever touches that context: the event loop only exchanges JSON
batches with the context thread.  ``callTool``, ``saveResult`` and
``getResult`` queue requests inside JavaScript; the context thread drains them,
the event loop executes them (tool calls concurrently with ``asyncio.gather``),
and the context thread settles the corresponding promises.

QuickJS is configured with a CPU time limit and a memory limit.  The engine
also enforces a whole-run timeout, a maximum number of tool calls and a limit
on concurrently running scripts.  Scripts never run on the plugin worker pool.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import re
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import quickjs

from custom_mcp.logging import get_logger
from custom_mcp.mcp.results import ResultError, ResultStore
from custom_mcp.plugins.host import script_call_scope

logger = get_logger("mcp.scripting")

Dispatch = Callable[[str, Any], Awaitable[dict[str, Any]]]


class DispatchError(Exception):
    """A structured tool-dispatch failure shared by call_tool and callTool."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        self.code = code
        self.message = message
        self.retryable = retryable
        super().__init__(message)

    @property
    def text(self) -> str:
        """Render the uniform ``[code] message[ (retryable)]`` text."""
        suffix = " (retryable)" if self.retryable else ""
        return f"[{self.code}] {self.message}{suffix}"


@dataclass(frozen=True, slots=True)
class ScriptLimits:
    """Limits applied to one script engine (all values are positive)."""

    timeout_seconds: float = 60.0
    cpu_seconds: float = 5.0
    memory_mb: int = 64
    max_calls: int = 100
    max_concurrent: int = 4


@dataclass(frozen=True, slots=True)
class ScriptOutcome:
    """A successful script run."""

    value: Any
    logs: list[str]
    calls: int
    call_records: list[dict[str, Any]] = field(default_factory=list)


class ScriptFailure(Exception):
    """A failed script run, carrying diagnostics and completed calls."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        line: int | None = None,
        logs: list[str] | None = None,
        calls: list[dict[str, Any]] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.line = line
        self.logs = logs if logs is not None else []
        self.calls = calls if calls is not None else []
        super().__init__(message)


class _ScriptAbort(Exception):
    """Raised on the event loop to abort the current script run."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(slots=True)
class _RunState:
    completed: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: int = 0


@dataclass(frozen=True, slots=True)
class _RawOutcome:
    ok: bool
    value: Any = None
    code: str = "script_error"
    message: str = ""
    line: int | None = None
    logs: list[str] = field(default_factory=list)


_BRIDGE_JS = r"""
globalThis.__q=[];
globalThis.__p={};
globalThis.__n=0;
globalThis.__out=null;
globalThis.__logs=[];
const __fmt=(v)=>{
  if(typeof v==="string")return v;
  try{const s=JSON.stringify(v);return s===undefined?String(v):s}
  catch(e){return String(v)}
};
const __log=(a)=>{
  if(__logs.length>=100)return;
  let s=a.map(__fmt).join(" ");
  if(s.length>1000)s=s.slice(0,1000)+"...";
  __logs.push(s)
};
globalThis.console={
  log:(...a)=>__log(a),
  info:(...a)=>__log(a),
  warn:(...a)=>__log(a),
  error:(...a)=>__log(a)
};
globalThis.callTool=(name,args={})=>new Promise((ok,no)=>{
  const id=++__n;
  __p[id]={ok,no};
  __q.push({id,op:"call",name,args:args===undefined?{}:args})
});
globalThis.saveResult=(value)=>new Promise((ok,no)=>{
  const id=++__n;
  __p[id]={ok,no};
  __q.push({id,op:"save",value})
});
globalThis.getResult=(resultId)=>new Promise((ok,no)=>{
  const id=++__n;
  __p[id]={ok,no};
  __q.push({id,op:"get",resultId})
});
globalThis.__drain=()=>JSON.stringify(__q.splice(0));
globalThis.__settle=(id,ok,v)=>{
  const p=__p[id];
  if(!p)return;
  delete __p[id];
  if(ok)p.ok(v);
  else p.no(Object.assign(
    new Error(v&&v.message!==undefined?v.message:"Tool call failed."),
    v||{}
  ))
};
globalThis.__err=(e)=>({
  message:String(e&&e.message!==undefined?e.message:e),
  name:String(e&&e.name||"Error"),
  code:(e&&typeof e.code==="string")?e.code:null,
  retryable:!!(e&&e.retryable),
  stack:String(e&&e.stack||"")
});
globalThis.__finish=(ok,payload)=>{
  try{
    __out=JSON.stringify(ok
      ?{ok:true,value:payload===undefined?null:payload}
      :{ok:false,error:payload})
  }catch(e){
    __out=JSON.stringify({ok:false,error:{
      message:"Script result is not JSON-serializable.",
      name:"Error",
      code:"invalid_result",
      retryable:false,
      stack:String(e&&e.stack||"")
    }})
  }
};
"""

_LINE_RE = re.compile(r"<input>:(\d+):\d+")


def _line_from_stack(stack: str) -> int | None:
    for match in _LINE_RE.finditer(stack):
        raw = int(match.group(1))
        if raw >= 2:
            return raw - 1
    return None


def _capture_logs(ctx: Any) -> list[str]:
    try:
        raw = ctx.eval("JSON.stringify(__logs)")
    except Exception:
        return []
    if not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, str)][:100]


class _ScriptThread(threading.Thread):
    """Owns one QuickJS context for the lifetime of one script run."""

    def __init__(
        self,
        engine: ScriptEngine,
        script: str,
        loop: asyncio.AbstractEventLoop,
        state: _RunState,
    ) -> None:
        super().__init__(name="script-runner", daemon=True)
        self._engine = engine
        self._script = script
        self._loop = loop
        self._state = state
        self._stop = threading.Event()
        self._current: concurrent.futures.Future[Any] | None = None
        self._logs_lock = threading.Lock()
        self._logs: list[str] = []
        self.result_future: asyncio.Future[_RawOutcome] = loop.create_future()

    def stop(self) -> None:
        self._stop.set()
        current = self._current
        if current is not None:
            current.cancel()

    def snapshot_logs(self) -> list[str]:
        with self._logs_lock:
            return list(self._logs)

    def _remember_logs(self, logs: list[str]) -> list[str]:
        with self._logs_lock:
            self._logs = list(logs)
        return logs

    def _complete(self, outcome: _RawOutcome) -> None:
        def _set() -> None:
            if not self.result_future.done():
                self.result_future.set_result(outcome)

        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(_set)

    def _fail(self, code: str, message: str, *, line: int | None = None) -> None:
        logs = self.snapshot_logs()
        self._complete(_RawOutcome(False, code=code, message=message, line=line, logs=logs))

    def _classify_exception(self, ctx: Any, exc: BaseException) -> None:
        text = str(exc)
        logs = self._remember_logs(_capture_logs(ctx))
        lower = text.lower()
        if "out of memory" in lower:
            self._complete(
                _RawOutcome(
                    False,
                    code="script_memory",
                    message="Script exceeded the memory limit.",
                    logs=logs,
                )
            )
            return
        if "interrupted" in lower:
            self._complete(
                _RawOutcome(
                    False,
                    code="script_cpu",
                    message="Script exceeded the CPU time limit.",
                    logs=logs,
                )
            )
            return
        if "stack overflow" in lower or "stackoverflow" in lower:
            self._complete(
                _RawOutcome(
                    False,
                    code="script_error",
                    message="Script exceeded the stack limit.",
                    logs=logs,
                )
            )
            return
        message = text.splitlines()[0].strip() if text.strip() else "Script failed."
        self._complete(
            _RawOutcome(
                False,
                code="script_error",
                message=message,
                line=_line_from_stack(text),
                logs=logs,
            )
        )

    def _wait_batch(
        self, future: concurrent.futures.Future[Any]
    ) -> tuple[str, Any]:
        """Wait for a batch, polling so a timeout stop is observed promptly."""
        while not self._stop.is_set():
            try:
                return ("ok", future.result(timeout=0.05))
            except concurrent.futures.TimeoutError:
                continue
            except concurrent.futures.CancelledError:
                return ("stopped", None)
            except _ScriptAbort as exc:
                return ("abort", exc)
            except Exception:
                return ("error", None)
        future.cancel()
        return ("stopped", None)

    def run(self) -> None:
        ctx: Any = None
        try:
            ctx = quickjs.Context()
            limits = self._engine.limits
            cpu = min(limits.cpu_seconds, limits.timeout_seconds)
            ctx.set_time_limit(max(0.001, cpu))
            ctx.set_memory_limit(limits.memory_mb * 1024 * 1024)
            ctx.eval(_BRIDGE_JS)
            wrapped = (
                "(async()=>{\n"
                + self._script
                + "\n})().then(v=>__finish(true,v), e=>__finish(false,__err(e)));"
            )
            try:
                ctx.eval(wrapped)
            except Exception as exc:
                self._classify_exception(ctx, exc)
                return

            while not self._stop.is_set():
                try:
                    while ctx.execute_pending_job():
                        if self._stop.is_set():
                            return
                except Exception as exc:
                    self._classify_exception(ctx, exc)
                    return

                try:
                    raw_out = ctx.eval("__out")
                except Exception as exc:
                    self._classify_exception(ctx, exc)
                    return

                if raw_out is not None:
                    logs = self._remember_logs(_capture_logs(ctx))
                    try:
                        parsed = json.loads(raw_out) if isinstance(raw_out, str) else None
                    except ValueError:
                        parsed = None
                    if not isinstance(parsed, dict):
                        self._complete(
                            _RawOutcome(
                                False,
                                code="script_error",
                                message="Script produced an invalid result.",
                                logs=logs,
                            )
                        )
                        return
                    if parsed.get("ok") is True:
                        self._complete(
                            _RawOutcome(True, value=parsed.get("value"), logs=logs)
                        )
                        return
                    error = parsed.get("error")
                    if not isinstance(error, dict):
                        error = {}
                    name = str(error.get("name") or "Error")
                    msg = str(error.get("message") or "Script failed.")
                    code_value = error.get("code")
                    code = (
                        code_value
                        if isinstance(code_value, str) and code_value
                        else "script_error"
                    )
                    if name in ("Error", "") or code != "script_error":
                        message = msg
                    else:
                        message = f"{name}: {msg}"
                    line = _line_from_stack(str(error.get("stack") or ""))
                    self._complete(
                        _RawOutcome(
                            False,
                            code=code,
                            message=message,
                            line=line,
                            logs=logs,
                        )
                    )
                    return

                try:
                    drained = json.loads(ctx.eval("__drain()"))
                except Exception as exc:
                    self._classify_exception(ctx, exc)
                    return
                if not isinstance(drained, list) or not drained:
                    logs = self._remember_logs(_capture_logs(ctx))
                    self._complete(
                        _RawOutcome(
                            False,
                            code="script_stalled",
                            message=(
                                "Script stalled: no pending tool calls and no result. "
                                "Make sure every promise is awaited."
                            ),
                            logs=logs,
                        )
                    )
                    return

                future = asyncio.run_coroutine_threadsafe(
                    self._engine.handle_batch(drained, self._state), self._loop
                )
                self._current = future
                kind, results = self._wait_batch(future)
                self._current = None
                if kind == "stopped":
                    return
                if kind == "abort":
                    self._remember_logs(_capture_logs(ctx))
                    self._complete(
                        _RawOutcome(
                            False,
                            code=results.code,
                            message=results.message,
                            logs=self.snapshot_logs(),
                        )
                    )
                    return
                if kind == "error":
                    self._remember_logs(_capture_logs(ctx))
                    self._complete(
                        _RawOutcome(
                            False,
                            code="script_error",
                            message="Script engine failed while running tool calls.",
                            logs=self.snapshot_logs(),
                        )
                    )
                    return

                for result in results:
                    payload = json.dumps(result.get("v"), ensure_ascii=False)
                    settle = (
                        f"__settle({int(result['id'])}, "
                        f"{'true' if result.get('ok') else 'false'}, "
                        f"JSON.parse({json.dumps(payload)}))"
                    )
                    try:
                        ctx.eval(settle)
                    except Exception as exc:
                        self._classify_exception(ctx, exc)
                        return
        except Exception:
            logger.warning("script_thread_failed", exc_info=True)
            self._remember_logs(_capture_logs(ctx) if ctx is not None else [])
            self._complete(
                _RawOutcome(
                    False,
                    code="script_error",
                    message="Script engine failed.",
                    logs=self.snapshot_logs(),
                )
            )


class ScriptEngine:
    """Runs JavaScript scripts with a shared concurrency limit."""

    def __init__(
        self,
        *,
        dispatch: Dispatch,
        results: ResultStore | None,
        limits: ScriptLimits | None = None,
        before_run: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._dispatch = dispatch
        self._results = results
        self.limits = limits or ScriptLimits()
        if self.limits.max_concurrent < 1:
            raise ValueError("max_concurrent must be positive")
        if self.limits.timeout_seconds <= 0 or self.limits.cpu_seconds <= 0:
            raise ValueError("script time limits must be positive")
        if self.limits.memory_mb < 1 or self.limits.max_calls < 1:
            raise ValueError("script resource limits must be positive")
        self._sem = asyncio.Semaphore(self.limits.max_concurrent)
        self._call_sem = asyncio.Semaphore(2)
        self._before_run = before_run

    async def handle_batch(
        self, batch: list[Any], state: _RunState
    ) -> list[dict[str, Any]]:
        """Execute one drained batch of JS requests on the event loop."""
        call_count = sum(
            1
            for item in batch
            if isinstance(item, dict) and item.get("op") == "call"
        )
        if state.tool_calls + call_count > self.limits.max_calls:
            raise _ScriptAbort(
                "script_limit",
                f"Script exceeded the maximum of {self.limits.max_calls} tool calls.",
            )
        state.tool_calls += call_count

        async def _one(item: Any) -> dict[str, Any]:
            if not isinstance(item, dict):
                return {
                    "id": 0,
                    "ok": False,
                    "v": {
                        "code": "script_error",
                        "message": "Malformed script request.",
                        "retryable": False,
                    },
                }
            req_id = item.get("id")
            if not isinstance(req_id, int) or isinstance(req_id, bool):
                req_id = 0
            op = item.get("op")
            if op == "call":
                name = item.get("name")
                args = item.get("args", {})
                if not isinstance(name, str):
                    state.completed.append({"name": str(name), "ok": False})
                    return {
                        "id": req_id,
                        "ok": False,
                        "v": {
                            "code": "invalid_arguments",
                            "message": "Tool name must be a string.",
                            "retryable": False,
                        },
                    }
                try:
                    async with self._call_sem:
                        with script_call_scope():
                            value = await self._dispatch(name, args)
                except DispatchError as exc:
                    state.completed.append({"name": name, "ok": False})
                    return {
                        "id": req_id,
                        "ok": False,
                        "v": {
                            "code": exc.code,
                            "message": exc.message,
                            "retryable": exc.retryable,
                        },
                    }
                except asyncio.CancelledError:
                    raise
                except Exception:
                    state.completed.append({"name": name, "ok": False})
                    return {
                        "id": req_id,
                        "ok": False,
                        "v": {
                            "code": "internal_error",
                            "message": "Plugin tool execution failed.",
                            "retryable": False,
                        },
                    }
                state.completed.append({"name": name, "ok": True})
                return {"id": req_id, "ok": True, "v": value}
            if op == "save":
                if self._results is None:
                    return {
                        "id": req_id,
                        "ok": False,
                        "v": {
                            "code": "result_store_unavailable",
                            "message": "Result storage is not configured.",
                            "retryable": True,
                        },
                    }
                try:
                    result_id = await self._results.save(item.get("value"))
                except ResultError as exc:
                    return {
                        "id": req_id,
                        "ok": False,
                        "v": {
                            "code": exc.code,
                            "message": exc.message,
                            "retryable": exc.retryable,
                        },
                    }
                return {"id": req_id, "ok": True, "v": result_id}
            if op == "get":
                if self._results is None:
                    return {
                        "id": req_id,
                        "ok": False,
                        "v": {
                            "code": "result_store_unavailable",
                            "message": "Result storage is not configured.",
                            "retryable": True,
                        },
                    }
                requested_id = item.get("resultId")
                if not isinstance(requested_id, str):
                    return {
                        "id": req_id,
                        "ok": False,
                        "v": {
                            "code": "not_found",
                            "message": "Stored result was not found or has expired.",
                            "retryable": False,
                        },
                    }
                try:
                    value = await self._results.get(requested_id)
                except ResultError as exc:
                    return {
                        "id": req_id,
                        "ok": False,
                        "v": {
                            "code": exc.code,
                            "message": exc.message,
                            "retryable": exc.retryable,
                        },
                    }
                return {"id": req_id, "ok": True, "v": value}
            return {
                "id": req_id,
                "ok": False,
                "v": {
                    "code": "script_error",
                    "message": "Unknown script request.",
                    "retryable": False,
                },
            }

        with script_call_scope():
            return list(await asyncio.gather(*(_one(item) for item in batch)))

    async def run(self, script: str) -> ScriptOutcome:
        """Run ``script`` and return its value, logs and call count."""
        if self._sem.locked():
            raise ScriptFailure(
                "script_busy",
                f"Too many scripts are already running (limit {self.limits.max_concurrent}).",
            )
        if self._before_run is not None and not await self._before_run():
            raise ScriptFailure(
                "script_busy",
                "Server memory is above the soft limit; try again later.",
            )
        await self._sem.acquire()
        try:
            state = _RunState()
            loop = asyncio.get_running_loop()
            thread = _ScriptThread(self, script, loop, state)
            thread.start()
            try:
                raw = await asyncio.wait_for(
                    asyncio.shield(thread.result_future),
                    timeout=self.limits.timeout_seconds,
                )
            except TimeoutError:
                thread.stop()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.shield(thread.result_future), timeout=1.0
                    )
                logs = thread.snapshot_logs()
                raise ScriptFailure(
                    "script_timeout",
                    f"Script exceeded the {self.limits.timeout_seconds:g}s time limit.",
                    logs=logs,
                    calls=list(state.completed),
                ) from None
            if raw.ok:
                return ScriptOutcome(
                    value=raw.value,
                    logs=raw.logs,
                    calls=len(state.completed),
                    call_records=list(state.completed),
                )
            raise ScriptFailure(
                raw.code,
                raw.message,
                line=raw.line,
                logs=raw.logs,
                calls=list(state.completed),
            )
        finally:
            self._sem.release()


__all__ = [
    "DispatchError",
    "ScriptEngine",
    "ScriptFailure",
    "ScriptLimits",
    "ScriptOutcome",
]
