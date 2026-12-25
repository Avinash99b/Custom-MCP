"""Server-side result handles for the multiplexer and JavaScript scripts.

Stored results live in the SQLite state database under ``core:result:{id}`` with a TTL, so a
script or a later ``call_tool`` request can reference a value by handle without
sending the whole payload back through the model.  The ``core:`` namespace and
the TTL both keep these transient values out of backups.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import tempfile
from dataclasses import dataclass
from typing import Any, Protocol

from custom_mcp.storage.state import AsyncStateStore

RESULT_PREFIX = "res_"
RESULT_KEY_PREFIX = "core:result:"
RESULT_ID_RE = re.compile(r"res_[A-Za-z0-9_-]{1,128}")
PREVIEW_CHARS = 200


class ResultError(Exception):
    """A result-store failure with a stable client-safe code."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        self.code = code
        self.message = message
        self.retryable = retryable
        super().__init__(message)


class InvalidReference(Exception):
    """A ``$ref`` value could not be resolved before schema validation."""

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        self.message = f"Invalid result reference at {path}: {reason}."
        super().__init__(self.message)


class ResultStore(Protocol):
    """The narrow storage surface the multiplexer and scripts need."""

    async def save(self, value: Any) -> str: ...

    async def get(self, result_id: str) -> Any: ...


def preview_value(value: Any) -> str:
    """Return a compact, truncated JSON preview of a stored value."""
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        text = json.dumps(str(value), ensure_ascii=False)
    if len(text) <= PREVIEW_CHARS:
        return text
    return text[: PREVIEW_CHARS - 3] + "..."


@dataclass(slots=True)
class StateResultStore:
    """SQLite-backed result handles with a TTL and a per-value size cap."""

    state: AsyncStateStore
    ttl_seconds: int = 3600
    max_bytes: int = 1024 * 1024
    files_dir: str | None = None

    def __post_init__(self) -> None:
        if self.ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if self.max_bytes <= 0:
            raise ValueError("max_bytes must be positive")

    async def save(self, value: Any) -> str:
        try:
            payload = json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ResultError(
                "invalid_result", "The result is not JSON-serializable."
            ) from exc
        size = len(payload.encode("utf-8"))
        if size > self.max_bytes:
            raise ResultError(
                "result_too_large",
                f"Result is {size} bytes; the limit is {self.max_bytes} bytes.",
            )
        result_id = RESULT_PREFIX + secrets.token_urlsafe(18)
        key = RESULT_KEY_PREFIX + result_id
        try:
            if self.files_dir is not None:
                filename = f"{result_id}.json"
                await asyncio.to_thread(
                    self._write_file, self.files_dir, filename, payload
                )
                try:
                    await self.state.set_result_file(
                        key,
                        json.dumps({"file": filename}),
                        size=size,
                        ex=self.ttl_seconds,
                    )
                except Exception:
                    await asyncio.to_thread(
                        self._unlink, self.files_dir, filename
                    )
                    raise
            else:
                await self.state.set(key, payload, ex=self.ttl_seconds)
        except Exception as exc:
            raise ResultError(
                "result_store_unavailable",
                "Could not store the result.",
                retryable=True,
            ) from exc
        return result_id

    @staticmethod
    def _write_file(directory: str, filename: str, payload: str) -> None:
        os.makedirs(directory, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, os.path.join(directory, filename))
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_path)
            raise

    @staticmethod
    def _unlink(directory: str, filename: str) -> None:
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(directory, filename))

    async def _read_payload(self, raw: str) -> str:
        try:
            meta = json.loads(raw)
        except ValueError:
            return raw
        if (
            isinstance(meta, dict)
            and isinstance(meta.get("file"), str)
            and self.files_dir is not None
            and "/" not in meta["file"]
        ):
            try:
                return await asyncio.to_thread(
                    self._read_file, self.files_dir, meta["file"]
                )
            except OSError as exc:
                raise ResultError(
                    "not_found", "Stored result was not found or has expired."
                ) from exc
        return raw

    @staticmethod
    def _read_file(directory: str, filename: str) -> str:
        with open(os.path.join(directory, filename), encoding="utf-8") as handle:
            return handle.read()

    async def get(self, result_id: str) -> Any:
        if not isinstance(result_id, str) or RESULT_ID_RE.fullmatch(result_id) is None:
            raise ResultError(
                "not_found", "Stored result was not found or has expired."
            )
        try:
            raw = await self.state.get(RESULT_KEY_PREFIX + result_id)
        except Exception as exc:
            raise ResultError(
                "result_store_unavailable",
                "Could not read the stored result.",
                retryable=True,
            ) from exc
        if raw is None:
            raise ResultError(
                "not_found", "Stored result was not found or has expired."
            )
        try:
            payload = await self._read_payload(raw)
            return json.loads(payload)
        except ResultError:
            raise
        except (ValueError, OSError) as exc:
            raise ResultError(
                "not_found", "Stored result was not found or has expired."
            ) from exc


async def resolve_refs(value: Any, store: ResultStore | None) -> Any:
    """Replace every ``{"$ref": "res_...path"}`` in ``value`` recursively.

    A malformed, missing, expired or out-of-range reference raises
    :class:`InvalidReference`, which the multiplexer maps to
    ``invalid_arguments`` before schema validation runs.
    """

    async def _walk(node: Any, path: str) -> Any:
        if isinstance(node, dict):
            if set(node.keys()) == {"$ref"}:
                return await _lookup(node["$ref"], path)
            return {key: await _walk(item, f"{path}.{key}") for key, item in node.items()}
        if isinstance(node, list):
            return [
                await _walk(item, f"{path}[{index}]")
                for index, item in enumerate(node)
            ]
        return node

    async def _lookup(ref: Any, path: str) -> Any:
        if not isinstance(ref, str) or not ref:
            raise InvalidReference(path, "reference must be a non-empty string")
        if store is None:
            raise InvalidReference(path, "result storage is not available")
        parts = ref.split(".")
        result_id, remainder = parts[0], parts[1:]
        if RESULT_ID_RE.fullmatch(result_id) is None:
            raise InvalidReference(path, "reference id is malformed")
        try:
            current = await store.get(result_id)
        except ResultError as exc:
            if exc.code == "not_found":
                raise InvalidReference(
                    path, "stored result was not found or has expired"
                ) from None
            raise InvalidReference(path, "stored result could not be loaded") from None
        for segment in remainder:
            if isinstance(current, dict) and segment in current:
                current = current[segment]
            elif (
                isinstance(current, list)
                and segment.isdigit()
                and int(segment) < len(current)
            ):
                current = current[int(segment)]
            else:
                raise InvalidReference(path, "reference path was not found")
        return current

    return await _walk(value, "$")


__all__ = [
    "PREVIEW_CHARS",
    "RESULT_ID_RE",
    "RESULT_KEY_PREFIX",
    "RESULT_PREFIX",
    "InvalidReference",
    "ResultError",
    "ResultStore",
    "StateResultStore",
    "preview_value",
    "resolve_refs",
]
