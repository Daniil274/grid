"""Durable SQLite keyring: wrap/unwrap, reopen, rotate, destroy, fail-closed."""

import os
import stat
import sqlite3

import pytest

from core.crypto import (
    EnvKeyProvider,
    KeyDestroyed,
    KeyMissing,
    Keyring,
    KeyringDecryptError,
    KeyringError,
    RootKeyUnavailable,
    StaticKeyProvider,
    derive_key_id,
    wrap_aad,
)


@pytest.fixture
def provider():
    return StaticKeyProvider.generate()


@pytest.fixture
def keyring(tmp_path, provider):
    ring = Keyring(tmp_path / "keys.sqlite", provider)
    yield ring
    ring.close()


def _db_bytes(path):
    parts = []
    for candidate in (
        path,
        path.with_name(path.name + "-wal"),
        path.with_name(path.name + "-shm"),
    ):
        if candidate.exists():
            parts.append(candidate.read_bytes())
    return b"".join(parts)


def test_create_active_key_and_no_plaintext_dek_on_disk(keyring, tmp_path):
    record = keyring.ensure_active("alice", "chat", "chat-1")
    assert record.epoch == 1
    assert record.state == "active"
    assert record.key_id == derive_key_id(keyring.unwrap(record))
    dek = keyring.unwrap(record)
    assert len(dek) == 32
    assert keyring.active("alice", "chat", "chat-1").key_id == record.key_id
    assert keyring.get(record.key_id).key_id == record.key_id

    # На диске нет открытого DEK и нет его в метаданных записи.
    assert dek not in _db_bytes(tmp_path / "keys.sqlite")
    assert dek not in repr(record).encode()
    # Файл keyring доступен только владельцу.
    assert stat.S_IMODE((tmp_path / "keys.sqlite").stat().st_mode) == 0o600
    for suffix in ("-wal", "-shm"):
        sidecar = tmp_path / ("keys.sqlite" + suffix)
        if sidecar.exists():
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600


def test_keyring_reopens_and_unwraps_the_same_dek(tmp_path, provider):
    path = tmp_path / "keys.sqlite"
    ring = Keyring(path, provider)
    record = ring.ensure_active("alice", "chat", "chat-1")
    dek = ring.unwrap(record)
    ring.close()

    reopened = Keyring(path, provider)
    try:
        again = reopened.get(record.key_id)
        assert again is not None and again.key_id == record.key_id
        assert reopened.unwrap(again) == dek
        assert reopened.active("alice", "chat", "chat-1").key_id == record.key_id
    finally:
        reopened.close()


def test_wrong_root_cannot_unwrap(tmp_path):
    path = tmp_path / "keys.sqlite"
    ring = Keyring(path, StaticKeyProvider.generate())
    record = ring.ensure_active("alice", "chat", "chat-1")
    ring.close()

    other = Keyring(path, StaticKeyProvider.generate())
    try:
        fresh = other.get(record.key_id)
        assert fresh is not None
        with pytest.raises(KeyringDecryptError):
            other.unwrap(fresh)
    finally:
        other.close()


def test_missing_provider_is_fail_closed(tmp_path, provider):
    path = tmp_path / "keys.sqlite"
    ring = Keyring(path, EnvKeyProvider({}))
    try:
        assert ring.provider_available is False
        with pytest.raises(RootKeyUnavailable):
            ring.ensure_active("alice", "chat", "chat-1")
        with pytest.raises(RootKeyUnavailable):
            ring.create_epoch("alice", "chat", "chat-1")
        assert ring.list_keys() == []  # ничего не создано
    finally:
        ring.close()

    # Существующий keyring читается по метаданным, но unwrap без ROOT запрещён.
    good = Keyring(path, provider)
    record = good.ensure_active("alice", "chat", "chat-1")
    good.close()
    locked = Keyring(path, EnvKeyProvider({}))
    try:
        fetched = locked.get(record.key_id)
        assert fetched is not None
        with pytest.raises(RootKeyUnavailable):
            locked.unwrap(fetched)
    finally:
        locked.close()


def test_rotate_retires_old_epoch_and_keeps_history_readable(keyring):
    first = keyring.ensure_active("alice", "chat", "chat-1")
    dek1 = keyring.unwrap(first)
    second = keyring.rotate("alice", "chat", "chat-1")
    assert second.epoch == 2
    assert second.key_id != first.key_id
    dek2 = keyring.unwrap(second)
    assert dek2 != dek1

    old = keyring.get_epoch("alice", "chat", "chat-1", 1)
    assert old is not None and old.state == "retired"
    assert keyring.unwrap(old) == dek1
    assert keyring.active("alice", "chat", "chat-1").epoch == 2
    assert keyring.get_epoch("alice", "chat", "chat-1", 2).state == "active"
    # Явный номер занятой эпохи — ошибка.
    with pytest.raises(KeyringError):
        keyring.create_epoch("alice", "chat", "chat-1", epoch=1)


def test_ensure_active_is_idempotent_and_scoped_per_user_and_chat(keyring):
    a = keyring.ensure_active("alice", "chat", "chat-1")
    assert keyring.ensure_active("alice", "chat", "chat-1").key_id == a.key_id
    b = keyring.ensure_active("alice", "chat", "chat-2")
    c = keyring.ensure_active("bob", "chat", "chat-1")
    d = keyring.ensure_active("alice", "store", "chat-1")
    assert len({a.key_id, b.key_id, c.key_id, d.key_id}) == 4


def test_destroy_blocks_reads_and_removes_wrapped_bytes(keyring, tmp_path):
    record = keyring.ensure_active("alice", "chat", "chat-1")
    dek = keyring.unwrap(record)
    wrapped_before = record.wrapped_dek

    assert keyring.destroy("alice", "chat", "chat-1") == 1
    with pytest.raises(KeyDestroyed):
        keyring.unwrap(record)  # даже устаревший объект перечитывает состояние
    with pytest.raises(KeyDestroyed):
        keyring.ensure_active("alice", "chat", "chat-1")
    with pytest.raises(KeyDestroyed):
        keyring.rotate("alice", "chat", "chat-1")

    stored = keyring.get(record.key_id)
    assert stored.state == "destroyed" and stored.wrapped_dek == b""
    assert wrapped_before not in _db_bytes(tmp_path / "keys.sqlite")
    assert dek not in _db_bytes(tmp_path / "keys.sqlite")


def test_destroy_key_by_id(keyring):
    record = keyring.ensure_active("alice", "chat", "chat-1")
    assert keyring.destroy_key(record.key_id) is True
    assert keyring.destroy_key(record.key_id) is False
    with pytest.raises(KeyDestroyed):
        keyring.unwrap(record)


def test_wrap_aad_binds_columns_and_rejects_moved_rows(tmp_path, provider):
    path = tmp_path / "keys.sqlite"
    ring = Keyring(path, provider)
    record = ring.ensure_active("alice", "chat", "chat-1")
    ring.close()

    # Подменяем user_id в строке: AAD реконструируется из колонок -> unwrap падает.
    conn = sqlite3.connect(str(path))
    conn.execute("UPDATE keyring SET user_id = 'bob' WHERE key_id = ?", (record.key_id,))
    conn.commit()
    conn.close()
    ring2 = Keyring(path, provider)
    try:
        moved = ring2.get(record.key_id)
        with pytest.raises(KeyringDecryptError):
            ring2.unwrap(moved)
    finally:
        ring2.close()

    # Аналогично при подмене scope_id.
    conn = sqlite3.connect(str(path))
    conn.execute("UPDATE keyring SET user_id = 'alice', scope_id = 'chat-2' WHERE key_id = ?", (record.key_id,))
    conn.commit()
    conn.close()
    ring3 = Keyring(path, provider)
    try:
        moved = ring3.get(record.key_id)
        with pytest.raises(KeyringDecryptError):
            ring3.unwrap(moved)
    finally:
        ring3.close()


def test_wrap_aad_is_deterministic_and_versioned():
    aad = wrap_aad("chat", "alice", "chat-1", 1)
    assert aad == wrap_aad("chat", "alice", "chat-1", 1)
    assert aad != wrap_aad("chat", "alice", "chat-1", 2)
    assert aad != wrap_aad("chat", "bob", "chat-1", 1)


def test_validation_of_scope_and_epoch(keyring):
    with pytest.raises(ValueError):
        keyring.ensure_active("", "chat", "chat-1")
    with pytest.raises(ValueError):
        keyring.ensure_active("alice", "unknown", "chat-1")
    with pytest.raises(ValueError):
        keyring.ensure_active("alice", "chat", "")
    with pytest.raises(ValueError):
        keyring.create_epoch("alice", "chat", "chat-1", epoch=0)
    with pytest.raises(ValueError):
        keyring.get(b"short")
