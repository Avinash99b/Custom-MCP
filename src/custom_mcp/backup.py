"""Validated backup export and restore for installed plugins.

A backup is a deflated ZIP built into a :class:`tempfile.SpooledTemporaryFile`
and streamed to the client. It contains ``backup.json`` plus, for every plugin,
``plugins/{slug}/plugin.zip`` (byte-identical to the stored package),
``plugins/{slug}/data.json`` and ``plugins/{slug}/secrets.json`` (flat
``{key: value}`` objects of decoded JSON values) and ``plugins/{slug}/meta.json``
(``{"auth_mode": <str|null>, "version": <str>}``).

**The archive is plaintext.** ``backup.json`` records ``"encrypted": false`` and
every credential is written as readable JSON, so the dashboard warns the owner
to treat a backup exactly like a password. Encrypted archives are never produced
and an archive declaring ``encrypted: true`` is rejected on restore.

Restore is two phase. Phase A (:func:`validate_archive`) validates the complete
outer archive -- ``backup.json``, every listed package (through
:func:`~custom_mcp.plugins.packaging.validate_package`) and every JSON key/value
schema -- without touching live disk or state storage. Phase B
(:meth:`RestoreService.restore`) then applies each plugin independently using the
manager's install/remove/connect operations (each serialized on the plugin's
lifecycle lock): ``skip`` an existing plugin or wipe and reinstall it
(``replace``), restore data and secrets with **no** TTL, call the optional
``on_restore`` hook (non-fatal on failure), then reconnect with the stored auth
mode and persist the resulting status.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from custom_mcp.logging import get_logger
from custom_mcp.plugins.host import PluginCallError, PluginHost
from custom_mcp.plugins.manager import (
    LOAD_FAILED,
    PluginConnectError,
    PluginManager,
    is_valid_slug,
)
from custom_mcp.plugins.manifest import ManifestError
from custom_mcp.plugins.packaging import (
    InvalidPluginError,
    PackageTooLargeError,
    validate_package,
)
from custom_mcp.storage.manager import (
    DATA_NAMESPACE,
    KEY_PATTERN,
    InvalidValueError,
    StorageDecodeError,
    StorageManager,
    decode_value,
    encode_value,
)
from custom_mcp.storage.state import DEFAULT_ACCOUNT, StateStore

logger = get_logger("backup")

#: The current backup format version (v1 plaintext archives are still accepted).
FORMAT_VERSION = 2
LEGACY_FORMAT_VERSION = 1
#: Name of the archive's top-level descriptor.
BACKUP_FILENAME = "backup.json"
#: Streaming chunk size for the response body.
STREAM_CHUNK_BYTES = 64 * 1024
#: Spool threshold before the archive spills to a temporary file on disk.
_SPOOL_MAX_BYTES = 8 * 1024 * 1024
_RESTORE_MODES = frozenset({"skip", "replace"})
_RECONNECT_FAILED = "The stored connection could not be re-established."
_LOAD_FAILED_DETAIL = "The plugin failed to load."


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat()


class BackupError(Exception):
    """Base class for backup/restore domain failures."""


class InvalidBackupError(BackupError):
    """A backup archive failed validation; ``message`` is client-safe."""


class UnknownPluginError(BackupError):
    """A requested slug is not present where it was looked up."""

    def __init__(self, slug: str) -> None:
        self.slug = slug
        super().__init__(f"unknown plugin slug: {slug!r}")


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """One plugin captured for export."""

    slug: str
    version: str
    auth_mode: str | None
    package_bytes: bytes
    accounts: tuple[ArchiveAccount, ...]


@dataclass(frozen=True, slots=True)
class ArchiveAccount:
    """One account captured in a backup archive."""

    id: str
    label: str
    note: str
    auth_mode: str | None
    status: str
    data: dict[str, Any]
    secrets: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ArchivePlugin:
    """One fully validated plugin parsed from a backup archive."""

    slug: str
    version: str
    auth_mode: str | None
    package_bytes: bytes
    data: dict[str, Any]
    secrets: dict[str, Any]
    accounts: tuple[ArchiveAccount, ...] = ()
    encrypted: bool = False


@dataclass(frozen=True, slots=True)
class RestoreResult:
    """The outcome of applying one plugin during restore."""

    slug: str
    outcome: str
    status: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "outcome": self.outcome,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class RestoreReport:
    """The per-plugin outcome of a restore."""

    format_version: int
    results: tuple[RestoreResult, ...]

    @property
    def restored(self) -> list[str]:
        return [r.slug for r in self.results if r.outcome == "restored"]

    @property
    def skipped(self) -> list[str]:
        return [r.slug for r in self.results if r.outcome == "skipped"]

    @property
    def failed(self) -> list[str]:
        return [r.slug for r in self.results if r.outcome == "failed"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "results": [r.to_dict() for r in self.results],
            "restored": self.restored,
            "skipped": self.skipped,
            "failed": self.failed,
        }


# ---------------------------------------------------------------------------
# Parsing helpers (Phase A)
# ---------------------------------------------------------------------------


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"invalid JSON constant {name}")


def _load_json_object(raw: bytes, name: str) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidBackupError(f"{name} is not valid UTF-8.") from exc
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise InvalidBackupError(f"{name} is not valid JSON.") from exc
    if not isinstance(parsed, dict):
        raise InvalidBackupError(f"{name} must be a JSON object.")
    return parsed


def _load_flat_object(raw: bytes, name: str) -> dict[str, Any]:
    """Decode a flat storage object, validating every key and value."""
    obj = _load_json_object(raw, name)
    result: dict[str, Any] = {}
    for key, value in obj.items():
        if not isinstance(key, str) or KEY_PATTERN.fullmatch(key) is None:
            raise InvalidBackupError(f"{name} contains an invalid storage key.")
        try:
            encode_value(value)
        except InvalidValueError as exc:
            raise InvalidBackupError(f"{name} contains an invalid storage value.") from exc
        result[key] = value
    return result


def _parse_backup_descriptor(raw: bytes) -> dict[str, Any]:
    descriptor = _load_json_object(raw, BACKUP_FILENAME)
    version = descriptor.get("format_version")
    if version not in (LEGACY_FORMAT_VERSION, FORMAT_VERSION):
        raise InvalidBackupError("The backup format version is not supported.")
    encrypted = descriptor.get("encrypted")
    if version == LEGACY_FORMAT_VERSION:
        if encrypted is True:
            raise InvalidBackupError("Encrypted backups are not supported.")
        if encrypted is not False:
            raise InvalidBackupError(
                f"{BACKUP_FILENAME} is missing the encryption marker."
            )
    else:
        if encrypted is not True:
            raise InvalidBackupError(
                f"{BACKUP_FILENAME} is missing the encryption marker."
            )
        check = descriptor.get("check_value")
        if not isinstance(check, str) or not check:
            raise InvalidBackupError("The backup is missing its key check value.")
    plugins = descriptor.get("plugins")
    if not isinstance(plugins, list):
        raise InvalidBackupError(f"{BACKUP_FILENAME} has an invalid plugin list.")
    seen: set[str] = set()
    for entry in plugins:
        if not isinstance(entry, dict):
            raise InvalidBackupError(f"{BACKUP_FILENAME} has an invalid plugin entry.")
        slug = entry.get("slug")
        version_value = entry.get("version")
        has_secrets = entry.get("has_secrets")
        if not is_valid_slug(slug):
            raise InvalidBackupError(f"{BACKUP_FILENAME} has an invalid plugin slug.")
        assert isinstance(slug, str)
        if not isinstance(version_value, str) or not version_value:
            raise InvalidBackupError(f"{BACKUP_FILENAME} has an invalid plugin version.")
        if not isinstance(has_secrets, bool):
            raise InvalidBackupError(f"{BACKUP_FILENAME} has an invalid plugin entry.")
        if slug in seen:
            raise InvalidBackupError(f"{BACKUP_FILENAME} contains a duplicate plugin.")
        seen.add(slug)
        if version == FORMAT_VERSION:
            accounts = entry.get("accounts")
            if not isinstance(accounts, list) or not accounts:
                raise InvalidBackupError(
                    f"{BACKUP_FILENAME} has invalid account metadata."
                )
            seen_accounts: set[str] = set()
            for account in accounts:
                if not isinstance(account, dict):
                    raise InvalidBackupError(
                        f"{BACKUP_FILENAME} has invalid account metadata."
                    )
                aid = account.get("id")
                if not isinstance(aid, str) or not aid or aid in seen_accounts:
                    raise InvalidBackupError(
                        f"{BACKUP_FILENAME} has invalid account metadata."
                    )
                seen_accounts.add(aid)
    return descriptor


def _read_entry(archive: zipfile.ZipFile, name: str, slug: str) -> bytes:
    try:
        return archive.read(name)
    except KeyError as exc:
        raise InvalidBackupError(
            f"The backup is missing a required file for {slug!r}."
        ) from exc
    except _CORRUPT_ENTRY_ERRORS as exc:
        raise InvalidBackupError("The backup contains a corrupt entry.") from exc


#: Errors a corrupt or unreadable ZIP member can raise while being decompressed.
_CORRUPT_ENTRY_ERRORS = (
    zipfile.BadZipFile,
    RuntimeError,
    NotImplementedError,
    zlib.error,
    EOFError,
    OSError,
    ValueError,
)


def _validate_members(
    archive: zipfile.ZipFile,
    descriptor: list[dict[str, Any]],
    *,
    format_version: int | None = None,
) -> None:
    """Verify every outer member before any parsing: no duplicates, no unexpected
    entries, and a clean CRC/decompress for each (so a corrupt trailing entry can
    never be silently ignored)."""
    names = [info.filename for info in archive.infolist()]
    if len(names) != len(set(names)):
        raise InvalidBackupError("The backup contains duplicate entries.")
    allowed = {BACKUP_FILENAME}
    for entry in descriptor:
        slug = entry["slug"]
        for leaf in ("plugin.zip", "data.json", "secrets.json", "meta.json"):
            allowed.add(f"plugins/{slug}/{leaf}")
        if format_version == FORMAT_VERSION:
            for account in entry.get("accounts", []):
                aid = account["id"]
                for leaf in ("data.json", "secrets.json"):
                    allowed.add(f"plugins/{slug}/accounts/{aid}/{leaf}")
    for name in names:
        if name not in allowed:
            raise InvalidBackupError("The backup contains an unexpected entry.")
        try:
            archive.read(name)
        except _CORRUPT_ENTRY_ERRORS as exc:
            raise InvalidBackupError("The backup contains a corrupt entry.") from exc


def _read_plugin(
    archive: zipfile.ZipFile,
    entry: dict[str, Any],
    *,
    format_version: int,
    max_plugin_zip_bytes: int,
    core_version: str,
    verify_check: Callable[[str], bool] | None,
    verify_secret: Callable[[str, str, str, str], bool] | None,
) -> ArchivePlugin:
    slug = entry["slug"]
    assert isinstance(slug, str)
    base = f"plugins/{slug}"
    package_bytes = _read_entry(archive, f"{base}/plugin.zip", slug)
    try:
        validated = validate_package(
            package_bytes,
            max_size_bytes=max_plugin_zip_bytes,
            core_version=core_version,
        )
    except (InvalidPluginError, PackageTooLargeError, ManifestError) as exc:
        raise InvalidBackupError(
            f"The backup package for {slug!r} is invalid."
        ) from exc
    if validated.manifest.name != slug:
        raise InvalidBackupError(
            f"The backup package for {slug!r} does not match its slug."
        )

    meta = _load_json_object(
        _read_entry(archive, f"{base}/meta.json", slug), f"{base}/meta.json"
    )
    auth_mode = meta.get("auth_mode")
    if auth_mode is not None and not isinstance(auth_mode, str):
        raise InvalidBackupError(f"The backup metadata for {slug!r} is invalid.")
    version = meta.get("version")
    if not isinstance(version, str) or not version:
        raise InvalidBackupError(f"The backup metadata for {slug!r} is invalid.")
    if version != entry.get("version") or version != validated.manifest.version:
        raise InvalidBackupError(f"The backup version for {slug!r} is inconsistent.")
    if format_version == LEGACY_FORMAT_VERSION:
        data = _load_flat_object(
            _read_entry(archive, f"{base}/data.json", slug), f"{base}/data.json"
        )
        secrets = _load_flat_object(
            _read_entry(archive, f"{base}/secrets.json", slug), f"{base}/secrets.json"
        )
        default_account = ArchiveAccount(
            id=DEFAULT_ACCOUNT,
            label="Default",
            note="",
            auth_mode=auth_mode,
            status="not_connected",
            data=data,
            secrets=secrets,
        )
        return ArchivePlugin(
            slug=slug,
            version=version,
            auth_mode=auth_mode,
            package_bytes=package_bytes,
            data=data,
            secrets=secrets,
            accounts=(default_account,),
            encrypted=False,
        )
    accounts: list[ArchiveAccount] = []
    for item in entry.get("accounts", []):
        aid = item.get("id")
        if not isinstance(aid, str) or not aid:
            raise InvalidBackupError(f"The backup account metadata for {slug!r} is invalid.")
        label = item.get("label")
        note = item.get("note", "")
        acct_mode = item.get("auth_mode")
        acct_status = item.get("status", "not_connected")
        if not isinstance(label, str) or not isinstance(note, str):
            raise InvalidBackupError(f"The backup account metadata for {slug!r} is invalid.")
        if acct_mode is not None and not isinstance(acct_mode, str):
            raise InvalidBackupError(f"The backup account metadata for {slug!r} is invalid.")
        if not isinstance(acct_status, str):
            raise InvalidBackupError(f"The backup account metadata for {slug!r} is invalid.")
        acct_data = _load_flat_object(
            _read_entry(archive, f"{base}/accounts/{aid}/data.json", slug),
            f"{base}/accounts/{aid}/data.json",
        )
        raw_secrets = _load_flat_object(
            _read_entry(archive, f"{base}/accounts/{aid}/secrets.json", slug),
            f"{base}/accounts/{aid}/secrets.json",
        )
        encrypted_secrets: dict[str, str] = {}
        for key, token in raw_secrets.items():
            if not isinstance(token, str):
                raise InvalidBackupError(
                    f"The backup secrets for {slug!r} are invalid."
                )
            if verify_secret is not None and not verify_secret(slug, aid, key, token):
                raise InvalidBackupError(
                    "The backup secrets cannot be decrypted with this master key."
                )
            encrypted_secrets[key] = token
        accounts.append(
            ArchiveAccount(
                id=aid,
                label=label,
                note=note,
                auth_mode=acct_mode,
                status=acct_status,
                data=acct_data,
                secrets=encrypted_secrets,
            )
        )
    default_account = next(
        (a for a in accounts if a.id == DEFAULT_ACCOUNT), accounts[0]
    )
    return ArchivePlugin(
        slug=slug,
        version=version,
        auth_mode=auth_mode,
        package_bytes=package_bytes,
        data=default_account.data,
        secrets=default_account.secrets,
        accounts=tuple(accounts),
        encrypted=True,
    )


def validate_archive(
    data: bytes,
    *,
    max_plugin_zip_bytes: int,
    core_version: str,
    verify_check: Callable[[str], bool] | None = None,
    verify_secret: Callable[[str, str, str, str], bool] | None = None,
) -> tuple[ArchivePlugin, ...]:
    """Validate a complete backup archive without modifying any live state."""
    if not data:
        raise InvalidBackupError("The backup file is empty.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (
        zipfile.BadZipFile,
        UnicodeDecodeError,
        ValueError,
        EOFError,
        OSError,
    ) as exc:
        raise InvalidBackupError("The backup is not a valid ZIP archive.") from exc
    with archive:
        descriptor = _load_json_object(
            _read_entry(archive, BACKUP_FILENAME, BACKUP_FILENAME),
            BACKUP_FILENAME,
        )
        _parse_backup_descriptor(_read_entry(archive, BACKUP_FILENAME, BACKUP_FILENAME))
        format_version = descriptor.get("format_version")
        if format_version == FORMAT_VERSION:
            check = descriptor.get("check_value")
            if not isinstance(check, str) or verify_check is None or not verify_check(check):
                raise InvalidBackupError(
                    "The backup was created with a different master key."
                )
        plugin_descriptors = descriptor["plugins"]
        if not isinstance(format_version, int):
            raise InvalidBackupError("The backup format version is not supported.")
        _validate_members(archive, plugin_descriptors, format_version=format_version)
        plugins = tuple(
            _read_plugin(
                archive,
                entry,
                format_version=format_version,
                max_plugin_zip_bytes=max_plugin_zip_bytes,
                core_version=core_version,
                verify_check=verify_check,
                verify_secret=verify_secret,
            )
            for entry in plugin_descriptors
        )
    return plugins


# ---------------------------------------------------------------------------
# Export (Phase A snapshot + streaming build)
# ---------------------------------------------------------------------------


def _dump_object(values: dict[str, Any]) -> str:
    return json.dumps(values, allow_nan=False, ensure_ascii=False, separators=(",", ":"))


class BackupService:
    """Build a streamed backup archive from the live plugin registry."""

    def __init__(self, manager: PluginManager, state_sync: StateStore) -> None:
        self._manager = manager
        self._state = state_sync

    async def build(
        self, slugs: Iterable[str] | None = None
    ) -> tempfile.SpooledTemporaryFile[bytes]:
        selected = self._select(slugs)
        snapshots = [await self._snapshot(slug) for slug in selected]
        check_value = await asyncio.to_thread(self._state.create_backup_check)
        spool = tempfile.SpooledTemporaryFile(  # noqa: SIM115
            max_size=_SPOOL_MAX_BYTES, mode="w+b"
        )
        try:
            with zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(
                    BACKUP_FILENAME,
                    json.dumps(
                        {
                            "format_version": FORMAT_VERSION,
                            "created_at": _utc_now(),
                            "core_version": self._manager.core_version,
                            "encrypted": True,
                            "check_value": check_value,
                            "plugins": [
                                {
                                    "slug": snapshot.slug,
                                    "version": snapshot.version,
                                    "has_secrets": any(
                                        account.secrets for account in snapshot.accounts
                                    ),
                                    "accounts": [
                                        {
                                            "id": account.id,
                                            "label": account.label,
                                            "note": account.note,
                                            "auth_mode": account.auth_mode,
                                            "status": account.status,
                                        }
                                        for account in snapshot.accounts
                                    ],
                                }
                                for snapshot in snapshots
                            ],
                        },
                        separators=(",", ":"),
                    ),
                )
                for snapshot in snapshots:
                    base = f"plugins/{snapshot.slug}"
                    archive.writestr(f"{base}/plugin.zip", snapshot.package_bytes)
                    archive.writestr(
                        f"{base}/meta.json",
                        json.dumps(
                            {
                                "auth_mode": snapshot.auth_mode,
                                "version": snapshot.version,
                            },
                            separators=(",", ":"),
                        ),
                    )
                    for account in snapshot.accounts:
                        account_base = f"{base}/accounts/{account.id}"
                        archive.writestr(
                            f"{account_base}/data.json", _dump_object(account.data)
                        )
                        archive.writestr(
                            f"{account_base}/secrets.json",
                            _dump_object(account.secrets),
                        )
        except BaseException:
            spool.close()
            raise
        spool.seek(0)
        return spool

    def _select(self, slugs: Iterable[str] | None) -> list[str]:
        installed = set(self._manager.installed_slugs())
        if slugs is None:
            return sorted(installed)
        chosen: list[str] = []
        for raw in slugs:
            if not is_valid_slug(raw) or raw not in installed:
                raise UnknownPluginError(str(raw))
            if raw not in chosen:
                chosen.append(raw)
        return chosen

    async def _snapshot(self, slug: str) -> _Snapshot:
        lock = await self._manager.lifecycle_lock(slug)
        async with lock:
            package_bytes = await asyncio.to_thread(
                self._manager.package_path(slug).read_bytes
            )
            detail = await self._manager.detail(slug)
            version: Any = None
            auth_mode: Any = None
            if detail is not None:
                manifest = detail.get("manifest")
                if isinstance(manifest, dict):
                    version = manifest.get("version")
                auth_mode = detail.get("auth_mode")
            accounts = await asyncio.to_thread(self._snapshot_accounts, slug, auth_mode)
        if not isinstance(version, str) or not version:
            raise BackupError(f"plugin {slug!r} has no installed version to back up")
        return _Snapshot(
            slug=slug,
            version=version,
            auth_mode=auth_mode if isinstance(auth_mode, str) else None,
            package_bytes=package_bytes,
            accounts=accounts,
        )

    def _snapshot_accounts(
        self, slug: str, default_auth_mode: Any
    ) -> tuple[ArchiveAccount, ...]:
        rows = self._state.list_accounts(slug)
        accounts: list[ArchiveAccount] = []
        for row in rows:
            aid = str(row.get("id") or DEFAULT_ACCOUNT)
            data_items = self._state.plugin_namespace_items(
                slug, DATA_NAMESPACE, account_id=aid
            )
            data: dict[str, Any] = {}
            for _acct, key, payload, expires in data_items:
                if expires is not None:
                    continue
                try:
                    data[key] = decode_value(payload)
                except StorageDecodeError as exc:
                    raise BackupError(
                        "plugin data could not be serialized for backup"
                    ) from exc
            secrets = self._state.export_encrypted_secrets(slug, aid)
            mode = row.get("auth_mode")
            if aid == DEFAULT_ACCOUNT and not isinstance(mode, str):
                mode = default_auth_mode if isinstance(default_auth_mode, str) else None
            accounts.append(
                ArchiveAccount(
                    id=aid,
                    label=str(row.get("label") or aid),
                    note=str(row.get("note") or ""),
                    auth_mode=mode if isinstance(mode, str) else None,
                    status=str(row.get("status") or "not_connected"),
                    data=data,
                    secrets=secrets,
                )
            )
        if not accounts:
            accounts.append(
                ArchiveAccount(
                    id=DEFAULT_ACCOUNT,
                    label="Default",
                    note="",
                    auth_mode=default_auth_mode if isinstance(default_auth_mode, str) else None,
                    status="not_connected",
                    data={},
                    secrets={},
                )
            )
        return tuple(accounts)


# ---------------------------------------------------------------------------
# Restore (Phase B apply)
# ---------------------------------------------------------------------------


def _credentials_for(mode: str, secrets: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct the connect credentials the stored auth mode needs."""
    if mode == "api_key":
        api_key = secrets.get("core.api_key")
        if isinstance(api_key, str) and api_key:
            return {"api_key": api_key}
        return {}
    if mode == "oauth":
        credentials: dict[str, Any] = {}
        client_id = secrets.get("core.oauth_client_id")
        if isinstance(client_id, str) and client_id:
            credentials["client_id"] = client_id
        client_secret = secrets.get("core.oauth_client_secret")
        if isinstance(client_secret, str) and client_secret:
            credentials["client_secret"] = client_secret
        return credentials
    return {}


class RestoreService:
    """Validate a backup then apply each plugin independently."""

    def __init__(
        self,
        manager: PluginManager,
        storage: StorageManager,
        host: PluginHost,
        state_sync: StateStore | None = None,
    ) -> None:
        self._manager = manager
        self._storage = storage
        self._host = host
        self._state = state_sync if state_sync is not None else manager._state.sync

    async def restore(
        self,
        data: bytes,
        *,
        mode: str = "skip",
        slugs: Iterable[str] | None = None,
    ) -> RestoreReport:
        if mode not in _RESTORE_MODES:
            raise ValueError(f"unsupported restore mode: {mode!r}")
        plugins = await asyncio.to_thread(
            validate_archive,
            data,
            max_plugin_zip_bytes=self._manager.max_plugin_zip_bytes,
            core_version=self._manager.core_version,
            verify_check=self._state.verify_backup_check,
            verify_secret=self._state.verify_encrypted_secret,
        )
        selected = self._select(plugins, slugs)
        results: list[RestoreResult] = []
        for plugin in selected:
            lock = await self._manager.lifecycle_lock(plugin.slug)
            async with lock:
                results.append(await self._apply(plugin, mode))
        return RestoreReport(format_version=FORMAT_VERSION, results=tuple(results))

    def _select(
        self, plugins: Sequence[ArchivePlugin], slugs: Iterable[str] | None
    ) -> list[ArchivePlugin]:
        if slugs is None:
            return list(plugins)
        by_slug = {plugin.slug: plugin for plugin in plugins}
        chosen: list[ArchivePlugin] = []
        seen: set[str] = set()
        for raw in slugs:
            if not is_valid_slug(raw) or raw not in by_slug:
                raise UnknownPluginError(str(raw))
            if raw not in seen:
                seen.add(raw)
                chosen.append(by_slug[raw])
        return chosen

    async def _apply(self, plugin: ArchivePlugin, mode: str) -> RestoreResult:
        slug = plugin.slug
        exists = await self._exists(slug)
        if mode == "skip" and exists:
            return RestoreResult(slug, "skipped", await self._status(slug))
        pre_secrets = await self._manager.current_secret_strings(slug)
        try:
            record = await self._manager.install(
                plugin.package_bytes,
                mode="replace" if exists else "reject",
                auto_connect=False,
            )
        except asyncio.CancelledError:
            self._manager.retain_secrets(slug, pre_secrets)
            raise
        except (InvalidPluginError, PackageTooLargeError, ManifestError) as exc:
            return RestoreResult(slug, "failed", await self._status(slug), _safe_message(exc))
        except Exception:
            logger.warning(
                "restore_install_failed", extra={"extra_fields": {"slug": slug}}
            )
            return RestoreResult(
                slug, "failed", await self._status(slug), "The plugin could not be restored."
            )
        if record.load_state == LOAD_FAILED:
            return RestoreResult(slug, "failed", await self._status(slug), _LOAD_FAILED_DETAIL)

        self._manager.retain_secrets(slug, pre_secrets)
        await self._manager.retain_current_secrets(slug)
        await self._manager.set_auth_mode(slug, plugin.auth_mode)

        worker = asyncio.ensure_future(
            asyncio.to_thread(self._write_state, plugin)
        )
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            await _settle_worker(worker)
            raise
        except Exception:
            logger.warning(
                "restore_state_failed", extra={"extra_fields": {"slug": slug}}
            )
            return RestoreResult(
                slug, "failed", await self._status(slug), "The plugin state could not be restored."
            )
        await self._manager._refresh_accounts_view(slug, remount=False)
        await self._call_on_restore(slug)
        status, detail = await self._reconnect(slug, plugin)
        return RestoreResult(slug, "restored", status, detail)

    async def _exists(self, slug: str) -> bool:
        if slug in self._manager.installed_slugs():
            return True
        return await asyncio.to_thread(
            os.path.lexists, self._manager.package_path(slug)
        )

    async def _status(self, slug: str) -> str | None:
        detail = await self._manager.detail(slug)
        if detail is None:
            return None
        status = detail.get("status")
        return status if isinstance(status, str) else None

    def _write_state(self, plugin: ArchivePlugin) -> None:
        """Replace live state with the archive's accounts, data and secrets."""
        slug = plugin.slug
        self._state.plugin_delete_all(slug)
        self._state.delete_oauth_states(slug)
        self._state.delete_all_accounts(slug)
        accounts = plugin.accounts or (
            ArchiveAccount(
                id=DEFAULT_ACCOUNT,
                label="Default",
                note="",
                auth_mode=plugin.auth_mode,
                status="not_connected",
                data=plugin.data,
                secrets=plugin.secrets,
            ),
        )
        for account in accounts:
            self._state.ensure_default_account(slug)
            if account.id == DEFAULT_ACCOUNT:
                self._state.update_account(
                    slug,
                    DEFAULT_ACCOUNT,
                    label=account.label or "Default",
                    note=account.note or "",
                )
            else:
                self._state.create_account(
                    slug,
                    account.id,
                    label=account.label or account.id,
                    note=account.note or "",
                    auth_mode=account.auth_mode,
                )
            storage = self._storage.scoped(
                slug, account_id=account.id, allow_reserved=True
            )
            for key, value in account.data.items():
                storage.set(key, value)
            secrets_storage = self._storage.scoped(
                slug,
                secret=True,
                account_id=account.id,
                allow_reserved=True,
            )
            if plugin.encrypted:
                for key, token in account.secrets.items():
                    self._state.import_encrypted_secret(slug, account.id, key, token)
            else:
                for key, value in account.secrets.items():
                    secrets_storage.set(key, value)
            self._state.update_account_state(
                slug,
                account.id,
                fields={
                    "auth_mode": account.auth_mode,
                    "status": account.status or "not_connected",
                    "fail_count": 0,
                    "transient_error_count": 0,
                    "last_ping_at": None,
                    "last_error": None,
                },
            )

    async def _call_on_restore(self, slug: str) -> None:
        runtime = self._manager.runtime_for(slug)
        if runtime is None or runtime.instance is None:
            return
        try:
            await self._host.call(runtime, "on_restore")
        except asyncio.CancelledError:
            raise
        except PluginCallError as exc:
            logger.warning(
                "plugin_on_restore_failed",
                extra={"extra_fields": {"slug": slug, "message": exc.safe_message}},
            )
        except Exception:
            logger.warning(
                "plugin_on_restore_failed", extra={"extra_fields": {"slug": slug}}
            )

    async def _reconnect(
        self, slug: str, plugin: ArchivePlugin
    ) -> tuple[str | None, str | None]:
        """Reconnect each restored account with its stored auth mode."""
        detail = await self._manager.detail(slug)
        methods = detail.get("auth_methods") if isinstance(detail, dict) else None
        supported = methods if isinstance(methods, list) else []
        accounts = plugin.accounts or (
            ArchiveAccount(
                id=DEFAULT_ACCOUNT,
                label="Default",
                note="",
                auth_mode=plugin.auth_mode,
                status="not_connected",
                data=plugin.data,
                secrets=plugin.secrets,
            ),
        )
        failure: str | None = None
        default_status: str | None = None
        for account in accounts:
            mode = account.auth_mode
            credentials: dict[str, Any]
            if mode is None:
                if account.id == DEFAULT_ACCOUNT and "none" in supported:
                    mode = "none"
                    credentials = {}
                else:
                    continue
            else:
                snapshot = await self._storage.snapshot(slug, account_id=account.id)
                credentials = _credentials_for(mode, snapshot.secrets)
            try:
                result = await self._manager.connect(
                    slug,
                    mode=mode,
                    credentials=credentials,
                    account_id=account.id,
                )
            except PluginConnectError as exc:
                logger.warning(
                    "restore_reconnect_failed",
                    extra={
                        "extra_fields": {
                            "slug": slug,
                            "account": account.id,
                            "message": exc.message,
                        }
                    },
                )
                failure = _RECONNECT_FAILED
                continue
            except Exception:
                logger.warning(
                    "restore_reconnect_failed",
                    extra={"extra_fields": {"slug": slug, "account": account.id}},
                )
                failure = _RECONNECT_FAILED
                continue
            status_value = result.get("status")
            if account.id == DEFAULT_ACCOUNT and isinstance(status_value, str):
                default_status = status_value
        if default_status is None:
            default_status = await self._status(slug)
        return default_status, failure


def _safe_message(exc: BaseException) -> str:
    text = str(exc).strip()
    return text[:300] if text else "The plugin could not be restored."


async def _settle_worker(worker: asyncio.Task[Any]) -> None:
    """Wait for a started worker to finish, ignoring further cancellation."""
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            continue
        except BaseException:
            break
    with contextlib.suppress(BaseException):
        worker.exception()


__all__ = [
    "BACKUP_FILENAME",
    "FORMAT_VERSION",
    "STREAM_CHUNK_BYTES",
    "ArchivePlugin",
    "BackupError",
    "BackupService",
    "InvalidBackupError",
    "RestoreReport",
    "RestoreResult",
    "RestoreService",
    "UnknownPluginError",
    "validate_archive",
]
