"""Public GitHub repository scanner for dashboard plugin examples.

The scanner reads a configured public GitHub repository's ``plugin_examples/``
directory using GitHub's unauthenticated REST API and raw content host. All
requests go through :func:`github_get` so tests can monkeypatch a single module
level helper; responses are bounded and errors are mapped to safe messages that
never echo upstream bodies or exception text.
"""

from __future__ import annotations

import io
import json
import re
import stat
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from custom_mcp.logging import get_logger
from custom_mcp.plugins.manager import is_valid_slug
from custom_mcp.plugins.manifest import (
    CORE_VERSION,
    MANIFEST_FILENAME,
    ManifestError,
    parse_manifest,
)

logger = get_logger("examples")

EXAMPLES_STATE_KEY = "core:examples:repo_url"
EXAMPLES_DIR = "plugin_examples"

GITHUB_API_BASE = "https://api.github.com"
GITHUB_RAW_BASE = "https://raw.githubusercontent.com"
GITHUB_REQUEST_TIMEOUT = 10.0
GITHUB_HEADERS = {
    "User-Agent": "Custom-MCP",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

MAX_EXAMPLES = 200
MAX_EXAMPLE_FILES = 2000
MAX_MANIFEST_BYTES = 256 * 1024
MAX_SOURCE_FILE_BYTES = 20 * 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024
MAX_TREE_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_RESPONSE_BYTES = MAX_SOURCE_FILE_BYTES
MAX_UNCOMPRESSED_RATIO = 5
_MAX_REASON_LENGTH = 200

NOT_FOUND_MESSAGE = "Repository or plugin_examples folder not found."
RATE_LIMITED_MESSAGE = "GitHub rate limit exceeded. Try again later."
UPSTREAM_ERROR_MESSAGE = "The GitHub repository could not be read. Try again later."
TREE_TRUNCATED_WARNING = (
    "The repository tree is truncated; some plugin examples may be missing."
)

_OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
_REPO_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
_DIR_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
_MAX_URL_LENGTH = 512


@dataclass(frozen=True, slots=True)
class GitHubResponse:
    """A bounded HTTP response from the GitHub helper."""

    status_code: int
    content: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


class ExamplesScanError(Exception):
    """A repository-level scan failure carrying an HTTP status and safe message."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


class ExampleInstallError(Exception):
    """A per-example install failure with a safe code and message."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def normalize_repo_url(value: object) -> str | None:
    """Validate and normalize a public GitHub repository URL.

    Accepts ``https://github.com/<owner>/<repo>`` with an optional trailing
    slash and optional ``.git`` suffix (case-insensitive scheme and host only).
    Returns the normalized URL or ``None`` when the input is not acceptable.
    """
    if not isinstance(value, str) or not value or len(value) > _MAX_URL_LENGTH:
        return None
    if any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "\\?#"
        for ch in value
    ):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() != "https":
        return None
    if parts.netloc.lower() != "github.com":
        return None
    if (
        parts.username is not None
        or parts.password is not None
        or parts.port is not None
    ):
        return None
    if parts.query or parts.fragment:
        return None
    path = parts.path
    if not path.startswith("/"):
        return None
    if path.endswith("/"):
        path = path[:-1]
    segments = path.split("/")
    if len(segments) != 3:
        return None
    owner, repo = segments[1], segments[2]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        return None
    if _OWNER_RE.fullmatch(owner) is None:
        return None
    if repo in (".", "..") or _REPO_RE.fullmatch(repo) is None:
        return None
    return f"https://github.com/{owner}/{repo}"


def parse_github_repo(url: str) -> tuple[str, str] | None:
    """Return ``(owner, repo)`` for a normalized repository URL."""
    normalized = normalize_repo_url(url)
    if normalized is None:
        return None
    remainder = normalized[len("https://github.com/") :]
    owner, _, repo = remainder.partition("/")
    if not owner or not repo:
        return None
    return owner, repo


def safe_reason(text: str, fallback: str) -> str:
    """Return a bounded, printable, single-line error reason."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in text)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return fallback
    return cleaned[:_MAX_REASON_LENGTH]


def github_get(
    url: str, *, max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
) -> GitHubResponse:
    """Fetch one GitHub URL with the fixed helper headers and a finite timeout.

    This is the single module-level HTTP helper used by the scanner; tests
    monkeypatch it to return fake responses without touching the network.
    """
    response = requests.get(
        url,
        headers=GITHUB_HEADERS,
        timeout=GITHUB_REQUEST_TIMEOUT,
        stream=True,
        allow_redirects=False,
    )
    try:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                break
        return GitHubResponse(
            status_code=response.status_code,
            content=b"".join(chunks),
            headers={
                str(key).lower(): str(value)
                for key, value in response.headers.items()
            },
        )
    finally:
        response.close()


def _malformed_upstream() -> ExamplesScanError:
    return ExamplesScanError(502, "upstream_error", UPSTREAM_ERROR_MESSAGE)


def _status_error(status_code: int) -> ExamplesScanError:
    if status_code == 404:
        return ExamplesScanError(404, "not_found", NOT_FOUND_MESSAGE)
    if status_code in (403, 429):
        return ExamplesScanError(429, "rate_limited", RATE_LIMITED_MESSAGE)
    return ExamplesScanError(502, "upstream_error", UPSTREAM_ERROR_MESSAGE)


def _fetch_bytes(
    url: str,
    *,
    max_bytes: int,
    context: str,
    not_found_ok: bool = False,
) -> bytes | None:
    """Fetch a bounded GitHub response, mapping failures to safe scan errors."""
    try:
        response = github_get(url, max_bytes=max_bytes)
    except Exception as exc:
        logger.warning(
            "github_request_failed",
            extra={
                "extra_fields": {
                    "context": context,
                    "error_type": type(exc).__name__,
                }
            },
        )
        raise _malformed_upstream() from None
    if response.status_code == 404 and not_found_ok:
        return None
    if not 200 <= response.status_code < 300:
        raise _status_error(response.status_code)
    return response.content


def _parse_json(content: bytes) -> Any:
    try:
        return json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _malformed_upstream() from None


def _safe_relative_parts(parts: Sequence[str]) -> bool:
    if not parts:
        return False
    for part in parts:
        if (
            not part
            or part in (".", "..")
            or "\\" in part
            or "\x00" in part
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in part)
        ):
            return False
    return True


def _allowed_file_parts(parts: Sequence[str]) -> bool:
    if not _safe_relative_parts(parts):
        return False
    for part in parts:
        if part.startswith("."):
            return False
        if part == "__pycache__":
            return False
    filename = parts[-1].lower()
    return not filename.endswith((".pyc", ".zip"))


def _manifest_url(owner: str, repo: str, branch: str, directory: str) -> str:
    return (
        f"{GITHUB_RAW_BASE}/{owner}/{repo}/{quote(branch, safe='')}/"
        f"{EXAMPLES_DIR}/{directory}/{MANIFEST_FILENAME}"
    )


def _example_file_url(
    owner: str, repo: str, branch: str, directory: str, relative_path: str
) -> str:
    return (
        f"{GITHUB_RAW_BASE}/{owner}/{repo}/{quote(branch, safe='')}/"
        f"{EXAMPLES_DIR}/{directory}/{quote(relative_path, safe='/')}"
    )


def _invalid_example(
    slug: str,
    *,
    directory: str,
    files: Sequence[str],
    installed: bool,
    installed_version: str | None,
    error: str,
) -> dict[str, Any]:
    return {
        "slug": slug,
        "display_name": slug,
        "description": "",
        "version": None,
        "auth_modes": [],
        "path": f"{EXAMPLES_DIR}/{directory}",
        "directory": directory,
        "files": list(files),
        "installed": installed,
        "installed_version": installed_version,
        "valid": False,
        "error": error,
    }


def scan_repository(
    repo_url: str,
    *,
    installed: Mapping[str, str | None],
    core_version: str = CORE_VERSION,
) -> dict[str, Any]:
    """Scan ``plugin_examples/`` in the configured repository.

    Returns the JSON response payload for ``GET /api/examples``. Raises
    :class:`ExamplesScanError` with a safe message on GitHub or shape failures.
    """
    normalized = normalize_repo_url(repo_url)
    parsed = parse_github_repo(normalized) if normalized is not None else None
    if normalized is None or parsed is None:
        raise ExamplesScanError(404, "not_found", NOT_FOUND_MESSAGE)
    owner, repo = parsed

    metadata_url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}"
    metadata_bytes = _fetch_bytes(
        metadata_url, max_bytes=MAX_METADATA_BYTES, context="repository"
    )
    assert metadata_bytes is not None
    if len(metadata_bytes) > MAX_METADATA_BYTES:
        raise _malformed_upstream()
    metadata = _parse_json(metadata_bytes)
    if not isinstance(metadata, dict):
        raise _malformed_upstream()
    branch = metadata.get("default_branch")
    if (
        not isinstance(branch, str)
        or not branch
        or any(
            ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in branch
        )
    ):
        raise _malformed_upstream()

    tree_url = (
        f"{GITHUB_API_BASE}/repos/{owner}/{repo}/git/trees/"
        f"{quote(branch, safe='')}?recursive=1"
    )
    tree_bytes = _fetch_bytes(tree_url, max_bytes=MAX_TREE_BYTES, context="tree")
    assert tree_bytes is not None
    if len(tree_bytes) > MAX_TREE_BYTES:
        raise _malformed_upstream()
    tree_payload = _parse_json(tree_bytes)
    if not isinstance(tree_payload, dict):
        raise _malformed_upstream()
    tree_entries = tree_payload.get("tree")
    if not isinstance(tree_entries, list):
        raise _malformed_upstream()

    warnings: list[str] = []
    if tree_payload.get("truncated") is True:
        warnings.append(TREE_TRUNCATED_WARNING)

    prefix = f"{EXAMPLES_DIR}/"
    has_examples_dir = False
    dir_files: dict[str, set[str]] = {}
    for entry in tree_entries:
        if not isinstance(entry, dict):
            raise _malformed_upstream()
        path = entry.get("path")
        kind = entry.get("type")
        if not isinstance(path, str) or not path or not isinstance(kind, str):
            raise _malformed_upstream()
        if path == EXAMPLES_DIR or path.startswith(prefix):
            has_examples_dir = True
        if kind != "blob" or not path.startswith(prefix):
            continue
        remainder = path[len(prefix) :]
        parts = remainder.split("/")
        if len(parts) < 2:
            continue
        dirname = parts[0]
        rel_parts = parts[1:]
        if _DIR_RE.fullmatch(dirname) is None:
            continue
        if not _allowed_file_parts(rel_parts):
            continue
        dir_files.setdefault(dirname, set()).add("/".join(rel_parts))

    if not has_examples_dir:
        raise ExamplesScanError(404, "not_found", NOT_FOUND_MESSAGE)

    directories = sorted(
        directory
        for directory, files in dir_files.items()
        if MANIFEST_FILENAME in files
    )
    if len(directories) > MAX_EXAMPLES:
        directories = directories[:MAX_EXAMPLES]
        warnings.append(f"Showing the first {MAX_EXAMPLES} plugin examples.")

    examples: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    for directory in directories:
        files = sorted(dir_files[directory])
        fallback_slug = directory
        fallback_installed = fallback_slug in installed
        fallback_version = (
            installed.get(fallback_slug) if fallback_installed else None
        )
        if not isinstance(fallback_version, str):
            fallback_version = None
        if len(files) > MAX_EXAMPLE_FILES:
            examples.append(
                _invalid_example(
                    fallback_slug,
                    directory=directory,
                    files=files[:MAX_EXAMPLE_FILES],
                    installed=fallback_installed,
                    installed_version=fallback_version,
                    error="Plugin example has too many files.",
                )
            )
            continue
        manifest_url = _manifest_url(owner, repo, branch, directory)
        manifest_bytes = _fetch_bytes(
            manifest_url,
            max_bytes=MAX_MANIFEST_BYTES,
            context="manifest",
            not_found_ok=True,
        )
        if manifest_bytes is None:
            examples.append(
                _invalid_example(
                    fallback_slug,
                    directory=directory,
                    files=files,
                    installed=fallback_installed,
                    installed_version=fallback_version,
                    error="Plugin manifest could not be loaded.",
                )
            )
            continue
        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            examples.append(
                _invalid_example(
                    fallback_slug,
                    directory=directory,
                    files=files,
                    installed=fallback_installed,
                    installed_version=fallback_version,
                    error="Plugin manifest is too large.",
                )
            )
            continue
        try:
            manifest = parse_manifest(manifest_bytes, core_version=core_version)
        except ManifestError as exc:
            examples.append(
                _invalid_example(
                    fallback_slug,
                    directory=directory,
                    files=files,
                    installed=fallback_installed,
                    installed_version=fallback_version,
                    error=safe_reason(str(exc), "Invalid plugin manifest."),
                )
            )
            continue
        except Exception:
            examples.append(
                _invalid_example(
                    fallback_slug,
                    directory=directory,
                    files=files,
                    installed=fallback_installed,
                    installed_version=fallback_version,
                    error="Invalid plugin manifest.",
                )
            )
            continue
        slug = manifest.name
        if not is_valid_slug(slug):
            examples.append(
                _invalid_example(
                    fallback_slug,
                    directory=directory,
                    files=files,
                    installed=fallback_installed,
                    installed_version=fallback_version,
                    error="Invalid plugin slug in manifest.",
                )
            )
            continue
        if slug in seen_slugs:
            warnings.append(
                f"Duplicate plugin slug '{slug}' ignored for "
                f"{EXAMPLES_DIR}/{directory}."
            )
            continue
        seen_slugs.add(slug)
        is_installed = slug in installed
        installed_version = installed.get(slug) if is_installed else None
        if not isinstance(installed_version, str):
            installed_version = None
        examples.append(
            {
                "slug": slug,
                "display_name": manifest.display_name,
                "description": manifest.description,
                "version": manifest.version,
                "auth_modes": [mode.value for mode in manifest.auth_modes],
                "path": f"{EXAMPLES_DIR}/{directory}",
                "directory": directory,
                "files": files,
                "installed": is_installed,
                "installed_version": installed_version,
                "valid": True,
                "error": None,
            }
        )

    examples.sort(key=lambda item: str(item["slug"]))
    return {
        "configured": True,
        "repo_url": normalized,
        "branch": branch,
        "examples": examples,
        "warnings": warnings,
    }


def build_example_zip(
    repo_url: str,
    branch: str,
    slug: str,
    files: Sequence[str],
    *,
    max_zip_bytes: int,
    directory: str | None = None,
    core_version: str = CORE_VERSION,
) -> bytes:
    """Download one example's files and build a deterministic plugin ZIP.

    ``directory`` is the name of the folder under ``plugin_examples/``; it may
    differ from the plugin slug declared in ``manifest.json``. Raises
    :class:`ExampleInstallError` with a safe code/message on failure.
    """
    parsed = parse_github_repo(repo_url)
    directory = directory or slug
    if (
        parsed is None
        or not is_valid_slug(slug)
        or _DIR_RE.fullmatch(directory) is None
    ):
        raise ExampleInstallError("invalid_example", "The plugin example is invalid.")
    if (
        not branch
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in branch)
    ):
        raise ExampleInstallError("upstream_error", UPSTREAM_ERROR_MESSAGE)
    owner, repo = parsed

    relative_paths: set[str] = set()
    for rel in files:
        if not isinstance(rel, str):
            raise ExampleInstallError(
                "invalid_example", "The plugin example contains an unsafe file path."
            )
        parts = rel.split("/")
        if not _allowed_file_parts(parts):
            raise ExampleInstallError(
                "invalid_example", "The plugin example contains an unsafe file path."
            )
        relative_paths.add(rel)
    if len(relative_paths) > MAX_EXAMPLE_FILES:
        raise ExampleInstallError(
            "invalid_example", "Plugin example has too many files."
        )
    if MANIFEST_FILENAME not in relative_paths:
        raise ExampleInstallError(
            "invalid_plugin", "The plugin example is missing manifest.json."
        )

    total_limit = max_zip_bytes * MAX_UNCOMPRESSED_RATIO
    per_file_limit = min(MAX_SOURCE_FILE_BYTES, total_limit)
    total_used = 0
    fetched: dict[str, bytes] = {}
    for rel in sorted(relative_paths):
        remaining = total_limit - total_used
        if remaining <= 0:
            raise ExampleInstallError(
                "payload_too_large", "The plugin package is too large."
            )
        limit = min(per_file_limit, remaining)
        url = _example_file_url(owner, repo, branch, directory, rel)
        try:
            content = _fetch_bytes(url, max_bytes=limit, context="example_file")
        except ExamplesScanError as exc:
            if exc.code == "rate_limited":
                message = RATE_LIMITED_MESSAGE
            elif exc.code == "not_found":
                message = "A plugin example file could not be found."
            else:
                message = "The plugin example could not be downloaded."
            raise ExampleInstallError(exc.code, message) from None
        if content is None:
            raise ExampleInstallError(
                "not_found", "A plugin example file could not be found."
            )
        if len(content) > limit:
            raise ExampleInstallError(
                "payload_too_large", "The plugin package is too large."
            )
        total_used += len(content)
        fetched[rel] = content

    manifest_bytes = fetched.get(MANIFEST_FILENAME)
    if manifest_bytes is None:
        raise ExampleInstallError(
            "invalid_plugin", "The plugin example is missing manifest.json."
        )
    try:
        manifest = parse_manifest(manifest_bytes, core_version=core_version)
    except ManifestError as exc:
        raise ExampleInstallError(
            "invalid_plugin",
            safe_reason(str(exc), "The plugin manifest is invalid."),
        ) from None
    except Exception:
        raise ExampleInstallError(
            "invalid_plugin", "The plugin manifest is invalid."
        ) from None
    if manifest.name != slug:
        raise ExampleInstallError(
            "invalid_plugin",
            "The plugin manifest name does not match the requested plugin slug.",
        )
    module_path = manifest.entry_module.replace(".", "/")
    if (
        f"{module_path}.py" not in fetched
        and f"{module_path}/__init__.py" not in fetched
    ):
        raise ExampleInstallError(
            "invalid_plugin", "The plugin entry module is missing."
        )

    buffer = io.BytesIO()
    with zipfile.ZipFile(
        buffer, "w", compression=zipfile.ZIP_DEFLATED
    ) as archive:
        for rel in sorted(fetched):
            info = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, fetched[rel])
    data = buffer.getvalue()
    if len(data) > max_zip_bytes:
        raise ExampleInstallError(
            "payload_too_large", "The plugin package is too large."
        )
    return data


__all__ = [
    "EXAMPLES_STATE_KEY",
    "GITHUB_API_BASE",
    "GITHUB_HEADERS",
    "GITHUB_RAW_BASE",
    "GITHUB_REQUEST_TIMEOUT",
    "MAX_EXAMPLES",
    "MAX_EXAMPLE_FILES",
    "MAX_MANIFEST_BYTES",
    "NOT_FOUND_MESSAGE",
    "RATE_LIMITED_MESSAGE",
    "UPSTREAM_ERROR_MESSAGE",
    "ExampleInstallError",
    "ExamplesScanError",
    "GitHubResponse",
    "build_example_zip",
    "github_get",
    "normalize_repo_url",
    "parse_github_repo",
    "safe_reason",
    "scan_repository",
]
