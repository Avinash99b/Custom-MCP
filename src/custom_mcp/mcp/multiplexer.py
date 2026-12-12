"""Root MCP multiplexer: two meta-tools over every mounted plugin runtime.

The per-slug router (``/mcp/{slug}``) exposes one plugin's cached tools directly.
This module builds a second FastMCP app, served at ``/mcp`` itself, that lets an
agent discover and invoke tools across *all* currently mounted plugins through
exactly two tools:

* ``search_tool`` -- loose, paginated search over every tool of every mounted
  runtime. The catalog is a zero-arg callable, so a search or call always observes
  the live mount table without rebuilding the app when a plugin is added, removed
  or swapped.
* ``call_tool`` -- resolve a qualified (``<slug>.<tool>``) or uniquely bare tool
  name, validate the supplied arguments against that tool's raw ``input_schema``
  and dispatch through :class:`PluginHost` exactly like the per-slug adapter.

Wire contract
-------------
Both tools are ordinary FastMCP tools (a :class:`fastmcp.tools.tool.Tool`
subclass whose ``run`` is async) so failures are raised as
:class:`fastmcp.exceptions.ToolError` and surface as ``CallToolResult(isError=True,
content=[TextContent(text=<safe message>)])``. Successful calls return
``ToolResult(content=json.dumps(payload), structured_content=payload)``.

Failure text uses the same ``[<code>] <message>[ (retryable)]`` shape as the
per-slug adapter. Argument failures report only the JSON path and failing keyword,
never the argument value.

Credential safety
-----------------
Only host-sanitized failure text (``PluginCallError.safe_message``) is used, and
every plugin-derived failure is redacted against the target slug's current secrets
(captured through the injected ``secrets_for(slug)`` provider and scrubbed with the
injected ``redact(text, secrets)`` callable). A capture or redaction failure fails
closed to the generic internal message, mirroring
:meth:`custom_mcp.mcp.adapter._PluginTool._redact_failure`. Search results carry
only cached tool metadata (name/description/schema), never secret values.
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

from custom_mcp.logging import get_logger
from custom_mcp.mcp.adapter import (
    _RETRYABLE_HOST_KINDS,
    Redact,
    _argument_error_message,
    _failure_text,
    _first_argument_error,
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
#: Minimum difflib ratio for a fuzzy hit to count as a match.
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
            "description": "Arguments validated against the target tool's schema.",
        },
    },
    "required": ["tool"],
    "additionalProperties": False,
}

#: Captures a slug's current secret strings for one tool run.
SecretsForSlug = Callable[[str], Awaitable[tuple[str, ...]]]


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """One mounted plugin tool, paired with the runtime that owns it.

    ``begin_call``/``end_call`` are optional hooks the router supplies so a
    multiplexed invocation is counted against the *target slug's* generation,
    exactly like a direct ``/mcp/{slug}`` POST. Without them a plugin hot swap
    would retire/seal the old generation while a multiplexed call was still
    running against it, losing writes the replacement snapshot should see.
    """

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
        # A strong lexical hit already ranks this field; the quadratic fuzzy
        # pass adds nothing but latency.
        return score
    # Bound the fuzzy input: descriptions can be long and SequenceMatcher is
    # O(n*m) on the (small) needle.
    ratio = difflib.SequenceMatcher(None, needle, text[:400]).ratio()
    if ratio >= _FUZZY_CUTOFF:
        score = max(score, ratio)
    return score


def _entry_score(entry: CatalogEntry, tokens: Sequence[str]) -> float:
    """Total relevance of one tool for all query tokens; 0 if any token misses."""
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
                # A near-exact hit for this token cannot be beaten enough to
                # matter; skip the remaining fields.
                break
        if best <= 0.0:
            return 0.0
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
    """Resolve a qualified or bare tool name.

    Returns ``(entry, [])`` on success, or ``(None, candidates)`` where
    ``candidates`` is non-empty only for an ambiguous bare name.
    """
    qualified = {(entry.slug, entry.tool.name): entry for entry in catalog}
    if "." in requested:
        slug, _, tool_name = requested.partition(".")
        entry = qualified.get((slug, tool_name))
        return (entry, []) if entry is not None else (None, [])
    matches = [entry for entry in catalog if entry.tool.name == requested]
    if len(matches) == 1:
        return matches[0], []
    if len(matches) > 1:
        return None, sorted(
            f"{entry.slug}.{entry.tool.name}" for entry in matches
        )
    return None, []


def _not_found_text(requested: str, candidates: Sequence[str]) -> str:
    if candidates:
        return _failure_text(
            _NOT_FOUND,
            f"Tool '{requested}' is ambiguous. Use one of: {', '.join(candidates)}.",
        )
    return _failure_text(_NOT_FOUND, f"No tool named '{requested}' is available.")


async def _visible_catalog(
    catalog: Callable[[], Sequence[CatalogEntry]],
    enabled: Callable[[str], Awaitable[bool]] | None,
) -> list[CatalogEntry]:
    """Return the enabled subset of the *current* catalog.

    A provider failure never hides a plugin: it is logged (slug only) and the
    plugin is treated as enabled, so a Redis blip cannot break search.

    The flag lookups are gathered (not awaited one by one) and, crucially, the
    final snapshot is taken AFTER every await. The caller resolves and begins
    dispatch synchronously from this result, so a generation retired during the
    lookups can never be used: ``begin_call`` then counts against a snapshot
    that is live at the moment it runs.
    """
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
    """Redact plugin-derived failure text, failing closed on any error.

    With no redactor configured the text is returned unchanged (unit-test mode),
    exactly like :meth:`_PluginTool._redact_failure`.
    """
    if redact is None:
        return text
    if captured is None:
        return fallback
    try:
        return redact(text, captured)
    except Exception:
        return fallback


class _MetaTool(FastMCPTool):
    """A FastMCP tool whose async body is supplied as a closure.

    Stored as a :class:`PrivateAttr` so the pydantic model does not try to
    serialise it. Raising :class:`~fastmcp.exceptions.ToolError` from the body
    preserves the exact safe message on the wire.
    """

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


def build_multiplexer_app(
    catalog: Catalog,
    host: PluginHost,
    *,
    secrets_for: SecretsForSlug | None = None,
    redact: Redact | None = None,
    enabled: Callable[[str], Awaitable[bool]] | None = None,
    name: str = "custom-mcp",
) -> StarletteWithLifespan:
    """Build the streamable-HTTP app exposing ``search_tool`` and ``call_tool``.

    ``catalog`` is evaluated per request, so the app always sees the router's live
    mount table. ``enabled(slug)`` excludes plugins opted out of the multiplexed
    channel (a provider failure counts as enabled). ``secrets_for``/``redact``
    enable per-slug redaction of plugin-derived failures; without a redactor the
    text is left unchanged.
    """
    search_validator = Draft202012Validator(SEARCH_SCHEMA)
    call_validator = Draft202012Validator(CALL_SCHEMA)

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
        # Ranking is pure CPU and must never stall the single event loop.
        payload = await asyncio.to_thread(
            _search_payload, entries, query, page, page_size
        )
        return ToolResult(
            content=json.dumps(payload), structured_content=payload
        )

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
        entries = await _visible_catalog(catalog, enabled)
        # No await between this snapshot and begin_call: the resolved generation
        # is guaranteed to still be the published one when the call is counted.
        target, candidates = _resolve_tool(entries, requested)
        if target is None:
            raise ToolError(_not_found_text(requested, candidates))

        schema_error = _first_argument_error(
            Draft202012Validator(target.tool.input_schema), tool_arguments
        )
        if schema_error is not None:
            raise ToolError(
                _failure_text(
                    _INVALID_ARGUMENTS,
                    _argument_error_message(
                        f"{target.slug}.{target.tool.name}", schema_error
                    ),
                )
            )

        if target.runtime.status is Status.NOT_CONNECTED:
            raise ToolError(
                _failure_text(
                    _NOT_CONNECTED,
                    f"Plugin '{target.slug}' is not connected. "
                    "Reconnect it in the dashboard.",
                )
            )

        fallback = _failure_text(_INTERNAL_ERROR, _INTERNAL_MESSAGE)
        # Count this dispatch against the target slug's mounted generation so a
        # concurrent reload/replace drains it before sealing/replacing the runtime
        # (the same guarantee a direct ``/mcp/{slug}`` POST gets). Do this BEFORE
        # the secret-capture await so a swap cannot seal the runtime in between.
        if target.begin_call is not None:
            target.begin_call()
        try:
            captured = (
                await _capture_secrets(secrets_for, target.slug)
                if redact is not None
                else None
            )
            try:
                result = await host.call(
                    target.runtime, "invoke_tool", target.tool.name, tool_arguments
                )
            except PluginCallError as exc:
                raise ToolError(
                    _redact_failure(
                        _failure_text(
                            exc.kind,
                            exc.safe_message,
                            exc.kind in _RETRYABLE_HOST_KINDS,
                        ),
                        captured=captured,
                        redact=redact,
                        fallback=fallback,
                    )
                ) from None
            except Exception:
                raise ToolError(fallback) from None
        finally:
            if target.end_call is not None:
                target.end_call()

        if not isinstance(result, PluginToolResult):
            raise ToolError(fallback)

        if result.ok:
            payload = result.result
            if not isinstance(payload, dict):
                raise ToolError(fallback)
            return ToolResult(
                content=json.dumps(payload), structured_content=payload
            )

        failure = result.error
        if failure is None:
            raise ToolError(fallback)
        raise ToolError(
            _redact_failure(
                _failure_text(failure.code, failure.message, failure.retryable),
                captured=captured,
                redact=redact,
                fallback=fallback,
            )
        )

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
                "validated against the tool's schema before dispatch."
            ),
            parameters=CALL_SCHEMA,
            impl=_call,
        )
    )
    return server.http_app(path="/", stateless_http=True, json_response=True)


__all__ = ["CatalogEntry", "build_multiplexer_app"]
