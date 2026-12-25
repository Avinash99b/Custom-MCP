"""SQLite-backed persistent state store replacing Redis.

One WAL-mode SQLite database lives at ``DATA_DIR/state.db`` with
``synchronous=FULL``. Every operation is serialized through one connection and
one re-entrant lock (one writer), and the async facade moves all calls off the
event loop with ``asyncio.to_thread``. Plugin secret values are encrypted with
AES-GCM in :class:`~custom_mcp.crypto.CredentialCipher` before they reach SQLite;
the logical key API is retained solely as a compatibility layer for the core's
existing namespaces.

Large blobs (plugin ZIPs, extracted code, scratch) stay as files under
``DATA_DIR``; this store only holds structured state.
"""

from __future__ import annotations

import asyncio
import base64
import builtins
import contextlib
import fcntl
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Iterator

from custom_mcp.crypto import CredentialCipher, CredentialDecryptionError

DATA_NAMESPACE = "data"
SECRET_NAMESPACE = "secret"
DEFAULT_ACCOUNT = "default"
ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

_PLUGIN_KEY_RE = re.compile(
    r"^plugin:([a-z0-9][a-z0-9-]{0,39}):(data|secret):(.+)$"
)
_PATCH_KEY_RE = re.compile(
    r"^patch:([a-z0-9][a-z0-9-]{0,39}):([a-z0-9][a-z0-9-]{0,39}):(data|secret):(.+)$"
)
_RESULT_PREFIX = "core:result:"
_RECEIPT_PREFIX = "core:storage_commit:"
_OAUTH_STATE_PREFIX = "core:oauth_state:"


def _now() -> float:
    return time.time()


def _redis_slice(items: list[str], start: int, end: int) -> list[str]:
    length = len(items)
    if start < 0:
        start = max(0, length + start)
    if end < 0:
        end = length + end
    if start >= length or end < start:
        return []
    return items[start : min(end, length - 1) + 1]


class StateStore:
    """Synchronous SQLite state engine with Redis-like logical operations."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        cipher: CredentialCipher,
        result_max_bytes: int = 500 * 1024 * 1024,
    ) -> None:
        from pathlib import Path

        self._path = Path(path)
        self._data_dir = self._path.parent
        self._cipher = cipher
        self._result_max_bytes = result_max_bytes
        self._lock = threading.RLock()
        self._lock_fd: int | None = None
        self._closed = False
        self._secret_cache: dict[tuple[str, str, str], tuple[bytes, bytes, float]] = {}
        self._ensure_writable_dir()
        try:
            self._conn = sqlite3.connect(
                str(self._path),
                check_same_thread=False,
                isolation_level=None,
            )
        except sqlite3.Error as exc:
            raise RuntimeError("state database could not be opened") from exc
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self._create_schema()

    # --- lifecycle ------------------------------------------------------

    def _ensure_writable_dir(self) -> None:
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=self._data_dir, prefix=".write-probe-", delete=True
            ) as probe:
                probe.write(b"ok")
                probe.flush()
        except OSError as exc:
            raise RuntimeError(
                f"DATA_DIR is not writable: {self._data_dir}"
            ) from exc

    def _configure(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")

    def _create_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'string',
                    expires_at REAL,
                    size INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS kv_expires ON kv(expires_at);
                CREATE TABLE IF NOT EXISTS plugin_data (
                    slug TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    expires_at REAL,
                    PRIMARY KEY (slug, account_id, key)
                );
                CREATE INDEX IF NOT EXISTS plugin_data_expires
                    ON plugin_data(expires_at);
                CREATE TABLE IF NOT EXISTS plugin_secrets (
                    slug TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    ciphertext BLOB NOT NULL,
                    expires_at REAL,
                    PRIMARY KEY (slug, account_id, key)
                );
                CREATE INDEX IF NOT EXISTS plugin_secrets_expires
                    ON plugin_secrets(expires_at);
                CREATE TABLE IF NOT EXISTS accounts (
                    slug TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    auth_mode TEXT,
                    status TEXT NOT NULL DEFAULT 'not_connected',
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    transient_error_count INTEGER NOT NULL DEFAULT 0,
                    last_ping_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (slug, account_id)
                );
                """
            )

    def acquire_instance_lock(self) -> None:
        """Take the exclusive per-data-directory instance lock (or fail)."""
        with self._lock:
            if self._lock_fd is not None:
                return
            lock_path = self._data_dir / "instance.lock"
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            except OSError as exc:
                raise RuntimeError("instance lock file could not be opened") from exc
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                raise RuntimeError(
                    "another Custom MCP process already holds the instance lock"
                ) from exc
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
            self._lock_fd = fd

    def release_instance_lock(self) -> None:
        with self._lock:
            fd = self._lock_fd
            self._lock_fd = None
            if fd is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(fd)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.release_instance_lock()
            with contextlib.suppress(sqlite3.Error):
                self._conn.close()

    def ping(self) -> bool:
        with self._lock:
            try:
                self._conn.execute("SELECT 1").fetchone()
                return True
            except sqlite3.Error:
                return False

    def is_empty(self) -> bool:
        with self._lock:
            for table in ("kv", "plugin_data", "plugin_secrets", "accounts"):
                row = self._conn.execute(
                    f"SELECT 1 FROM {table} LIMIT 1"
                ).fetchone()
                if row is not None:
                    return False
            return True

    def verify_credentials(self) -> None:
        """Decrypt every stored credential; fail startup on any wrong key."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT slug, account_id, key, ciphertext FROM plugin_secrets"
            ).fetchall()
            for row in rows:
                try:
                    self._cipher.decrypt(
                        bytes(row["ciphertext"]),
                        slug=str(row["slug"]),
                        account_id=str(row["account_id"]),
                        key=str(row["key"]),
                    )
                except CredentialDecryptionError as exc:
                    raise CredentialDecryptionError(
                        "existing credentials cannot be decrypted with "
                        "CREDENTIALS_MASTER_KEY"
                    ) from exc

    def cleanup_expired(self) -> int:
        """Delete expired rows across every table; return rows removed."""
        now = _now()
        with self._lock:
            removed = 0
            expired_result_rows = self._conn.execute(
                "SELECT key, value FROM kv WHERE expires_at IS NOT NULL "
                "AND expires_at <= ? AND substr(key, 1, ?) = ?",
                (now, len(_RESULT_PREFIX), _RESULT_PREFIX),
            ).fetchall()
            for row in expired_result_rows:
                self._remove_result_file_payload(str(row["value"]))
            for table in ("kv", "plugin_data", "plugin_secrets"):
                cur = self._conn.execute(
                    f"DELETE FROM {table} WHERE expires_at IS NOT NULL AND expires_at <= ?",
                    (now,),
                )
                removed += cur.rowcount or 0
            return removed

    # --- low-level kv helpers (already under lock / inside transaction) --

    @staticmethod
    def _expired(expires_at: object, now: float) -> bool:
        return isinstance(expires_at, (int, float)) and float(expires_at) <= now

    def _remove_result_file_payload(self, raw: str) -> None:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return
        if not isinstance(parsed, dict) or not isinstance(parsed.get("file"), str):
            return
        name = parsed["file"]
        if "/" in name or "\\" in name or name in (".", ".."):
            return
        with contextlib.suppress(OSError):
            (self._data_dir / "results" / name).unlink(missing_ok=True)

    def _kv_delete_locked(self, key: str) -> None:
        if key.startswith(_RESULT_PREFIX):
            row = self._conn.execute(
                "SELECT value FROM kv WHERE key = ?", (key,)
            ).fetchone()
            if row is not None:
                self._remove_result_file_payload(str(row["value"]))
        self._conn.execute("DELETE FROM kv WHERE key = ?", (key,))

    def _kv_get_locked(
        self, key: str, *, delete_expired: bool = True
    ) -> tuple[str, str] | None:
        row = self._conn.execute(
            "SELECT value, kind, expires_at FROM kv WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        if self._expired(row["expires_at"], _now()):
            if delete_expired:
                self._kv_delete_locked(key)
            return None
        return str(row["value"]), str(row["kind"])

    def _kv_put_locked(
        self,
        key: str,
        value: str,
        *,
        kind: str = "string",
        expires_at: float | None = None,
        size: int | None = None,
    ) -> None:
        now = _now()
        actual_size = size if size is not None else len(value.encode("utf-8"))
        existing = self._conn.execute(
            "SELECT created_at FROM kv WHERE key = ?", (key,)
        ).fetchone()
        created = float(existing["created_at"]) if existing is not None else now
        self._conn.execute(
            """
            INSERT INTO kv(key, value, kind, expires_at, size, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value=excluded.value,
                kind=excluded.kind,
                expires_at=excluded.expires_at,
                size=excluded.size,
                created_at=kv.created_at
            """,
            (key, value, kind, expires_at, actual_size, created),
        )
        if key.startswith(_RESULT_PREFIX):
            self._trim_results_locked()

    def _trim_results_locked(self) -> None:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(size), 0) AS total FROM kv WHERE substr(key, 1, ?) = ?",
            (len(_RESULT_PREFIX), _RESULT_PREFIX),
        ).fetchone()
        total = int(row["total"]) if row is not None else 0
        if total <= self._result_max_bytes:
            return
        rows = self._conn.execute(
            "SELECT key, size FROM kv WHERE substr(key, 1, ?) = ? "
            "ORDER BY created_at ASC, key ASC",
            (len(_RESULT_PREFIX), _RESULT_PREFIX),
        ).fetchall()
        for item in rows:
            if total <= self._result_max_bytes:
                break
            size = int(item["size"])
            self._kv_delete_locked(str(item["key"]))
            total -= size

    # --- logical helpers -------------------------------------------------

    @staticmethod
    def _parse_plugin_key(
        key: str,
    ) -> tuple[str, str, str, str] | None:
        match = _PLUGIN_KEY_RE.fullmatch(key)
        if match is None:
            return None
        return match.group(1), DEFAULT_ACCOUNT, match.group(2), match.group(3)

    # --- plugin structured value operations (account aware) -------------

    def _cache_get(
        self, slug: str, account_id: str, key: str, envelope: bytes
    ) -> str | None:
        entry = self._secret_cache.get((slug, account_id, key))
        if entry is None:
            return None
        cached_envelope, plaintext, deadline = entry
        if time.monotonic() >= deadline or cached_envelope != envelope:
            self._secret_cache.pop((slug, account_id, key), None)
            return None
        return plaintext.decode("utf-8")

    def _cache_put(
        self,
        slug: str,
        account_id: str,
        key: str,
        envelope: bytes,
        plaintext: bytes,
    ) -> None:
        if len(self._secret_cache) > 2048:
            self._secret_cache.clear()
        self._secret_cache[(slug, account_id, key)] = (
            envelope,
            plaintext,
            time.monotonic() + 30.0,
        )

    def _cache_drop(self, slug: str, account_id: str | None = None) -> None:
        if account_id is None:
            for item in [k for k in self._secret_cache if k[0] == slug]:
                self._secret_cache.pop(item, None)
        else:
            for item in [
                k
                for k in self._secret_cache
                if k[0] == slug and k[1] == account_id
            ]:
                self._secret_cache.pop(item, None)

    def _plugin_get_locked(
        self, slug: str, account_id: str, namespace: str, key: str
    ) -> str | None:
        now = _now()
        if namespace == SECRET_NAMESPACE:
            row = self._conn.execute(
                "SELECT ciphertext, expires_at FROM plugin_secrets "
                "WHERE slug=? AND account_id=? AND key=?",
                (slug, account_id, key),
            ).fetchone()
            if row is None:
                return None
            if self._expired(row["expires_at"], now):
                self._conn.execute(
                    "DELETE FROM plugin_secrets "
                    "WHERE slug=? AND account_id=? AND key=?",
                    (slug, account_id, key),
                )
                return None
            envelope = bytes(row["ciphertext"])
            cached = self._cache_get(slug, account_id, key, envelope)
            if cached is not None:
                return cached
            plaintext = self._cipher.decrypt(
                envelope,
                slug=slug,
                account_id=account_id,
                key=key,
            )
            self._cache_put(slug, account_id, key, envelope, plaintext)
            return plaintext.decode("utf-8")
        row = self._conn.execute(
            "SELECT value, expires_at FROM plugin_data "
            "WHERE slug=? AND account_id=? AND key=?",
            (slug, account_id, key),
        ).fetchone()
        if row is None:
            return None
        if self._expired(row["expires_at"], now):
            self._conn.execute(
                "DELETE FROM plugin_data WHERE slug=? AND account_id=? AND key=?",
                (slug, account_id, key),
            )
            return None
        return str(row["value"])

    def _plugin_set_locked(
        self,
        slug: str,
        account_id: str,
        namespace: str,
        key: str,
        payload: str,
        expires_at: float | None,
    ) -> None:
        if namespace == SECRET_NAMESPACE:
            self._cache_drop(slug, account_id)
            envelope = self._cipher.encrypt(
                payload.encode("utf-8"),
                slug=slug,
                account_id=account_id,
                key=key,
            )
            self._conn.execute(
                """
                INSERT INTO plugin_secrets(slug, account_id, key, ciphertext, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(slug, account_id, key) DO UPDATE SET
                    ciphertext=excluded.ciphertext,
                    expires_at=excluded.expires_at
                """,
                (slug, account_id, key, sqlite3.Binary(envelope), expires_at),
            )
        else:
            self._conn.execute(
                """
                INSERT INTO plugin_data(slug, account_id, key, value, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(slug, account_id, key) DO UPDATE SET
                    value=excluded.value,
                    expires_at=excluded.expires_at
                """,
                (slug, account_id, key, payload, expires_at),
            )

    def _plugin_delete_locked(
        self, slug: str, account_id: str, namespace: str, key: str
    ) -> bool:
        table = "plugin_secrets" if namespace == SECRET_NAMESPACE else "plugin_data"
        now = _now()
        row = self._conn.execute(
            f"SELECT expires_at FROM {table} "
            "WHERE slug=? AND account_id=? AND key=?",
            (slug, account_id, key),
        ).fetchone()
        if row is None:
            return False
        if namespace == SECRET_NAMESPACE:
            self._cache_drop(slug, account_id)
        self._conn.execute(
            f"DELETE FROM {table} WHERE slug=? AND account_id=? AND key=?",
            (slug, account_id, key),
        )
        return not self._expired(row["expires_at"], now)

    def plugin_get(
        self, slug: str, account_id: str, namespace: str, key: str
    ) -> str | None:
        with self._lock:
            return self._plugin_get_locked(slug, account_id, namespace, key)

    def plugin_set(
        self,
        slug: str,
        account_id: str,
        namespace: str,
        key: str,
        payload: str,
        ttl: int | None = None,
    ) -> None:
        expires_at = _now() + ttl if ttl is not None else None
        with self._lock:
            self._plugin_set_locked(
                slug, account_id, namespace, key, payload, expires_at
            )

    def plugin_delete(
        self, slug: str, account_id: str, namespace: str, key: str
    ) -> bool:
        with self._lock:
            return self._plugin_delete_locked(slug, account_id, namespace, key)

    def plugin_list(
        self,
        slug: str,
        account_id: str,
        namespace: str,
        prefix: str = "",
    ) -> list[str]:
        table = "plugin_secrets" if namespace == SECRET_NAMESPACE else "plugin_data"
        now = _now()
        with self._lock:
            rows = self._conn.execute(
                f"SELECT key FROM {table} "
                "WHERE slug=? AND account_id=? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (slug, account_id, now),
            ).fetchall()
            keys = [
                str(row["key"])
                for row in rows
                if str(row["key"]).startswith(prefix)
            ]
            return sorted(set(keys))

    def plugin_namespace_items(
        self, slug: str, namespace: str, *, account_id: str | None = None
    ) -> list[tuple[str, str, str, float | None]]:
        """Return ``(account_id, key, payload, expires_at)`` for backup snapshots."""
        table = "plugin_secrets" if namespace == SECRET_NAMESPACE else "plugin_data"
        column = "ciphertext" if namespace == SECRET_NAMESPACE else "value"
        now = _now()
        with self._lock:
            if account_id is None:
                rows = self._conn.execute(
                    f"SELECT account_id, key, {column} AS payload, expires_at "
                    f"FROM {table} WHERE slug=?",
                    (slug,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT account_id, key, {column} AS payload, expires_at "
                    f"FROM {table} WHERE slug=? AND account_id=?",
                    (slug, account_id),
                ).fetchall()
            result: list[tuple[str, str, str, float | None]] = []
            for row in rows:
                expires = row["expires_at"]
                if self._expired(expires, now):
                    continue
                acct = str(row["account_id"])
                key = str(row["key"])
                if namespace == SECRET_NAMESPACE:
                    payload = self._cipher.decrypt(
                        bytes(row["payload"]),
                        slug=slug,
                        account_id=acct,
                        key=key,
                    ).decode("utf-8")
                else:
                    payload = str(row["payload"])
                result.append(
                    (acct, key, payload, float(expires) if expires is not None else None)
                )
            return result

    def plugin_ttl(
        self,
        slug: str,
        account_id: str,
        namespace: str,
        key: str,
    ) -> int:
        table = "plugin_secrets" if namespace == SECRET_NAMESPACE else "plugin_data"
        now = _now()
        with self._lock:
            row = self._conn.execute(
                f"SELECT expires_at FROM {table} "
                "WHERE slug=? AND account_id=? AND key=?",
                (slug, account_id, key),
            ).fetchone()
            if row is None:
                return -2
            expires = row["expires_at"]
            if expires is None:
                return -1
            if float(expires) <= now:
                return -2
            return max(1, round(float(expires) - now))

    def plugin_delete_all(
        self,
        slug: str,
        *,
        account_id: str | None = None,
        namespace: str | None = None,
    ) -> None:
        tables = (
            ["plugin_data"]
            if namespace == DATA_NAMESPACE
            else ["plugin_secrets"]
            if namespace == SECRET_NAMESPACE
            else ["plugin_data", "plugin_secrets"]
        )
        clauses = ["slug = ?"]
        params: list[object] = [slug]
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        where = " AND ".join(clauses)
        with self._lock:
            for table in tables:
                self._conn.execute(f"DELETE FROM {table} WHERE {where}", params)
            self._cache_drop(slug, account_id)

    def plugin_delete_keys_except(
        self,
        slug: str,
        account_id: str,
        namespace: str,
        keep: frozenset[str],
    ) -> None:
        table = "plugin_secrets" if namespace == SECRET_NAMESPACE else "plugin_data"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT key FROM {table} WHERE slug=? AND account_id=?",
                (slug, account_id),
            ).fetchall()
            for row in rows:
                key = str(row["key"])
                if key not in keep:
                    self._conn.execute(
                        f"DELETE FROM {table} "
                        "WHERE slug=? AND account_id=? AND key=?",
                        (slug, account_id, key),
                    )

    def plugin_secret_string_values(self, slug: str) -> list[str]:
        """Return all decrypted stored secret payloads for redaction, all accounts."""
        with self._lock:
            items = self.plugin_namespace_items(slug, SECRET_NAMESPACE)
        return [payload for _account, _key, payload, _exp in items]

    # --- backup helpers -------------------------------------------------

    _BACKUP_CHECK_VALUE = b"custom-mcp-backup-check-v2"

    def create_backup_check(self) -> str:
        envelope = self._cipher.encrypt(
            self._BACKUP_CHECK_VALUE,
            slug="__backup__",
            account_id="__check__",
            key="v2",
        )
        return base64.b64encode(envelope).decode("ascii")

    def verify_backup_check(self, token: str) -> bool:
        try:
            envelope = base64.b64decode(token.encode("ascii"), validate=True)
            plaintext = self._cipher.decrypt(
                envelope,
                slug="__backup__",
                account_id="__check__",
                key="v2",
            )
            return plaintext == self._BACKUP_CHECK_VALUE
        except Exception:
            return False

    def export_encrypted_secrets(
        self, slug: str, account_id: str
    ) -> dict[str, str]:
        """Return non-expiring secret ciphertexts (base64) for one account."""
        now = _now()
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, ciphertext, expires_at FROM plugin_secrets "
                "WHERE slug=? AND account_id=?",
                (slug, account_id),
            ).fetchall()
            out: dict[str, str] = {}
            for row in rows:
                if row["expires_at"] is not None:
                    continue
                if self._expired(row["expires_at"], now):
                    continue
                out[str(row["key"])] = base64.b64encode(
                    bytes(row["ciphertext"])
                ).decode("ascii")
            return out

    def verify_encrypted_secret(
        self, slug: str, account_id: str, key: str, token: str
    ) -> bool:
        try:
            envelope = base64.b64decode(token.encode("ascii"), validate=True)
            self._cipher.decrypt(
                envelope, slug=slug, account_id=account_id, key=key
            )
            return True
        except Exception:
            return False

    def import_encrypted_secret(
        self, slug: str, account_id: str, key: str, token: str
    ) -> None:
        envelope = base64.b64decode(token.encode("ascii"), validate=True)
        # Validate decryptability and AAD binding before storing.
        self._cipher.decrypt(
            envelope, slug=slug, account_id=account_id, key=key
        )
        with self._lock:
            self._cache_drop(slug, account_id)
            self._conn.execute(
                """
                INSERT INTO plugin_secrets(slug, account_id, key, ciphertext, expires_at)
                VALUES (?, ?, ?, ?, NULL)
                ON CONFLICT(slug, account_id, key) DO UPDATE SET
                    ciphertext=excluded.ciphertext,
                    expires_at=NULL
                """,
                (slug, account_id, key, sqlite3.Binary(envelope)),
            )

    # --- account management ---------------------------------------------

    def ensure_default_account(self, slug: str, now: str | None = None) -> None:
        timestamp = now or time.strftime("%Y-%m-%dT%H:%M:%S%z", time.gmtime())
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO accounts(
                    slug, account_id, label, note, auth_mode, status,
                    fail_count, transient_error_count, last_ping_at, last_error,
                    created_at
                ) VALUES (?, ?, ?, '', NULL, 'not_connected', 0, 0, NULL, NULL, ?)
                """,
                (slug, DEFAULT_ACCOUNT, "Default", timestamp),
            )

    def list_accounts(self, slug: str) -> list[dict[str, object]]:
        self.ensure_default_account(slug)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM accounts WHERE slug=? "
                "ORDER BY CASE WHEN account_id='default' THEN 0 ELSE 1 END, "
                "created_at ASC, account_id ASC",
                (slug,),
            ).fetchall()
            return [self._account_dict(row) for row in rows]

    @staticmethod
    def _account_dict(row: sqlite3.Row) -> dict[str, object]:
        return {
            "id": str(row["account_id"]),
            "account_id": str(row["account_id"]),
            "label": str(row["label"]),
            "note": str(row["note"]),
            "auth_mode": row["auth_mode"],
            "status": str(row["status"]),
            "fail_count": int(row["fail_count"]),
            "transient_error_count": int(row["transient_error_count"]),
            "last_ping_at": row["last_ping_at"],
            "last_error": row["last_error"],
            "created_at": str(row["created_at"]),
        }

    def get_account(self, slug: str, account_id: str) -> dict[str, object] | None:
        self.ensure_default_account(slug)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE slug=? AND account_id=?",
                (slug, account_id),
            ).fetchone()
            return self._account_dict(row) if row is not None else None

    def create_account(
        self,
        slug: str,
        account_id: str,
        *,
        label: str,
        note: str = "",
        auth_mode: str | None = None,
    ) -> dict[str, object] | None:
        timestamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM accounts WHERE slug=? AND account_id=?",
                (slug, account_id),
            ).fetchone()
            if existing is not None:
                return None
            self._conn.execute(
                """
                INSERT INTO accounts(
                    slug, account_id, label, note, auth_mode, status,
                    fail_count, transient_error_count, last_ping_at, last_error,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, 'not_connected', 0, 0, NULL, NULL, ?)
                """,
                (slug, account_id, label, note, auth_mode, timestamp),
            )
        return self.get_account(slug, account_id)

    def update_account(
        self,
        slug: str,
        account_id: str,
        *,
        label: str | None = None,
        note: str | None = None,
    ) -> dict[str, object] | None:
        with self._lock:
            existing = self.get_account(slug, account_id)
            if existing is None:
                return None
            new_label = label if label is not None else str(existing["label"])
            new_note = note if note is not None else str(existing["note"])
            self._conn.execute(
                "UPDATE accounts SET label=?, note=? WHERE slug=? AND account_id=?",
                (new_label, new_note, slug, account_id),
            )
        return self.get_account(slug, account_id)

    def delete_account(self, slug: str, account_id: str) -> bool:
        if account_id == DEFAULT_ACCOUNT:
            with self._lock:
                return self.get_account(slug, account_id) is not None
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM accounts WHERE slug=? AND account_id=?",
                (slug, account_id),
            ).fetchone()
            if row is None:
                return False
            self._conn.execute(
                "DELETE FROM accounts WHERE slug=? AND account_id=?",
                (slug, account_id),
            )
            self._conn.execute(
                "DELETE FROM plugin_data WHERE slug=? AND account_id=?",
                (slug, account_id),
            )
            self._conn.execute(
                "DELETE FROM plugin_secrets WHERE slug=? AND account_id=?",
                (slug, account_id),
            )
            self._cache_drop(slug, account_id)
            self._delete_oauth_states_locked(slug, account_id)
            return True

    def update_account_state(
        self,
        slug: str,
        account_id: str,
        *,
        fields: dict[str, object],
    ) -> None:
        self.ensure_default_account(slug)
        allowed = {
            "auth_mode",
            "status",
            "fail_count",
            "transient_error_count",
            "last_ping_at",
            "last_error",
        }
        assignments: list[str] = []
        values: list[object] = []
        for name, value in fields.items():
            if name not in allowed:
                continue
            assignments.append(f"{name}=?")
            values.append(value)
        if not assignments:
            return
        values.extend([slug, account_id])
        with self._lock:
            self._conn.execute(
                f"UPDATE accounts SET {', '.join(assignments)} "
                "WHERE slug=? AND account_id=?",
                values,
            )

    def delete_oauth_states(
        self, slug: str, account_id: str | None = None
    ) -> None:
        with self._lock:
            self._delete_oauth_states_locked(slug, account_id)

    def delete_all_accounts(self, slug: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM accounts WHERE slug=?", (slug,))

    def _delete_oauth_states_locked(
        self, slug: str, account_id: str | None
    ) -> None:
        rows = self._conn.execute(
            "SELECT key, value, expires_at FROM kv WHERE key LIKE ?",
            (_OAUTH_STATE_PREFIX + "%",),
        ).fetchall()
        now = _now()
        for row in rows:
            if self._expired(row["expires_at"], now):
                self._conn.execute("DELETE FROM kv WHERE key=?", (row["key"],))
                continue
            try:
                parsed = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            if not isinstance(parsed, dict) or parsed.get("slug") != slug:
                continue
            if account_id is not None and parsed.get("account_id", DEFAULT_ACCOUNT) != account_id:
                continue
            self._conn.execute("DELETE FROM kv WHERE key=?", (row["key"],))

    # --- legacy logical key API -----------------------------------------

    def get(self, key: str) -> str | None:
        parsed = self._parse_plugin_key(key)
        with self._lock:
            if parsed is not None:
                slug, account, namespace, inner = parsed
                return self._plugin_get_locked(slug, account, namespace, inner)
            row = self._kv_get_locked(key)
            return None if row is None or row[1] != "string" else row[0]

    def getdel(self, key: str) -> str | None:
        parsed = self._parse_plugin_key(key)
        with self._lock:
            if parsed is not None:
                slug, account, namespace, inner = parsed
                value = self._plugin_get_locked(slug, account, namespace, inner)
                self._plugin_delete_locked(slug, account, namespace, inner)
                return value
            value_row = self._kv_get_locked(key)
            if value_row is None:
                return None
            self._conn.execute("DELETE FROM kv WHERE key=?", (key,))
            return value_row[0] if value_row[1] == "string" else None

    def set(self, key: str, value: str, *, ex: int | None = None) -> object:
        parsed = self._parse_plugin_key(key)
        if parsed is not None:
            slug, account, namespace, inner = parsed
            self.plugin_set(slug, account, namespace, inner, value, ex)
            return True
        expires_at = _now() + ex if ex is not None else None
        with self._lock:
            self._kv_put_locked(key, value, kind="string", expires_at=expires_at)
        return True

    def delete(self, *names: str) -> int:
        removed = 0
        with self._lock:
            for key in names:
                parsed = self._parse_plugin_key(key)
                if parsed is not None:
                    slug, account, namespace, inner = parsed
                    if self._plugin_delete_locked(slug, account, namespace, inner):
                        removed += 1
                    continue
                row = self._kv_get_locked(key)
                exists = self._conn.execute(
                    "SELECT 1 FROM kv WHERE key=?", (key,)
                ).fetchone() is not None
                if row is not None or exists:
                    self._kv_delete_locked(key)
                    if row is not None:
                        removed += 1
        return removed

    def _row_ttl(self, expires: float | int | None) -> int:
        if expires is None:
            return -1
        remaining = float(expires) - _now()
        if remaining <= 0:
            return -2
        return max(1, round(remaining))

    def ttl(self, key: str) -> int:
        parsed = self._parse_plugin_key(key)
        if parsed is not None:
            slug, account, namespace, inner = parsed
            return self.plugin_ttl(slug, account, namespace, inner)
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at FROM kv WHERE key=?", (key,)
            ).fetchone()
            if row is None:
                return -2
            return self._row_ttl(row["expires_at"])

    def pttl(self, key: str) -> int:
        ttl = self.ttl(key)
        if ttl == -1:
            return -1
        if ttl == -2:
            return -2
        parsed = self._parse_plugin_key(key)
        if parsed is not None:
            slug, account, namespace, inner = parsed
            table = (
                "plugin_secrets" if namespace == SECRET_NAMESPACE else "plugin_data"
            )
            with self._lock:
                row = self._conn.execute(
                    f"SELECT expires_at FROM {table} "
                    "WHERE slug=? AND account_id=? AND key=?",
                    (slug, account, inner),
                ).fetchone()
                if row is None:
                    return -2
                if row["expires_at"] is None:
                    return -1
                remaining = (float(row["expires_at"]) - _now()) * 1000.0
                if remaining <= 0:
                    return -2
                return max(1, round(remaining))
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at FROM kv WHERE key=?", (key,)
            ).fetchone()
            if row is None:
                return -2
            if row["expires_at"] is None:
                return -1
            remaining_ms = (float(row["expires_at"]) - _now()) * 1000.0
            if remaining_ms <= 0:
                return -2
            return max(1, round(remaining_ms))

    def scan_keys(self, match: str | None = None) -> list[str]:
        prefix = ""
        if match is not None:
            if match.endswith("*") and "*" not in match[:-1]:
                prefix = match[:-1]
            elif "*" in match:
                raise ValueError("unsupported scan pattern")
            else:
                return [match] if self.get(match) is not None else []
        now = _now()
        found: builtins.set[str] = set()
        with self._lock:
            if prefix.startswith("plugin:") or prefix == "plugin:":
                # Structured legacy keys are default-account only.
                parts = prefix.split(":")
                slug: str | None = None
                ns: str | None = None
                inner_prefix = ""
                if len(parts) >= 2 and parts[1]:
                    slug = parts[1]
                if len(parts) >= 3 and parts[2] in ("data", "secret"):
                    ns = parts[2]
                if len(parts) >= 4:
                    inner_prefix = ":".join(parts[3:])
                if slug is not None:
                    tables = (
                        [(ns, "plugin_data")]
                        if ns == DATA_NAMESPACE
                        else [(ns, "plugin_secrets")]
                        if ns == SECRET_NAMESPACE
                        else [
                            (DATA_NAMESPACE, "plugin_data"),
                            (SECRET_NAMESPACE, "plugin_secrets"),
                        ]
                    )
                    for namespace, table in tables:
                        assert namespace is not None
                        rows = self._conn.execute(
                            f"SELECT key FROM {table} WHERE slug=? AND account_id=? "
                            "AND (expires_at IS NULL OR expires_at > ?)",
                            (slug, DEFAULT_ACCOUNT, now),
                        ).fetchall()
                        for row in rows:
                            key = str(row["key"])
                            if not key.startswith(inner_prefix):
                                continue
                            logical = f"plugin:{slug}:{namespace}:{key}"
                            if logical.startswith(prefix):
                                found.add(logical)
            rows = self._conn.execute(
                "SELECT key FROM kv WHERE expires_at IS NULL OR expires_at > ?",
                (now,),
            ).fetchall()
            for row in rows:
                key = str(row["key"])
                if key.startswith(prefix):
                    found.add(key)
            if prefix == "":
                rows = self._conn.execute(
                    "SELECT slug, account_id, key FROM plugin_data "
                    "WHERE account_id=? AND (expires_at IS NULL OR expires_at > ?)",
                    (DEFAULT_ACCOUNT, now),
                ).fetchall()
                for row in rows:
                    found.add(f"plugin:{row['slug']}:data:{row['key']}")
                rows = self._conn.execute(
                    "SELECT slug, account_id, key FROM plugin_secrets "
                    "WHERE account_id=? AND (expires_at IS NULL OR expires_at > ?)",
                    (DEFAULT_ACCOUNT, now),
                ).fetchall()
                for row in rows:
                    found.add(f"plugin:{row['slug']}:secret:{row['key']}")
        return sorted(found)

    def scan_iter(self, match: str | None = None) -> Iterator[str]:
        yield from self.scan_keys(match)

    def _collection(self, key: str, kind: str) -> list[str]:
        row = self._kv_get_locked(key)
        if row is None:
            return []
        if row[1] != kind:
            return []
        try:
            parsed = json.loads(row[0])
        except ValueError:
            return []
        if not isinstance(parsed, list):
            return []
        return [str(item) for item in parsed]

    def smembers(self, key: str) -> builtins.set[str]:
        with self._lock:
            return set(self._collection(key, "set"))

    def sadd(self, key: str, *values: str) -> int:
        with self._lock:
            existing = self._collection(key, "set")
            current = set(existing)
            added = [value for value in values if value not in current]
            if not added and self._kv_get_locked(key) is not None:
                return 0
            current.update(values)
            expiry = self._kv_expiry(key)
            self._kv_put_locked(
                key,
                json.dumps(sorted(current), separators=(",", ":")),
                kind="set",
                expires_at=expiry,
            )
            return len(set(added))

    def srem(self, key: str, *values: str) -> int:
        with self._lock:
            existing = self._collection(key, "set")
            current = set(existing)
            before = len(current)
            current.difference_update(values)
            removed = before - len(current)
            if self._kv_get_locked(key) is not None:
                expiry = self._kv_expiry(key)
                self._kv_put_locked(
                    key,
                    json.dumps(sorted(current), separators=(",", ":")),
                    kind="set",
                    expires_at=expiry,
                )
            return removed

    def _kv_expiry(self, key: str) -> float | None:
        row = self._conn.execute(
            "SELECT expires_at FROM kv WHERE key=?", (key,)
        ).fetchone()
        if row is None or row["expires_at"] is None:
            return None
        return float(row["expires_at"])

    def lpush(self, key: str, *values: str) -> int:
        with self._lock:
            current = self._collection(key, "list")
            for value in values:
                current.insert(0, value)
            expiry = self._kv_expiry(key)
            self._kv_put_locked(
                key,
                json.dumps(current, ensure_ascii=False),
                kind="list",
                expires_at=expiry,
            )
            return len(current)

    def ltrim(self, key: str, start: int, end: int) -> object:
        with self._lock:
            current = self._collection(key, "list")
            trimmed = _redis_slice(current, start, end)
            expiry = self._kv_expiry(key)
            self._kv_put_locked(
                key,
                json.dumps(trimmed, ensure_ascii=False),
                kind="list",
                expires_at=expiry,
            )
            return True

    def lrange(self, key: str, start: int, end: int) -> list[str]:
        with self._lock:
            return _redis_slice(self._collection(key, "list"), start, end)

    def set_result(self, key: str, payload: str, *, ex: int) -> None:
        expires_at = _now() + ex
        with self._lock:
            self._kv_put_locked(
                key,
                payload,
                kind="string",
                expires_at=expires_at,
                size=len(payload.encode("utf-8")),
            )

    def set_result_file(
        self, key: str, metadata: str, *, size: int, ex: int
    ) -> None:
        expires_at = _now() + ex
        with self._lock:
            self._kv_put_locked(
                key,
                metadata,
                kind="string",
                expires_at=expires_at,
                size=max(1, size),
            )

    # --- atomic candidate transaction commit ----------------------------

    @staticmethod
    def _parse_patch_key(key: str) -> tuple[str, str, str, str] | None:
        match = _PATCH_KEY_RE.fullmatch(key)
        if match is None:
            return None
        return match.group(1), match.group(2), match.group(3), match.group(4)

    def _delete_logical_locked(self, key: str) -> None:
        parsed = self._parse_patch_key(key) or self._parse_plugin_key(key)
        if parsed is not None:
            slug, account, namespace, inner = parsed
            self._plugin_delete_locked(slug, account, namespace, inner)
        else:
            self._conn.execute("DELETE FROM kv WHERE key=?", (key,))

    def _set_logical_locked(
        self,
        key: str,
        payload: str,
        deadline_seconds: float | None,
        *,
        now: float,
    ) -> None:
        parsed = self._parse_patch_key(key) or self._parse_plugin_key(key)
        if parsed is not None:
            slug, account, namespace, inner = parsed
            if deadline_seconds is not None and deadline_seconds <= now:
                self._plugin_delete_locked(slug, account, namespace, inner)
            else:
                self._plugin_set_locked(
                    slug, account, namespace, inner, payload, deadline_seconds
                )
        elif deadline_seconds is not None and deadline_seconds <= now:
            self._conn.execute("DELETE FROM kv WHERE key=?", (key,))
        else:
            row = self._conn.execute(
                "SELECT created_at FROM kv WHERE key=?", (key,)
            ).fetchone()
            created = float(row["created_at"]) if row is not None else now
            self._conn.execute(
                """
                INSERT INTO kv(key, value, kind, expires_at, size, created_at)
                VALUES (?, ?, 'string', ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    kind='string',
                    expires_at=excluded.expires_at,
                    size=excluded.size,
                    created_at=kv.created_at
                """,
                (
                    key,
                    payload,
                    deadline_seconds,
                    len(payload.encode("utf-8")),
                    created,
                ),
            )

    def apply_commit(
        self,
        commit_id: str,
        sets: dict[str, tuple[str, int | None]],
        deletes: builtins.set[str],
    ) -> str:
        """Apply a candidate delta in one SQLite transaction (all-or-nothing)."""
        receipt_key = f"{_RECEIPT_PREFIX}{commit_id}"
        prefix = f"{commit_id}:"
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT value, expires_at FROM kv WHERE key=?",
                    (receipt_key,),
                ).fetchone()
                if row is not None and not self._expired(row["expires_at"], _now()):
                    receipt = str(row["value"])
                    if receipt.startswith(prefix):
                        status = receipt[len(prefix) :]
                        self._conn.execute("ROLLBACK")
                        return status
                    self._conn.execute("ROLLBACK")
                    return "conflict"
                for _key, (_payload, deadline) in sets.items():
                    if deadline is not None and deadline != -1 and deadline <= 0:
                        self._conn.execute("ROLLBACK")
                        return "prewrite_failed"
                self._kv_put_locked(
                    receipt_key, prefix + "pending", expires_at=_now() + 600
                )
                now = _now()
                for key, (payload, deadline) in sets.items():
                    deadline_seconds = (
                        None
                        if deadline is None or deadline == -1
                        else (deadline / 1000.0 if deadline > 0 else 0.0)
                    )
                    self._set_logical_locked(
                        key, payload, deadline_seconds, now=now
                    )
                for key in deletes:
                    self._delete_logical_locked(key)
                self._kv_put_locked(
                    receipt_key, prefix + "committed", expires_at=_now() + 600
                )
                self._conn.execute("COMMIT")
                return "committed"
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("ROLLBACK")
                with contextlib.suppress(Exception), self._lock:
                    self._conn.execute("BEGIN IMMEDIATE")
                    self._kv_put_locked(
                        receipt_key,
                        prefix + "rolled_back",
                        expires_at=_now() + 600,
                    )
                    self._conn.execute("COMMIT")
                raise

    def apply_commit_with_outcome(
        self,
        commit_id: str,
        sets: dict[str, tuple[str, int | None]],
        deletes: builtins.set[str],
    ) -> str:
        try:
            return self.apply_commit(commit_id, sets, deletes)
        except sqlite3.Error:
            receipt = self.get(f"{_RECEIPT_PREFIX}{commit_id}")
            if receipt is not None and receipt.startswith(f"{commit_id}:"):
                return receipt.split(":", 1)[1]
            raise

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class AsyncStateStore:
    """Async facade moving every SQLite call to a worker thread."""

    def __init__(self, sync: StateStore) -> None:
        self.sync = sync

    async def ping(self) -> bool:
        return await asyncio.to_thread(self.sync.ping)

    async def get(self, name: str) -> str | None:
        return await asyncio.to_thread(self.sync.get, name)

    async def getdel(self, name: str) -> str | None:
        return await asyncio.to_thread(self.sync.getdel, name)

    async def set(self, name: str, value: str, *, ex: int | None = None) -> object:
        return await asyncio.to_thread(self.sync.set, name, value, ex=ex)

    async def delete(self, *names: str) -> int:
        return await asyncio.to_thread(self.sync.delete, *names)

    async def ttl(self, name: str) -> int:
        return await asyncio.to_thread(self.sync.ttl, name)

    async def pttl(self, name: str) -> int:
        return await asyncio.to_thread(self.sync.pttl, name)

    async def scan_iter(self, match: str | None = None) -> AsyncIterator[str]:
        keys = await asyncio.to_thread(self.sync.scan_keys, match)
        for key in keys:
            yield key

    async def smembers(self, name: str) -> builtins.set[str]:
        return await asyncio.to_thread(self.sync.smembers, name)

    async def sadd(self, name: str, *values: str) -> int:
        return await asyncio.to_thread(self.sync.sadd, name, *values)

    async def srem(self, name: str, *values: str) -> int:
        return await asyncio.to_thread(self.sync.srem, name, *values)

    async def lpush(self, name: str, *values: str) -> int:
        return await asyncio.to_thread(self.sync.lpush, name, *values)

    async def ltrim(self, name: str, start: int, end: int) -> object:
        return await asyncio.to_thread(self.sync.ltrim, name, start, end)

    async def lrange(self, name: str, start: int, end: int) -> list[str]:
        return await asyncio.to_thread(self.sync.lrange, name, start, end)

    async def set_result_file(
        self, key: str, metadata: str, *, size: int, ex: int
    ) -> None:
        await asyncio.to_thread(
            self.sync.set_result_file, key, metadata, size=size, ex=ex
        )

    async def cleanup_expired(self) -> int:
        return await asyncio.to_thread(self.sync.cleanup_expired)

    async def is_empty(self) -> bool:
        return await asyncio.to_thread(self.sync.is_empty)

    async def ensure_default_account(self, slug: str) -> None:
        await asyncio.to_thread(self.sync.ensure_default_account, slug)

    async def list_accounts(self, slug: str) -> list[dict[str, object]]:
        return await asyncio.to_thread(self.sync.list_accounts, slug)

    async def get_account(
        self, slug: str, account_id: str
    ) -> dict[str, object] | None:
        return await asyncio.to_thread(self.sync.get_account, slug, account_id)

    async def create_account(
        self,
        slug: str,
        account_id: str,
        *,
        label: str,
        note: str = "",
        auth_mode: str | None = None,
    ) -> dict[str, object] | None:
        return await asyncio.to_thread(
            self.sync.create_account,
            slug,
            account_id,
            label=label,
            note=note,
            auth_mode=auth_mode,
        )

    async def update_account(
        self,
        slug: str,
        account_id: str,
        *,
        label: str | None = None,
        note: str | None = None,
    ) -> dict[str, object] | None:
        return await asyncio.to_thread(
            self.sync.update_account,
            slug,
            account_id,
            label=label,
            note=note,
        )

    async def delete_account(self, slug: str, account_id: str) -> bool:
        return await asyncio.to_thread(self.sync.delete_account, slug, account_id)

    async def update_account_state(
        self, slug: str, account_id: str, **fields: object
    ) -> None:
        await asyncio.to_thread(
            self.sync.update_account_state, slug, account_id, fields=fields
        )

    async def delete_oauth_states(
        self, slug: str, account_id: str | None = None
    ) -> None:
        await asyncio.to_thread(self.sync.delete_oauth_states, slug, account_id)

    async def delete_all_accounts(self, slug: str) -> None:
        await asyncio.to_thread(self.sync.delete_all_accounts, slug)

    async def plugin_get(
        self, slug: str, account_id: str, namespace: str, key: str
    ) -> str | None:
        return await asyncio.to_thread(
            self.sync.plugin_get, slug, account_id, namespace, key
        )

    async def plugin_set(
        self,
        slug: str,
        account_id: str,
        namespace: str,
        key: str,
        payload: str,
        ttl: int | None = None,
    ) -> None:
        await asyncio.to_thread(
            self.sync.plugin_set, slug, account_id, namespace, key, payload, ttl
        )

    async def plugin_delete(
        self, slug: str, account_id: str, namespace: str, key: str
    ) -> bool:
        return await asyncio.to_thread(
            self.sync.plugin_delete, slug, account_id, namespace, key
        )

    async def plugin_delete_all(
        self,
        slug: str,
        *,
        account_id: str | None = None,
        namespace: str | None = None,
    ) -> None:
        await asyncio.to_thread(
            self.sync.plugin_delete_all,
            slug,
            account_id=account_id,
            namespace=namespace,
        )

    async def plugin_delete_keys_except(
        self,
        slug: str,
        account_id: str,
        namespace: str,
        keep: frozenset[str],
    ) -> None:
        await asyncio.to_thread(
            self.sync.plugin_delete_keys_except,
            slug,
            account_id,
            namespace,
            keep,
        )

    async def aclose(self) -> None:
        return None


def create_state_store(
    data_dir: str | os.PathLike[str],
    *,
    master_key: str,
    result_max_bytes: int = 500 * 1024 * 1024,
) -> StateStore:
    from pathlib import Path

    cipher = CredentialCipher.from_secret(master_key)
    return StateStore(
        Path(data_dir) / "state.db",
        cipher=cipher,
        result_max_bytes=result_max_bytes,
    )


__all__ = [
    "ACCOUNT_ID_RE",
    "DATA_NAMESPACE",
    "DEFAULT_ACCOUNT",
    "SECRET_NAMESPACE",
    "AsyncStateStore",
    "StateStore",
    "create_state_store",
]
