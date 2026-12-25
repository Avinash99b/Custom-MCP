"""Root MCP multiplexer: meta-tools over every mounted plugin runtime.

The per-slug router (``/mcp/{slug}``) exposes one plugin's cached tools directly.
This module builds a second FastMCP app, served at ``/mcp`` itself, that lets an
agent discover, invoke and chain tools across *all* currently mounted plugins:

* ``search_tool`` -- loose, paginated search over every tool of every mounted
  runtime.
* ``call_tool`` -- resolve a qualified (``<slug>.<tool>``) or uniquely bare tool
  name, expand ``$ref`` result handles, validate arguments and dispatch through
  :class:`PluginHost`.  ``save: true`` stores the result and returns a handle.
* ``run_script`` -- run JavaScript (QuickJS) that chains tools with loops,
  conditions and ``Promise.all`` and can store/retrieve values server-side.

The catalog is read live from the router's mount table on every request, so a
search, call or script always sees current mounts.  Every plugin tool invocation
goes through one shared :func:`dispatch` implementation (schema validation,
connection check, generation accounting, timeouts and secret redaction).
"""

from __future__ import annotations

import asyncio
import copy
import difflib
import json
import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.http import StarletteWithLifespan
from fastmcp.tools.tool import Tool as FastMCPTool
from fastmcp.tools.tool import ToolResult
from jsonschema import Draft202012Validator
from pydantic import PrivateAttr

from custom_mcp.account_tools import AccountCallError, resolve_account_and_arguments
from custom_mcp.accounts import account_context
from custom_mcp.logging import get_logger
from custom_mcp.mcp.adapter import (
    _RETRYABLE_HOST_KINDS,
    Redact,
    _argument_error_message,
    _failure_text,
    _first_argument_error,
)
from custom_mcp.mcp.results import (
    InvalidReference,
    ResultError,
    ResultStore,
    preview_value,
    resolve_refs,
)
from custom_mcp.mcp.scripting import (
    DispatchError,
    ScriptEngine,
    ScriptFailure,
    ScriptLimits,
)
from custom_mcp.plugins.host import PluginCallError, PluginHost
from custom_mcp.plugins.runtime import PluginRuntime
from mcp_plugin_sdk import Status, Tool
from mcp_plugin_sdk import ToolResult as PluginToolResult

logger = get_logger("mcp.multiplexer")

_INVALID_ARGUMENTS = "invalid_arguments"
_INTERNAL_ERROR = "internal_error"
_NOT_FOUND = "not_found"
_NOT_CONNECTED = "not_connected"
_INTERNAL_MESSAGE = "Plugin tool execution failed."

_DEFAULT_PAGE_SIZE = 10
_MAX_PAGE_SIZE = 50
_FUZZY_CUTOFF = 0.6

SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "Loose search text; empty matches every tool.",
        },
        "page": {
            "type": "integer",
            "minimum": 1,
            "default": 1,
            "description": "1-based result page.",
        },
        "page_size": {
            "type": "integer",
            "minimum": 1,
            "maximum": _MAX_PAGE_SIZE,
            "default": _DEFAULT_PAGE_SIZE,
            "description": "Results per page (1-50).",
        },
    },
    "required": ["query"],
    "additionalProperties": False,
}

CALL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool": {
            "type": "string",
            "description": (
                "Qualified '<plugin>.<tool>' name, or a bare tool name that is "
                "unique across mounted plugins."
            ),
        },
        "arguments": {
            "type": "object",
            "default": {},
            "description": (
                "Arguments validated against the target tool's schema. Any value "
                "shaped {\"$ref\": \"res_...path\"} is replaced by the stored value "
                "before validation."
            ),
        },
        "save": {
            "type": "boolean",
            "default": False,
            "description": (
                "When true, store the result and return {result_id, preview} "
                "instead of the result itself."
            ),
        },
    },
    "required": ["tool"],
    "additionalProperties": False,
}

RUN_SCRIPT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "script": {
            "type": "string",
            "description": "JavaScript async function body to execute.",
        },
        "save": {
            "type": "boolean",
            "default": False,
            "description": (
                "When true, store the returned value and return {result_id, "
                "preview} instead of value."
            ),
        },
    },
    "required": ["script"],
    "additionalProperties": False,
}

RUN_SCRIPT_DESCRIPTION = (
    "Run JavaScript (QuickJS) that chains plugin tools with loops, conditions and "
    "Promise.all. Use search_tool first to learn each tool's exact schema, and "
    "return only the data you need (large outputs can be kept with saveResult).\n"
    "JS API:\n"
    "- await callTool(\"plugin.tool\", args) -> result object; on failure throws an "
    "Error with code, message and retryable.\n"
    "- await saveResult(value) -> 'res_...' id for later calls.\n"
    "- await getResult(id) -> stored value; throws not_found if missing/expired.\n"
    "- console.log(...) -> collected in the returned logs.\n"
    "The script body may use top-level await and `return`.\n"
    "Example:\n"
    "const found = await callTool(\"github.search_issues\", {query: \"bug\"});\n"
    "const ids = [];\n"
    "for (const item of found.items) ids.push(item.id);\n"
    "const details = await Promise.all(ids.slice(0, 3).map(id => "
    "callTool(\"github.get_issue\", {id})));\n"
    "console.log(\"checked\", details.length);\n"
    "return details.map(d => ({id: d.id, title: d.title}));"
)

#: Captures a slug's current secret strings for one tool run.
SecretsForSlug = Callable[[str], Awaitable[tuple[str, ...]]]
EnsureLoaded = Callable[[str], Awaitable[PluginRuntime | None]]
MemoryGuard = Callable[[], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """One mounted plugin tool, paired with the runtime that owns it."""

    slug: str
    tool: Tool
    runtime: PluginRuntime
    begin_call: Callable[[], None] | None = None
    end_call: Callable[[], None] | None = None


#: Returns the CURRENT list of mounted tools (the router reads its live table).
Catalog = Callable[[], Sequence[CatalogEntry]]


def _field_score(field: str, token: str) -> float:
    """Score one haystack field against one lower-cased query token."""
    text = field.lower()
    needle = token
    if not text or not needle:
        return 0.0
    if text == needle:
        return 1.0
    score = 0.0
    if text.startswith(needle):
        score = max(score, 0.9)
    if needle in text:
        score = max(score, 0.8)
    for word in text.replace("_", " ").replace("-", " ").replace(".", " ").split():
        if word == needle:
            score = max(score, 0.85)
        elif word.startswith(needle):
            score = max(score, 0.75)
        elif needle in word:
            score = max(score, 0.7)
    if score >= 0.8:
        return score
    ratio = difflib.SequenceMatcher(None, needle, text[:400]).ratio()
    if ratio >= _FUZZY_CUTOFF:
        score = max(score, ratio)
    return score


def _entry_score(entry: CatalogEntry, tokens: Sequence[str]) -> float:
    """Total relevance of one tool across query tokens; 0 when none match.

    Natural-language agent queries often contain extra words that do not
    appear verbatim in a tool schema (for example "inbox" when the tool only
    says "Gmail search query"). Requiring every token to match used to drop
    otherwise obvious tools entirely, so unmatched tokens are ignored while
    matched tokens contribute their best field score and rank the result.
    """
    fields = [
        entry.tool.name,
        f"{entry.slug}.{entry.tool.name}",
        entry.slug,
        entry.tool.description,
    ]
    properties = entry.tool.input_schema.get("properties")
    if isinstance(properties, dict):
        fields.extend(str(name) for name in properties)
    total = 0.0
    for token in tokens:
        best = 0.0
        for field in fields:
            best = max(best, _field_score(field, token))
            if best >= 0.9:
                break
        if best > 0.0:
            total += best
    return total


def _entry_payload(entry: CatalogEntry) -> dict[str, Any]:
    """Render one search hit with the tool's input schema copied verbatim."""
    schema = copy.deepcopy(entry.tool.input_schema)
    required = schema.get("required")
    required_list = list(required) if isinstance(required, list) else []
    return {
        "name": f"{entry.slug}.{entry.tool.name}",
        "plugin": entry.slug,
        "tool": entry.tool.name,
        "description": entry.tool.description,
        "parameters": schema,
        "required": required_list,
    }


def _search_payload(
    catalog: Sequence[CatalogEntry], query: str, page: int, page_size: int
) -> dict[str, Any]:
    """Filter, rank and paginate the catalog for ``search_tool``."""
    tokens = query.strip().lower().split()
    matches: list[tuple[float, CatalogEntry]] = []
    for entry in catalog:
        if tokens:
            score = _entry_score(entry, tokens)
            if score <= 0.0:
                continue
        else:
            score = 0.0
        matches.append((score, entry))
    if tokens and matches:
        # Keep the best matches while allowing weaker related tools that still
        # matched several query terms; this avoids flooding results with tools
        # that matched only a generic filler word.
        best_score = max(score for score, _entry in matches)
        floor = best_score * 0.35
        matches = [
            (score, entry) for score, entry in matches if score >= floor
        ]
    matches.sort(key=lambda item: (-item[0], item[1].slug, item[1].tool.name))

    total = len(matches)
    total_pages = math.ceil(total / page_size) if total else 0
    start = (page - 1) * page_size
    page_entries = matches[start : start + page_size]
    return {
        "query": query,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
        "has_more": page < total_pages,
        "tools": [_entry_payload(entry) for _, entry in page_entries],
    }


def _resolve_tool(
    catalog: Sequence[CatalogEntry], requested: str
) -> tuple[CatalogEntry | None, list[str]]:
    """Resolve a qualified or bare tool name."""
    qualified = {(entry.slug, entry.tool.name): entry for entry in catalog}
    if "." in requested:
        slug, _, tool_name = requested.partition(".")
        entry = qualified.get((slug, tool_name))
        return (entry, []) if entry is not None else (None, [])
    matches = [entry for entry in catalog if entry.tool.name == requested]
    if len(matches) == 1:
        return matches[0], []
    if len(matches) > 1:
        return None, sorted(f"{entry.slug}.{entry.tool.name}" for entry in matches)
    return None, []


def _not_found_message(requested: str, candidates: Sequence[str]) -> str:
    if candidates:
        return (
            f"Tool '{requested}' is ambiguous. Use one of: {', '.join(candidates)}."
        )
    return f"No tool named '{requested}' is available."


async def _visible_catalog(
    catalog: Callable[[], Sequence[CatalogEntry]],
    enabled: Callable[[str], Awaitable[bool]] | None,
) -> list[CatalogEntry]:
    """Return the enabled subset of the *current* catalog."""
    if enabled is None:
        return list(catalog())
    initial = list(catalog())
    slugs = {entry.slug for entry in initial}

    async def _flag(slug: str) -> tuple[str, bool]:
        try:
            return slug, bool(await enabled(slug))
        except Exception:
            logger.warning(
                "mcp_multiplex_enabled_lookup_failed",
                extra={"extra_fields": {"slug": slug}},
            )
            return slug, True

    flags = dict(await asyncio.gather(*(_flag(slug) for slug in slugs)))
    # No await after this point: the returned entries are the live mount table.
    return [entry for entry in catalog() if flags.get(entry.slug, True)]


async def _capture_secrets(
    provider: SecretsForSlug | None, slug: str
) -> tuple[str, ...] | None:
    """Capture the target slug's current secrets; ``None`` means capture failed."""
    if provider is None:
        return None
    try:
        return await provider(slug)
    except Exception:
        return None


def _redact_failure(
    text: str,
    *,
    captured: tuple[str, ...] | None,
    redact: Redact | None,
    fallback: str,
) -> str:
    """Redact plugin-derived failure text, failing closed on any error."""
    if redact is None:
        return text
    if captured is None:
        return fallback
    try:
        return redact(text, captured)
    except Exception:
        return fallback


def _redact_message(
    text: str,
    *,
    captured: tuple[str, ...] | None,
    redact: Redact | None,
) -> str | None:
    """Redact a structured plugin message; ``None`` means fail closed."""
    if redact is None:
        return text
    if captured is None:
        return None
    try:
        return redact(text, captured)
    except Exception:
        return None


class _MetaTool(FastMCPTool):
    """A FastMCP tool whose async body is supplied as a closure."""

    _impl: Callable[[dict[str, Any]], Awaitable[ToolResult]] = PrivateAttr()

    def __init__(
        self,
        *,
        name: str,
        description: str,
        parameters: dict[str, Any],
        impl: Callable[[dict[str, Any]], Awaitable[ToolResult]],
    ) -> None:
        super().__init__(name=name, description=description, parameters=parameters)
        self._impl = impl

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return await self._impl(arguments)


def _script_failure_text(failure: ScriptFailure) -> str:
    lines = [_failure_text(failure.code, failure.message)]
    if failure.line is not None:
        lines.append(f"script line: {failure.line}")
    lines.append("logs: " + json.dumps(failure.logs, ensure_ascii=False))
    lines.append("calls: " + json.dumps(failure.calls, ensure_ascii=False))
    return "\n".join(lines)


def build_multiplexer_app(
    catalog: Catalog,
    host: PluginHost,
    *,
    secrets_for: SecretsForSlug | None = None,
    redact: Redact | None = None,
    enabled: Callable[[str], Awaitable[bool]] | None = None,
    name: str = "custom-mcp",
    results: ResultStore | None = None,
    limits: ScriptLimits | None = None,
    ensure_loaded: EnsureLoaded | None = None,
    memory_guard: MemoryGuard | None = None,
) -> StarletteWithLifespan:
    """Build the streamable-HTTP app exposing the root meta-tools."""
    search_validator = Draft202012Validator(SEARCH_SCHEMA)
    call_validator = Draft202012Validator(CALL_SCHEMA)
    script_validator = Draft202012Validator(RUN_SCRIPT_SCHEMA)

    async def dispatch(requested: str, tool_arguments: Any) -> dict[str, Any]:
        """Single tool-invocation path shared by call_tool and script callTool."""
        entries = await _visible_catalog(catalog, enabled)
        target, candidates = _resolve_tool(entries, requested)
        if target is None:
            raise DispatchError(
                _NOT_FOUND, _not_found_message(requested, candidates)
            )

        try:
            resolved_arguments = await resolve_refs(tool_arguments, results)
        except InvalidReference as exc:
            raise DispatchError(
                _INVALID_ARGUMENTS,
                f"Invalid arguments for tool '{target.slug}.{target.tool.name}': "
                f"{exc.message}",
            ) from None

        runtime = target.runtime
        base = runtime.base_tool(target.tool.name)
        base_schema = base.input_schema if base is not None else target.tool.input_schema
        try:
            cleaned_arguments, account_id = resolve_account_and_arguments(
                target.tool.name,
                base_schema,
                resolved_arguments,
                runtime.accounts,
            )
        except AccountCallError as exc:
            raise DispatchError(exc.code, exc.message) from None
        schema_error = _first_argument_error(
            Draft202012Validator(base_schema), cleaned_arguments
        )
        if schema_error is not None:
            raise DispatchError(
                _INVALID_ARGUMENTS,
                _argument_error_message(
                    f"{target.slug}.{target.tool.name}", schema_error
                ),
            )

        status = runtime.status_for(account_id)
        if runtime.instance is None and ensure_loaded is not None:
            loaded = await ensure_loaded(target.slug)
            if loaded is not None:
                runtime = loaded
                status = runtime.status_for(account_id)
        if status is Status.NOT_CONNECTED:
            raise DispatchError(
                _NOT_CONNECTED,
                f"Plugin '{target.slug}' is not connected. "
                "Reconnect it in the dashboard.",
            )

        if target.begin_call is not None:
            target.begin_call()
        try:
            captured = (
                await _capture_secrets(secrets_for, target.slug)
                if redact is not None
                else None
            )
            try:
                with account_context(account_id):
                    result = await host.call(
                        runtime, "invoke_tool", target.tool.name, cleaned_arguments
                    )
            except PluginCallError as exc:
                message = _redact_message(
                    exc.safe_message, captured=captured, redact=redact
                )
                if message is None:
                    raise DispatchError(_INTERNAL_ERROR, _INTERNAL_MESSAGE) from None
                raise DispatchError(
                    exc.kind,
                    message,
                    retryable=exc.kind in _RETRYABLE_HOST_KINDS,
                ) from None
            except Exception:
                raise DispatchError(_INTERNAL_ERROR, _INTERNAL_MESSAGE) from None
        finally:
            if target.end_call is not None:
                target.end_call()

        if not isinstance(result, PluginToolResult):
            raise DispatchError(_INTERNAL_ERROR, _INTERNAL_MESSAGE)

        if result.ok:
            payload = result.result
            if not isinstance(payload, dict):
                raise DispatchError(_INTERNAL_ERROR, _INTERNAL_MESSAGE)
            return payload

        failure = result.error
        if failure is None:
            raise DispatchError(_INTERNAL_ERROR, _INTERNAL_MESSAGE)
        message = _redact_message(
            failure.message, captured=captured, redact=redact
        )
        if message is None:
            raise DispatchError(_INTERNAL_ERROR, _INTERNAL_MESSAGE)
        raise DispatchError(failure.code, message, retryable=failure.retryable)

    async def _before_script() -> bool:
        if memory_guard is None:
            return True
        return await memory_guard()

    engine = ScriptEngine(
        dispatch=dispatch,
        results=results,
        limits=limits,
        before_run=_before_script,
    )

    async def _search(arguments: dict[str, Any]) -> ToolResult:
        error = _first_argument_error(search_validator, arguments)
        if error is not None:
            raise ToolError(
                _failure_text(
                    _INVALID_ARGUMENTS,
                    _argument_error_message("search_tool", error),
                )
            )
        query = arguments["query"]
        page = arguments.get("page", 1)
        page_size = arguments.get("page_size", _DEFAULT_PAGE_SIZE)
        entries = await _visible_catalog(catalog, enabled)
        payload = await asyncio.to_thread(
            _search_payload, entries, query, page, page_size
        )
        return ToolResult(content=json.dumps(payload), structured_content=payload)

    async def _save_result(value: Any) -> dict[str, Any]:
        if results is None:
            raise ToolError(
                _failure_text(
                    "result_store_unavailable", "Result storage is not configured."
                )
            )
        try:
            result_id = await results.save(value)
        except ResultError as exc:
            raise ToolError(
                _failure_text(exc.code, exc.message, exc.retryable)
            ) from None
        return {"result_id": result_id, "preview": preview_value(value)}

    async def _call(arguments: dict[str, Any]) -> ToolResult:
        error = _first_argument_error(call_validator, arguments)
        if error is not None:
            raise ToolError(
                _failure_text(
                    _INVALID_ARGUMENTS,
                    _argument_error_message("call_tool", error),
                )
            )
        requested = arguments["tool"]
        tool_arguments = arguments.get("arguments", {})
        save = arguments.get("save", False)
        try:
            payload = await dispatch(requested, tool_arguments)
        except DispatchError as exc:
            raise ToolError(exc.text) from None
        if save:
            payload = await _save_result(payload)
        return ToolResult(content=json.dumps(payload), structured_content=payload)

    async def _run_script(arguments: dict[str, Any]) -> ToolResult:
        error = _first_argument_error(script_validator, arguments)
        if error is not None:
            raise ToolError(
                _failure_text(
                    _INVALID_ARGUMENTS,
                    _argument_error_message("run_script", error),
                )
            )
        script = arguments["script"]
        save = arguments.get("save", False)
        try:
            outcome = await engine.run(script)
        except ScriptFailure as failure:
            raise ToolError(_script_failure_text(failure)) from None
        payload: dict[str, Any]
        if save:
            saved = await _save_result(outcome.value)
            payload = {
                "result_id": saved["result_id"],
                "preview": saved["preview"],
                "logs": outcome.logs,
                "calls": outcome.calls,
            }
        else:
            payload = {
                "value": outcome.value,
                "logs": outcome.logs,
                "calls": outcome.calls,
            }
        return ToolResult(content=json.dumps(payload), structured_content=payload)

    server: FastMCP[Any] = FastMCP(name)
    server.add_tool(
        _MetaTool(
            name="search_tool",
            description=(
                "Search the tools exposed by all mounted plugins. Matches loosely "
                "on tool name, plugin, description and parameter names; an empty "
                "query lists every tool. Returns paginated hits with each tool's "
                "full parameter schema."
            ),
            parameters=SEARCH_SCHEMA,
            impl=_search,
        )
    )
    server.add_tool(
        _MetaTool(
            name="call_tool",
            description=(
                "Invoke a plugin tool by its qualified '<plugin>.<tool>' name (or "
                "a bare name that is unique across mounted plugins). Arguments are "
                "validated against the tool's schema before dispatch; {\"$ref\": "
                "\"res_...\"} values are resolved first. With save=true returns "
                "{result_id, preview} instead of the result."
            ),
            parameters=CALL_SCHEMA,
            impl=_call,
        )
    )
    server.add_tool(
        _MetaTool(
            name="run_script",
            description=RUN_SCRIPT_DESCRIPTION,
            parameters=RUN_SCRIPT_SCHEMA,
            impl=_run_script,
        )
    )
    return server.http_app(path="/", stateless_http=True, json_response=True)


__all__ = ["CatalogEntry", "build_multiplexer_app"]
