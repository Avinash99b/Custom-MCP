"""SQLite state, AES-GCM credential storage and atomic transaction tests."""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from custom_mcp.crypto import CredentialDecryptionError, parse_master_key
from custom_mcp.storage.manager import StorageManager
from custom_mcp.storage.state import AsyncStateStore, StateStore, create_state_store
from tests.helpers import TEST_MASTER_KEY


def _store(tmp_path: Path, *, key: str = TEST_MASTER_KEY, **kwargs: Any) -> StateStore:
    return create_state_store(tmp_path / "data", master_key=key, **kwargs)


def test_encrypts_secret_at_rest_with_fresh_nonce_and_aad(tmp_path: Path) -> None:
    store = _store(tmp_path)
    salt = "plaintext-secret-value-123"
    try:
        store.plugin_set("demo", "default", "secret", "token", json.dumps(salt))
        db = sqlite3.connect(tmp_path / "data" / "state.db")
        query = (
            "SELECT ciphertext FROM plugin_secrets "
            "WHERE slug='demo' AND account_id='default' AND key='token'"
        )
        first = db.execute(query).fetchone()[0]
        assert salt.encode() not in first
        store.plugin_set("demo", "default", "secret", "token", json.dumps(salt))
        second = db.execute(query).fetchone()[0]
        assert first != second
        # Moving the ciphertext to another key/account fails authentication.
        db.execute(
            "UPDATE plugin_secrets SET key='moved' WHERE slug='demo' AND key='token'"
        )
        db.commit()
        db.close()
        with pytest.raises(CredentialDecryptionError):
            store.plugin_get("demo", "default", "secret", "moved")
    finally:
        store.close()


def test_legacy_key_api_round_trip_and_encrypted_on_disk(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        store.set("plugin:demo:secret:api", json.dumps("top-secret-xyz"))
        assert store.get("plugin:demo:secret:api") == json.dumps("top-secret-xyz")
        raw = (tmp_path / "data" / "state.db").read_bytes()
        assert b"top-secret-xyz" not in raw
        store.plugin_set("demo", "default", "data", "counter", "1")
        assert store.get("plugin:demo:data:counter") == "1"
    finally:
        store.close()


def test_wrong_key_fails_verification_and_data_survives_restart(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        store.plugin_set("demo", "default", "secret", "token", json.dumps("val"))
        store.plugin_set("demo", "default", "data", "k", '"v"')
        store.set("core:session:s1", json.dumps({"created_at": 1.0}), ex=3600)
        store.set("core:result:r1", json.dumps({"x": 1}), ex=3600)
        store.lpush("core:logs:demo", json.dumps({"message": "hi"}))
        store.ensure_default_account("demo")
        store.create_account("demo", "work", label="Work", note="n")
    finally:
        store.close()

    other_key = base64.urlsafe_b64encode(b"x" * 32).decode()
    wrong = _store(tmp_path, key=other_key)
    try:
        with pytest.raises(CredentialDecryptionError):
            wrong.verify_credentials()
    finally:
        wrong.close()

    reopened = _store(tmp_path)
    try:
        reopened.verify_credentials()
        assert reopened.plugin_get("demo", "default", "secret", "token") == json.dumps("val")
        assert reopened.plugin_get("demo", "default", "data", "k") == '"v"'
        assert reopened.get("core:session:s1") is not None
        assert reopened.get("core:result:r1") is not None
        assert reopened.lrange("core:logs:demo", 0, -1)
        assert [a["id"] for a in reopened.list_accounts("demo")] == ["default", "work"]
    finally:
        reopened.close()


def test_ttl_expires_on_read_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr("custom_mcp.storage.state._now", lambda: now[0])
    store = _store(tmp_path)
    try:
        store.plugin_set("demo", "default", "data", "temp", "1", ttl=10)
        store.set("core:session:x", "{}", ex=10)
        store.plugin_set("demo", "default", "secret", "tok", '"a"', ttl=10)
        now[0] = 1005.0
        assert store.plugin_get("demo", "default", "data", "temp") == "1"
        now[0] = 1011.0
        assert store.plugin_get("demo", "default", "data", "temp") is None
        assert store.get("core:session:x") is None
        assert store.plugin_get("demo", "default", "secret", "tok") is None
        # Expired rows are physically purged by the cleanup job too.
        store.plugin_set("demo", "default", "data", "old", "1", ttl=1)
        now[0] = 1020.0
        assert store.cleanup_expired() >= 1
    finally:
        store.close()


def test_atomic_commit_rolls_back_on_mid_transaction_failure(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        store.plugin_set("demo", "default", "data", "a", "old")
        db = sqlite3.connect(tmp_path / "data" / "state.db")
        db.execute(
            """
            CREATE TRIGGER fail_b BEFORE INSERT ON plugin_data
            WHEN NEW.key = 'b'
            BEGIN SELECT RAISE(ABORT, 'injected'); END;
            """
        )
        db.commit()
        db.close()
        sets: dict[str, tuple[str, int | None]] = {
            "patch:demo:default:data:a": ('"new"', None),
            "patch:demo:default:data:b": ('"boom"', None),
        }
        receipt = "abc123"
        with pytest.raises(sqlite3.Error):
            store.apply_commit(receipt, sets, set())
        assert store.plugin_get("demo", "default", "data", "a") == "old"
        assert store.plugin_get("demo", "default", "data", "b") is None
        # The failed transaction rolled back and recorded rolled_back.
        assert store.get(f"core:storage_commit:{receipt}") == f"{receipt}:rolled_back"
    finally:
        store.close()


def test_results_total_size_cap_evicts_oldest(tmp_path: Path) -> None:
    store = _store(tmp_path, result_max_bytes=100)
    try:
        store.set("core:result:res_a", "x" * 60, ex=3600)
        store.set("core:result:res_b", "y" * 60, ex=3600)
        assert store.get("core:result:res_a") is None
        assert store.get("core:result:res_b") is not None
    finally:
        store.close()


def test_instance_lock_is_exclusive_and_writable_dir_required(tmp_path: Path) -> None:
    first = _store(tmp_path)
    second = _store(tmp_path)
    try:
        first.acquire_instance_lock()
        with pytest.raises(RuntimeError, match="instance lock"):
            second.acquire_instance_lock()
    finally:
        first.release_instance_lock()
        second.close()
        first.close()
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    with pytest.raises(RuntimeError, match="not writable"):
        create_state_store(blocker, master_key=TEST_MASTER_KEY)


def test_backup_check_rejects_wrong_key(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        check = store.create_backup_check()
        assert store.verify_backup_check(check) is True
        assert store.verify_backup_check(check + "x") is False
    finally:
        store.close()
    other = _store(tmp_path, key=base64.urlsafe_b64encode(b"y" * 32).decode())
    try:
        assert other.verify_backup_check(check) is False
    finally:
        other.close()


def test_master_key_parser_accepts_base64_and_hex() -> None:
    raw = b"k" * 32
    assert parse_master_key(base64.urlsafe_b64encode(raw).decode()) == raw
    assert parse_master_key(raw.hex()) == raw
    with pytest.raises(ValueError):
        parse_master_key("short")


async def test_transaction_snapshot_includes_all_accounts(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        store.plugin_set("demo", "default", "data", "k", "1")
        store.plugin_set("demo", "work", "data", "k", "2")
        manager = StorageManager(store, AsyncStateStore(store))
        txn = await manager.begin_transaction(
            "demo", callback_url="x", log=lambda _l, _m: None
        )
        assert txn.context.storage.get("k") == 1
        txn.discard()
        assert store.plugin_get("demo", "work", "data", "k") == "2"
    finally:
        store.close()
