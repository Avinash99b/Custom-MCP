"""Scoped plugin storage, core reserved-secret access and candidate transactions.

Plugins receive only scoped ``Storage`` views bound to the plugin slug and the
active account (``contextvars``). Keys beginning ``core.`` are readable but not
writable by plugin code; the core writes them through :meth:`set_core_secret`.
Values are strict JSON (no NaN/Infinity), serialized to at most 1 MiB, and secret
values are encrypted with AES-GCM by the SQLite state store.

Candidate transactions run a replacing constructor against a detached snapshot
of every account's data and secrets. Commit applies the delta in one SQLite
transaction; a failed commit rolls back atomically.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Lock, RLock
from typing import Any, Protocol

from custom_mcp.accounts import (
    DEFAULT_ACCOUNT,
    account_context,
    current_account,
)
from custom_mcp.plugins.manifest import SLUG_RE
from custom_mcp.plugins.seal import retired_writes_allowed
from custom_mcp.storage.state import (
    DATA_NAMESPACE,
    SECRET_NAMESPACE,
    AsyncStateStore,
    StateStore,
)
from mcp_plugin_sdk import PluginContext

KEY_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
PREFIX_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{0,128}")
MAX_VALUE_BYTES = 1024 * 1024
RESERVED_PREFIX = "core."
_NAMESPACES = frozenset({DATA_NAMESPACE, SECRET_NAMESPACE})
_REDACT_MIN_LENGTH = 6
_REDACTION = "***"

MAX_REDIS_DEADLINE_MS = 2**63 - 1
RECEIPT_PREFIX = "core:storage_commit:"
RECEIPT_TTL_SECONDS = 600


class StorageError(ValueError):
    """Base class for scoped-storage validation errors."""


class InvalidSlugError(StorageError):
    """The slug is not a valid plugin identifier."""


class InvalidKeyError(StorageError):
    """The storage key does not match the permitted pattern."""


class InvalidPrefixError(StorageError):
    """The key prefix is not permitted for listing."""


class InvalidValueError(StorageError):
    """The value is not strict JSON or exceeds the size limit."""


class InvalidTtlError(StorageError):
    """The TTL is not a positive, representable integer."""


class StorageDecodeError(StorageError):
    """A stored value is not valid JSON."""


class TransactionStateError(StorageError):
    """A storage transaction was committed or discarded more than once."""


class CommitOutcomeUnknown(StorageError):
    """A commit's server-side outcome could not be reconciled with the receipt."""


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or SLUG_RE.fullmatch(slug) is None:
        raise InvalidSlugError(f"invalid plugin slug: {slug!r}")
    return slug


def validate_key(key: str) -> str:
    if not isinstance(key, str) or KEY_PATTERN.fullmatch(key) is None:
        raise InvalidKeyError(f"invalid storage key: {key!r}")
    return key


def validate_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or PREFIX_PATTERN.fullmatch(prefix) is None:
        raise InvalidPrefixError(f"invalid key prefix: {prefix!r}")
    return prefix


def validate_ttl(ttl: int | None) -> int | None:
    if ttl is None:
        return None
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl <= 0:
        raise InvalidTtlError(f"ttl must be a positive integer, got {ttl!r}")
    return ttl


def validate_representable_ttl(ttl: int, now_ms: int | None = None) -> int:
    checked = validate_ttl(ttl)
    assert checked is not None
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if checked > (MAX_REDIS_DEADLINE_MS - now_ms) // 1000:
        raise InvalidTtlError("ttl is not representable as a storage expiry")
    return checked


def encode_value(value: Any) -> str:
    try:
        text = json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        encoded = text.encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidValueError("value is not JSON-serializable") from exc
    if len(encoded) > MAX_VALUE_BYTES:
        raise InvalidValueError("value exceeds the 1 MiB JSON limit")
    return text


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"invalid JSON constant {name}")


def decode_value(raw: str) -> Any:
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise StorageDecodeError("stored value is not valid JSON") from exc


def _decode_or_raw(raw: str) -> Any:
    try:
        return decode_value(raw)
    except StorageDecodeError:
        return raw


def _string_leaves(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        leaves: list[str] = []
        for item in value.values():
            leaves.extend(_string_leaves(item))
        return leaves
    if isinstance(value, (list, tuple)):
        leaves = []
        for item in value:
            leaves.extend(_string_leaves(item))
        return leaves
    return []


def _redact_text(text: str, secrets: Iterable[str]) -> str:
    ordered = sorted(
        {secret for secret in secrets if len(secret) >= _REDACT_MIN_LENGTH},
        key=len,
        reverse=True,
    )
    for secret in ordered:
        if secret in text:
            text = text.replace(secret, _REDACTION)
    return text


_SEP = "\x00"


def _compose(account: str, key: str) -> str:
    return f"{account}{_SEP}{key}"


def _split_composite(composite: str) -> tuple[str, str]:
    account, _, key = composite.partition(_SEP)
    return account, key


class _StorageBackend(Protocol):
    def get_raw(self, key: str) -> str | None: ...

    def set_raw(self, key: str, payload: str, ttl: int | None) -> None: ...

    def delete_raw(self, key: str) -> bool: ...

    def list_raw(self, prefix: str) -> list[str]: ...

    def current_string_values(self) -> list[str]: ...


class _LiveBackend:
    def __init__(self, state: StateStore, slug: str, namespace: str) -> None:
        self._state = state
        self._slug = slug
        self._namespace = namespace

    def get_raw(self, key: str) -> str | None:
        account, inner = _split_composite(key)
        return self._state.plugin_get(self._slug, account, self._namespace, inner)

    def set_raw(self, key: str, payload: str, ttl: int | None) -> None:
        if ttl is not None:
            validate_representable_ttl(ttl)
        account, inner = _split_composite(key)
        self._state.plugin_set(
            self._slug, account, self._namespace, inner, payload, ttl
        )

    def delete_raw(self, key: str) -> bool:
        account, inner = _split_composite(key)
        return self._state.plugin_delete(
            self._slug, account, self._namespace, inner
        )

    def list_raw(self, prefix: str) -> list[str]:
        items = self._state.plugin_namespace_items(self._slug, self._namespace)
        return sorted(
            _compose(account, key)
            for account, key, _payload, _expires in items
            if _compose(account, key).startswith(prefix)
        )

    def current_string_values(self) -> list[str]:
        leaves: list[str] = []
        for account, _key, payload, _expires in self._state.plugin_namespace_items(
            self._slug, self._namespace
        ):
            del account
            leaves.extend(_string_leaves(_decode_or_raw(payload)))
        return leaves


@dataclass(frozen=True, slots=True)
class _NamespaceSnapshot:
    values: dict[str, str]
    monotonic_deadlines: dict[str, float | None]
    unix_deadlines_ms: dict[str, int | None]


def _snapshot_string_leaves(snapshot: _NamespaceSnapshot) -> tuple[str, ...]:
    leaves: list[str] = []
    for raw in snapshot.values.values():
        leaves.extend(_string_leaves(_decode_or_raw(raw)))
    return tuple(leaves)


class _StagingBackend:
    def __init__(
        self,
        snapshot: _NamespaceSnapshot,
        lock: RLock,
        clock: Callable[[], float],
        wall_clock: Callable[[], float],
    ) -> None:
        self._lock = lock
        self._clock = clock
        self._wall_clock = wall_clock
        self._base_values = dict(snapshot.values)
        self._base_monotonic = dict(snapshot.monotonic_deadlines)
        self._base_unix_ms = dict(snapshot.unix_deadlines_ms)
        self._values: dict[str, str] = {}
        self._monotonic: dict[str, float | None] = {}
        self._unix_ms: dict[str, int | None] = {}
        self._deleted: set[str] = set()

    def get_raw(self, key: str) -> str | None:
        with self._lock:
            current = self._current(key)
            return None if current is None else current[0]

    def set_raw(self, key: str, payload: str, ttl: int | None) -> None:
        with self._lock:
            now_wall_ms = int(self._wall_clock() * 1000)
            if ttl is None:
                deadline_monotonic: float | None = None
                deadline_ms: int | None = None
            else:
                validate_representable_ttl(ttl, now_wall_ms)
                deadline_monotonic = self._clock() + ttl
                deadline_ms = now_wall_ms + ttl * 1000
            self._deleted.discard(key)
            self._values[key] = payload
            self._monotonic[key] = deadline_monotonic
            self._unix_ms[key] = deadline_ms

    def delete_raw(self, key: str) -> bool:
        with self._lock:
            existed = self._current(key) is not None
            if existed:
                self._deleted.add(key)
                self._values.pop(key, None)
                self._monotonic.pop(key, None)
                self._unix_ms.pop(key, None)
            return existed

    def list_raw(self, prefix: str) -> list[str]:
        with self._lock:
            return sorted(
                key
                for key in set(self._base_values) | set(self._values)
                if key.startswith(prefix) and self._current(key) is not None
            )

    def changes(self) -> tuple[dict[str, tuple[str, int | None]], set[str]]:
        with self._lock:
            sets: dict[str, tuple[str, int | None]] = {}
            deletes: set[str] = set()
            for key in self._values:
                current = self._current(key)
                if current is None:
                    if key in self._base_values:
                        deletes.add(key)
                    continue
                sets[key] = (current[0], self._unix_ms.get(key))
            for key in self._deleted:
                if key in self._base_values:
                    deletes.add(key)
            return sets, deletes

    def current_string_values(self) -> list[str]:
        with self._lock:
            leaves: list[str] = []
            for key in set(self._base_values) | set(self._values):
                current = self._current(key)
                if current is None:
                    continue
                leaves.extend(_string_leaves(_decode_or_raw(current[0])))
            return leaves

    def _current(self, key: str) -> tuple[str, float | None] | None:
        if key in self._deleted:
            return None
        if key in self._values:
            payload = self._values[key]
            deadline = self._monotonic.get(key)
        elif key in self._base_values:
            payload = self._base_values[key]
            deadline = self._base_monotonic.get(key)
        else:
            return None
        if deadline is not None and self._clock() >= deadline:
            return None
        return payload, deadline


class _StorageFacade:
    def __init__(
        self,
        backend: _StorageBackend,
        *,
        slug: str,
        namespace: str,
        allow_reserved: bool,
        seal: Event | None = None,
        account_id: str | None = None,
    ) -> None:
        self._backend = backend
        self._slug = slug
        self._namespace = namespace
        self._allow_reserved = allow_reserved
        self._seal = seal
        self._account_id = account_id

    def _account(self) -> str:
        return self._account_id if self._account_id is not None else current_account()

    def _backend_key(self, key: str) -> str:
        return _compose(self._account(), key)

    def get(self, key: str, default: Any = None) -> Any:
        raw = self._backend.get_raw(self._backend_key(validate_key(key)))
        if raw is None:
            return default
        return decode_value(raw)

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        if self._sealed():
            return
        checked = validate_key(key)
        self._guard_reserved(checked)
        self._backend.set_raw(
            self._backend_key(checked), encode_value(value), validate_ttl(ttl)
        )

    def delete(self, key: str) -> bool:
        if self._sealed():
            return False
        checked = validate_key(key)
        self._guard_reserved(checked)
        return self._backend.delete_raw(self._backend_key(checked))

    def list_keys(self, prefix: str = "") -> list[str]:
        account_prefix = _compose(self._account(), validate_prefix(prefix))
        account = self._account()
        return [
            key[len(account) + len(_SEP) :]
            for key in self._backend.list_raw(account_prefix)
            if key.startswith(account + _SEP)
        ]

    def _sealed(self) -> bool:
        if self._seal is None or not self._seal.is_set():
            return False
        if self._namespace == SECRET_NAMESPACE:
            return True
        return not retired_writes_allowed()

    def _guard_reserved(self, key: str) -> None:
        if key.startswith(RESERVED_PREFIX) and not self._allow_reserved:
            raise PermissionError(f"storage key {key!r} is reserved for core writes")


class ScopedStorage(_StorageFacade):
    def __init__(
        self,
        state: StateStore,
        slug: str,
        *,
        namespace: str = DATA_NAMESPACE,
        allow_reserved: bool = False,
        seal: Event | None = None,
        account_id: str | None = None,
    ) -> None:
        if namespace not in _NAMESPACES:
            raise StorageError(f"unknown storage namespace: {namespace!r}")
        checked = validate_slug(slug)
        super().__init__(
            _LiveBackend(state, checked, namespace),
            slug=checked,
            namespace=namespace,
            allow_reserved=allow_reserved,
            seal=seal,
            account_id=account_id,
        )


class StorageProxy(_StorageFacade):
    def __init__(
        self,
        backend: _StorageBackend,
        *,
        slug: str,
        namespace: str,
        allow_reserved: bool,
        lock: RLock,
        seal: Event | None = None,
        account_id: str | None = None,
    ) -> None:
        super().__init__(
            backend,
            slug=slug,
            namespace=namespace,
            allow_reserved=allow_reserved,
            seal=seal,
            account_id=account_id,
        )
        self._lock = lock

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return super().get(key, default)

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        with self._lock:
            super().set(key, value, ttl)

    def delete(self, key: str) -> bool:
        with self._lock:
            return super().delete(key)

    def list_keys(self, prefix: str = "") -> list[str]:
        with self._lock:
            return super().list_keys(prefix)

    def current_string_values(self) -> list[str]:
        with self._lock:
            return self._backend.current_string_values()

    def rebind(self, backend: _StorageBackend) -> None:
        with self._lock:
            self._backend = backend


@dataclass(frozen=True, slots=True)
class StorageSnapshot:
    data: dict[str, Any]
    secrets: dict[str, Any]


class StorageTransaction:
    def __init__(
        self,
        manager: StorageManager,
        slug: str,
        *,
        callback_url: str,
        log: Callable[[str, str], None],
        data_snapshot: _NamespaceSnapshot,
        secret_snapshot: _NamespaceSnapshot,
        clock: Callable[[], float],
        wall_clock: Callable[[], float],
        initial_secret_strings: tuple[str, ...],
    ) -> None:
        self._manager = manager
        self._slug = slug
        self._commit_id = uuid.uuid4().hex
        self._initial_secret_strings = initial_secret_strings
        self._state = "open"
        self._lock: RLock = RLock()
        self._state_lock: Lock = Lock()
        self.seal: Event = Event()
        self._data_backend = _StagingBackend(data_snapshot, self._lock, clock, wall_clock)
        self._secret_backend = _StagingBackend(
            secret_snapshot, self._lock, clock, wall_clock
        )
        self._data_proxy = StorageProxy(
            self._data_backend,
            slug=slug,
            namespace=DATA_NAMESPACE,
            allow_reserved=False,
            lock=self._lock,
            seal=self.seal,
        )
        self._secret_proxy = StorageProxy(
            self._secret_backend,
            slug=slug,
            namespace=SECRET_NAMESPACE,
            allow_reserved=False,
            lock=self._lock,
            seal=self.seal,
        )
        self._context = PluginContext(
            slug=slug,
            storage=self._data_proxy,
            secrets=self._secret_proxy,
            log=self._wrap_log(log),
            callback_url=callback_url,
            account_resolver=current_account,
        )

    @property
    def context(self) -> PluginContext:
        return self._context

    @property
    def state(self) -> str:
        return self._state

    @property
    def commit_id(self) -> str:
        return self._commit_id

    def redact(self, text: str) -> str:
        secrets = set(self._initial_secret_strings)
        secrets.update(self._secret_proxy.current_string_values())
        with contextlib.suppress(Exception):
            secrets.update(
                self._manager.live_backend(
                    self._slug, SECRET_NAMESPACE
                ).current_string_values()
            )
        return _redact_text(text, secrets)

    def _wrap_log(self, base_log: Callable[[str, str], None]) -> Callable[[str, str], None]:
        def wrapper(level: str, message: str) -> None:
            if self.seal.is_set():
                return
            base_log(level, self.redact(message))

        return wrapper

    async def commit(self) -> None:
        if not self._state_lock.acquire(blocking=False):
            raise TransactionStateError("storage transaction commit is in progress")
        try:
            if self._state != "open":
                raise TransactionStateError("storage transaction is not open")
            self._state = "committing"
        finally:
            self._state_lock.release()

        task = asyncio.ensure_future(asyncio.to_thread(self._commit_worker))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await self._settle(task)
            raise

    def _commit_worker(self) -> None:
        with self._lock:
            sets, deletes = self._collect_ops()
            try:
                outcome = self._manager.apply_delta(self._commit_id, sets, deletes)
            except BaseException as exc:
                self._reconcile_after_failure(exc)
                return
            self._apply_outcome(outcome)

    def _collect_ops(self) -> tuple[dict[str, tuple[str, int | None]], set[str]]:
        sets: dict[str, tuple[str, int | None]] = {}
        deletes: set[str] = set()
        data_sets, data_deletes = self._data_backend.changes()
        self._merge(data_sets, data_deletes, sets, deletes, DATA_NAMESPACE)
        secret_sets, secret_deletes = self._secret_backend.changes()
        self._merge(secret_sets, secret_deletes, sets, deletes, SECRET_NAMESPACE)
        return sets, deletes

    def _merge(
        self,
        ns_sets: dict[str, tuple[str, int | None]],
        ns_deletes: set[str],
        sets: dict[str, tuple[str, int | None]],
        deletes: set[str],
        namespace: str,
    ) -> None:
        for composite, value in ns_sets.items():
            account, key = _split_composite(composite)
            sets[f"patch:{self._slug}:{account}:{namespace}:{key}"] = value
        for composite in ns_deletes:
            account, key = _split_composite(composite)
            deletes.add(f"patch:{self._slug}:{account}:{namespace}:{key}")

    def _apply_outcome(self, outcome: str) -> None:
        if outcome == "committed":
            self._mark_committed()
            return
        if outcome == "rolled_back":
            self._mark_open()
            raise StorageError("storage commit was rolled back")
        if outcome == "prewrite_failed":
            self._mark_open()
            raise StorageError("storage commit was rejected before any change")
        if outcome == "conflict":
            self._mark_open()
            raise StorageError("storage commit id conflicted with an existing receipt")
        self._mark_uncertain()
        raise CommitOutcomeUnknown("storage commit outcome is unknown")

    def _reconcile_after_failure(self, exc: BaseException) -> None:
        try:
            outcome = self._manager.read_commit_outcome(self._commit_id)
        except BaseException:
            self._mark_uncertain()
            raise CommitOutcomeUnknown(
                "storage commit outcome could not be reconciled"
            ) from exc
        if outcome == "committed":
            self._mark_committed()
            return
        if outcome == "rolled_back":
            self._mark_open()
            raise StorageError("storage commit was rolled back") from exc
        self._mark_uncertain()
        raise CommitOutcomeUnknown("storage commit outcome is unknown") from exc

    def _mark_open(self) -> None:
        with self._state_lock:
            if self._state == "committing":
                self._state = "open"

    def _mark_uncertain(self) -> None:
        with self._state_lock:
            self._state = "uncertain"

    def _mark_committed(self) -> None:
        with self._state_lock:
            self._state = "committed"
        self._data_proxy.rebind(self._manager.live_backend(self._slug, DATA_NAMESPACE))
        self._secret_proxy.rebind(
            self._manager.live_backend(self._slug, SECRET_NAMESPACE)
        )

    @staticmethod
    async def _settle(task: asyncio.Task[None]) -> None:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        with contextlib.suppress(BaseException):
            task.exception()

    def discard(self) -> None:
        if not self._state_lock.acquire(blocking=False):
            raise TransactionStateError("storage transaction commit is in progress")
        try:
            if self._state == "open":
                self._state = "discarded"
            elif self._state == "committing":
                raise TransactionStateError("storage transaction commit is in progress")
            elif self._state == "uncertain":
                raise CommitOutcomeUnknown("storage commit outcome is unknown")
        finally:
            self._state_lock.release()


class StorageManager:
    def __init__(self, state_sync: StateStore, state_async: AsyncStateStore) -> None:
        self._sync = state_sync
        self._async = state_async
        self._clock: Callable[[], float] = time.monotonic
        self._wall_clock: Callable[[], float] = time.time

    def scoped(
        self,
        slug: str,
        *,
        secret: bool = False,
        allow_reserved: bool = False,
        seal: Event | None = None,
        account_id: str | None = None,
    ) -> ScopedStorage:
        return ScopedStorage(
            self._sync,
            slug,
            namespace=SECRET_NAMESPACE if secret else DATA_NAMESPACE,
            allow_reserved=allow_reserved,
            seal=seal,
            account_id=account_id,
        )

    def context(
        self,
        slug: str,
        *,
        callback_url: str,
        log: Callable[[str, str], None],
        seal: Event | None = None,
    ) -> PluginContext:
        return PluginContext(
            slug=validate_slug(slug),
            storage=self.scoped(slug, seal=seal),
            secrets=self.scoped(slug, secret=True, seal=seal),
            log=log,
            callback_url=callback_url,
            account_resolver=current_account,
        )

    async def begin_transaction(
        self,
        slug: str,
        *,
        callback_url: str,
        log: Callable[[str, str], None],
    ) -> StorageTransaction:
        checked = validate_slug(slug)
        clock = self._clock
        wall_clock = self._wall_clock
        data_snapshot, secret_snapshot = await asyncio.to_thread(
            self._snapshot_for_transaction, checked, clock, wall_clock
        )
        return StorageTransaction(
            self,
            checked,
            callback_url=callback_url,
            log=log,
            data_snapshot=data_snapshot,
            secret_snapshot=secret_snapshot,
            clock=clock,
            wall_clock=wall_clock,
            initial_secret_strings=_snapshot_string_leaves(secret_snapshot),
        )

    def live_backend(self, slug: str, namespace: str) -> _StorageBackend:
        return _LiveBackend(self._sync, validate_slug(slug), namespace)

    def apply_delta(
        self,
        commit_id: str,
        sets: dict[str, tuple[str, int | None]],
        deletes: set[str],
    ) -> str:
        return self._sync.apply_commit_with_outcome(commit_id, sets, deletes)

    def read_commit_receipt(self, commit_id: str) -> str | None:
        return self._sync.get(self.receipt_key(commit_id))

    def read_commit_outcome(self, commit_id: str) -> str | None:
        raw = self.read_commit_receipt(commit_id)
        if raw is None:
            return None
        prefix = f"{commit_id}:"
        if raw.startswith(prefix):
            return raw[len(prefix) :]
        return None

    @staticmethod
    def receipt_key(commit_id: str) -> str:
        return f"{RECEIPT_PREFIX}{commit_id}"

    def _snapshot_for_transaction(
        self,
        slug: str,
        clock: Callable[[], float],
        wall_clock: Callable[[], float],
    ) -> tuple[_NamespaceSnapshot, _NamespaceSnapshot]:
        now_monotonic = clock()
        now_wall = wall_clock()
        now_wall_ms = int(now_wall * 1000)
        return (
            self._snapshot_namespace_sync(
                slug, DATA_NAMESPACE, now_monotonic, now_wall, now_wall_ms
            ),
            self._snapshot_namespace_sync(
                slug, SECRET_NAMESPACE, now_monotonic, now_wall, now_wall_ms
            ),
        )

    def _snapshot_namespace_sync(
        self,
        slug: str,
        namespace: str,
        now_monotonic: float,
        now_wall: float,
        now_wall_ms: int,
    ) -> _NamespaceSnapshot:
        values: dict[str, str] = {}
        monotonic: dict[str, float | None] = {}
        unix_ms: dict[str, int | None] = {}
        for account, key, payload, expires in self._sync.plugin_namespace_items(
            slug, namespace
        ):
            composite = _compose(account, key)
            values[composite] = payload
            if expires is None:
                monotonic[composite] = None
                unix_ms[composite] = None
            else:
                remaining_ms = int((expires - now_wall) * 1000)
                if remaining_ms <= 0:
                    values.pop(composite, None)
                    continue
                monotonic[composite] = now_monotonic + remaining_ms / 1000.0
                unix_ms[composite] = now_wall_ms + remaining_ms
        return _NamespaceSnapshot(values, monotonic, unix_ms)

    async def set_core_secret(
        self,
        slug: str,
        key: str,
        value: Any,
        *,
        ttl: int | None = None,
        account_id: str | None = None,
    ) -> None:
        checked = validate_key(key)
        if not checked.startswith(RESERVED_PREFIX):
            raise InvalidKeyError("core secrets must use the 'core.' prefix")
        checked_ttl = validate_ttl(ttl)
        if checked_ttl is not None:
            validate_representable_ttl(checked_ttl)
        payload = encode_value(value)
        account = account_id or current_account()
        await asyncio.to_thread(
            self._sync.plugin_set,
            slug,
            account,
            SECRET_NAMESPACE,
            checked,
            payload,
            checked_ttl,
        )

    async def get_core_secret(
        self,
        slug: str,
        key: str,
        default: Any = None,
        *,
        account_id: str | None = None,
    ) -> Any:
        account = account_id or current_account()
        raw = await asyncio.to_thread(
            self._sync.plugin_get,
            slug,
            account,
            SECRET_NAMESPACE,
            validate_key(key),
        )
        if raw is None:
            return default
        return decode_value(raw)

    async def delete_core_secret(
        self, slug: str, key: str, *, account_id: str | None = None
    ) -> bool:
        account = account_id or current_account()
        result = await asyncio.to_thread(
            self._sync.plugin_delete,
            slug,
            account,
            SECRET_NAMESPACE,
            validate_key(key),
        )
        return bool(result)

    async def secret_names(
        self, slug: str, *, account_id: str | None = None
    ) -> list[str]:
        account = account_id or current_account()
        return await self._names(slug, SECRET_NAMESPACE, account)

    async def data_names(
        self, slug: str, *, account_id: str | None = None
    ) -> list[str]:
        account = account_id or current_account()
        return await self._names(slug, DATA_NAMESPACE, account)

    async def snapshot(
        self, slug: str, *, account_id: str | None = None
    ) -> StorageSnapshot:
        account = account_id or current_account()
        return StorageSnapshot(
            data=await self._snapshot_namespace(slug, DATA_NAMESPACE, account),
            secrets=await self._snapshot_namespace(slug, SECRET_NAMESPACE, account),
        )

    async def all_accounts_snapshot(
        self, slug: str
    ) -> dict[str, StorageSnapshot]:
        accounts = await asyncio.to_thread(self._sync.list_accounts, slug)
        result: dict[str, StorageSnapshot] = {}
        for item in accounts:
            account = str(item["id"])
            result[account] = await self.snapshot(slug, account_id=account)
        return result

    async def _names(
        self, slug: str, namespace: str, account: str
    ) -> list[str]:
        return await asyncio.to_thread(
            self._sync.plugin_list, slug, account, namespace, ""
        )

    async def _snapshot_namespace(
        self, slug: str, namespace: str, account: str
    ) -> dict[str, Any]:
        items = await asyncio.to_thread(
            self._sync.plugin_namespace_items, slug, namespace, account_id=account
        )
        values: dict[str, Any] = {}
        for _acct, key, payload, expires in items:
            if expires is not None:
                continue
            values[key] = decode_value(payload)
        return values

    async def delete_secrets_except(
        self,
        slug: str,
        keep: frozenset[str],
        *,
        account_id: str | None = None,
    ) -> None:
        account = account_id or current_account()
        await asyncio.to_thread(
            self._sync.plugin_delete_keys_except,
            slug,
            account,
            SECRET_NAMESPACE,
            keep,
        )

    async def delete_account_data(
        self, slug: str, account_id: str
    ) -> None:
        await asyncio.to_thread(
            self._sync.plugin_delete_all, slug, account_id=account_id
        )

    async def delete_plugin_state(self, slug: str) -> None:
        await asyncio.to_thread(self._sync.plugin_delete_all, slug)


@contextmanager
def scoped_account(account_id: str | None) -> Iterator[None]:
    with account_context(account_id):
        yield


__all__ = [
    "DATA_NAMESPACE",
    "DEFAULT_ACCOUNT",
    "KEY_PATTERN",
    "MAX_REDIS_DEADLINE_MS",
    "MAX_VALUE_BYTES",
    "PREFIX_PATTERN",
    "RECEIPT_PREFIX",
    "RECEIPT_TTL_SECONDS",
    "RESERVED_PREFIX",
    "SECRET_NAMESPACE",
    "CommitOutcomeUnknown",
    "InvalidKeyError",
    "InvalidPrefixError",
    "InvalidSlugError",
    "InvalidTtlError",
    "ScopedStorage",
    "StorageDecodeError",
    "StorageError",
    "StorageManager",
    "StorageProxy",
    "StorageSnapshot",
    "StorageTransaction",
    "TransactionStateError",
    "account_context",
    "decode_value",
    "encode_value",
    "scoped_account",
    "validate_key",
    "validate_prefix",
    "validate_representable_ttl",
    "validate_slug",
    "validate_ttl",
]
