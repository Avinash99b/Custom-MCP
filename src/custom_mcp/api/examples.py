"""Dashboard "Plugin Examples" repository settings, scan and install endpoints.

Authentication and CSRF protection are inherited from the ASGI middleware.
Handlers only read app state; all GitHub HTTP work runs in worker threads via
``asyncio.to_thread`` so the event loop is never blocked.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from custom_mcp.api.errors import error_response, plugin_error
from custom_mcp.api.plugins import (
    _BodyTooLargeError,
    _BoundedReceive,
    _declared_length,
)
from custom_mcp.examples import (
    EXAMPLES_STATE_KEY,
    ExampleInstallError,
    ExamplesScanError,
    build_example_zip,
    normalize_repo_url,
    safe_reason,
    scan_repository,
)
from custom_mcp.logging import get_logger
from custom_mcp.plugins.manager import PluginExistsError, PluginManager, is_valid_slug
from custom_mcp.plugins.manifest import ManifestError
from custom_mcp.plugins.packaging import InvalidPluginError, PackageTooLargeError

logger = get_logger("examples.api")

_SETTINGS_BODY_LIMIT = 8 * 1024
_INSTALL_BODY_LIMIT = 64 * 1024
_MAX_INSTALL_SLUGS = 50
_NO_STORE = {"Cache-Control": "no-store"}


def _manager(request: Request) -> PluginManager:
    manager = request.app.state.plugin_manager
    if not isinstance(manager, PluginManager):
        raise RuntimeError("plugin manager is not configured")
    return manager


def _json(payload: Any, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers=_NO_STORE)


async def _read_json_body(request: Request, limit: int) -> dict[str, Any] | Response:
    """Read a bounded JSON object body or return a safe error response."""
    declared = _declared_length(request)
    if declared is not None and declared < 0:
        return plugin_error("invalid_request", "The request body is invalid.")
    if declared is not None and declared > limit:
        return plugin_error("payload_too_large", "The request body is too large.")

    bounded = Request(
        request.scope,
        receive=_BoundedReceive(request._receive, limit),
    )
    try:
        raw = await bounded.body()
    except _BodyTooLargeError:
        return plugin_error("payload_too_large", "The request body is too large.")
    try:
        parsed = json.loads(raw) if raw.strip() else None
    except (TypeError, ValueError):
        return plugin_error("invalid_request", "The request body is invalid.")
    if not isinstance(parsed, dict):
        return plugin_error("invalid_request", "The request body must be a JSON object.")
    return parsed


async def _read_repo_url(request: Request) -> str | None:
    state = request.app.state.state_async
    raw = await state.get(EXAMPLES_STATE_KEY)
    if not isinstance(raw, str) or not raw:
        return None
    return normalize_repo_url(raw)


def _installed_map(rows: Sequence[Mapping[str, Any]]) -> dict[str, str | None]:
    installed: dict[str, str | None] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        slug = row.get("slug")
        if not isinstance(slug, str):
            continue
        version = row.get("version")
        installed[slug] = version if isinstance(version, str) else None
    return installed


def _failed_result(slug: str, code: str, message: str) -> dict[str, Any]:
    return {
        "slug": slug,
        "outcome": "failed",
        "message": message,
        "error": code,
    }


def _exists_result(slug: str) -> dict[str, Any]:
    return {
        "slug": slug,
        "outcome": "exists",
        "message": f"{slug} is already installed.",
    }


async def get_settings(request: Request) -> Response:
    """Return the configured public GitHub repository URL (or null)."""
    return _json({"repo_url": await _read_repo_url(request)})


async def put_settings(request: Request) -> Response:
    """Set, normalize or clear the configured public GitHub repository URL."""
    body = await _read_json_body(request, _SETTINGS_BODY_LIMIT)
    if isinstance(body, Response):
        return body
    raw_url = body.get("repo_url")
    state = request.app.state.state_async
    if raw_url is None or raw_url == "":
        await state.delete(EXAMPLES_STATE_KEY)
        return _json({"repo_url": None})
    if not isinstance(raw_url, str):
        return plugin_error("invalid_request", "The repository URL is invalid.")
    normalized = normalize_repo_url(raw_url)
    if normalized is None:
        return plugin_error(
            "invalid_request",
            "Provide a public GitHub repository URL like "
            "https://github.com/owner/repo.",
        )
    await state.set(EXAMPLES_STATE_KEY, normalized)
    return _json({"repo_url": normalized})


async def list_examples(request: Request) -> Response:
    """Scan the configured repository's plugin_examples folder live."""
    repo_url = await _read_repo_url(request)
    if repo_url is None:
        return _json(
            {
                "configured": False,
                "repo_url": None,
                "branch": None,
                "examples": [],
                "warnings": [],
            }
        )
    manager = _manager(request)
    installed = _installed_map(await manager.summaries())
    try:
        payload = await asyncio.to_thread(
            scan_repository,
            repo_url,
            installed=installed,
            core_version=manager.core_version,
        )
    except ExamplesScanError as exc:
        return error_response(exc.status_code, exc.code, exc.message)
    return _json(payload)


async def install_examples(request: Request) -> Response:
    """Install or replace selected plugin examples from the configured repository."""
    body = await _read_json_body(request, _INSTALL_BODY_LIMIT)
    if isinstance(body, Response):
        return body

    slugs = body.get("slugs")
    if (
        not isinstance(slugs, list)
        or not slugs
        or len(slugs) > _MAX_INSTALL_SLUGS
    ):
        return plugin_error(
            "invalid_request",
            f"Provide between 1 and {_MAX_INSTALL_SLUGS} plugin slugs.",
        )
    if any(not isinstance(slug, str) or not is_valid_slug(slug) for slug in slugs):
        return plugin_error("invalid_request", "One or more plugin slugs are invalid.")
    if len(set(slugs)) != len(slugs):
        return plugin_error("invalid_request", "Plugin slugs must be unique.")

    replace = body.get("replace", False)
    if not isinstance(replace, bool):
        return plugin_error(
            "invalid_request", "The 'replace' field must be a boolean."
        )

    repo_url = await _read_repo_url(request)
    if repo_url is None:
        return plugin_error(
            "invalid_request", "Configure a GitHub repository first."
        )

    manager = _manager(request)
    installed = _installed_map(await manager.summaries())
    try:
        scan = await asyncio.to_thread(
            scan_repository,
            repo_url,
            installed=installed,
            core_version=manager.core_version,
        )
    except ExamplesScanError as exc:
        return error_response(exc.status_code, exc.code, exc.message)

    examples_by_slug: dict[str, dict[str, Any]] = {}
    raw_examples = scan.get("examples")
    if isinstance(raw_examples, list):
        for item in raw_examples:
            if isinstance(item, dict) and isinstance(item.get("slug"), str):
                examples_by_slug[item["slug"]] = item
    branch = scan.get("branch")
    if not isinstance(branch, str):
        return error_response(
            502, "upstream_error", "The GitHub repository could not be read."
        )

    results: list[dict[str, Any]] = []
    summary = {"installed": 0, "replaced": 0, "exists": 0, "failed": 0}
    for slug in slugs:
        assert isinstance(slug, str)
        example = examples_by_slug.get(slug)
        if example is None:
            results.append(
                _failed_result(
                    slug,
                    "not_found",
                    "No matching plugin example was found.",
                )
            )
            summary["failed"] += 1
            continue
        if example.get("valid") is not True:
            results.append(
                _failed_result(
                    slug,
                    "invalid_example",
                    "The plugin example is invalid.",
                )
            )
            summary["failed"] += 1
            continue
        if slug in installed:
            if not replace:
                results.append(_exists_result(slug))
                summary["exists"] += 1
                continue
            existed = True
        else:
            existed = False
        files = example.get("files")
        if not isinstance(files, list) or not all(
            isinstance(item, str) for item in files
        ):
            results.append(
                _failed_result(
                    slug,
                    "invalid_example",
                    "The plugin example is invalid.",
                )
            )
            summary["failed"] += 1
            continue
        directory = example.get("directory")
        if not isinstance(directory, str) or not directory:
            directory = slug
        try:
            zip_bytes = await asyncio.to_thread(
                build_example_zip,
                repo_url,
                branch,
                slug,
                files,
                max_zip_bytes=manager.max_plugin_zip_bytes,
                directory=directory,
                core_version=manager.core_version,
            )
        except ExampleInstallError as exc:
            results.append(_failed_result(slug, exc.code, exc.message))
            summary["failed"] += 1
            continue
        except Exception as exc:
            logger.warning(
                "example_install_prepare_failed",
                extra={
                    "extra_fields": {
                        "slug": slug,
                        "error_type": type(exc).__name__,
                    }
                },
                exc_info=True,
            )
            results.append(
                _failed_result(
                    slug,
                    "install_failed",
                    "The plugin example could not be prepared.",
                )
            )
            summary["failed"] += 1
            continue

        try:
            record = await manager.install(
                zip_bytes, mode="replace" if replace else "reject"
            )
        except PluginExistsError:
            results.append(_exists_result(slug))
            summary["exists"] += 1
            continue
        except PackageTooLargeError:
            results.append(
                _failed_result(
                    slug,
                    "payload_too_large",
                    "The plugin package is too large.",
                )
            )
            summary["failed"] += 1
            continue
        except (ManifestError, InvalidPluginError) as exc:
            results.append(
                _failed_result(
                    slug,
                    "invalid_plugin",
                    safe_reason(str(exc), "The plugin package is invalid."),
                )
            )
            summary["failed"] += 1
            continue
        except Exception as exc:
            logger.warning(
                "example_install_failed",
                extra={
                    "extra_fields": {
                        "slug": slug,
                        "error_type": type(exc).__name__,
                    }
                },
                exc_info=True,
            )
            results.append(
                _failed_result(
                    slug,
                    "install_failed",
                    "The plugin could not be installed.",
                )
            )
            summary["failed"] += 1
            continue

        outcome = "replaced" if existed else "installed"
        summary[outcome] += 1
        version = record.manifest.version if record.manifest is not None else None
        results.append(
            {
                "slug": slug,
                "outcome": outcome,
                "message": (
                    f"Replaced {slug}." if outcome == "replaced" else f"Added {slug}."
                ),
                "detail": {
                    "slug": record.slug,
                    "version": version,
                    "load_state": record.load_state,
                },
            }
        )
    return _json({"results": results, "summary": summary})


examples_routes = [
    Route("/api/examples/settings", get_settings, methods=["GET"]),
    Route("/api/examples/settings", put_settings, methods=["PUT"]),
    Route("/api/examples/install", install_examples, methods=["POST"]),
    Route("/api/examples", list_examples, methods=["GET"]),
]

__all__ = [
    "examples_routes",
    "get_settings",
    "install_examples",
    "list_examples",
    "put_settings",
]
