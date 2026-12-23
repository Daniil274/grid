"""GRC2-память: opt-in codec, шифрование тел/payload, blind-index, legacy.

Проверяем сохранение list/get/search API, отсутствие plaintext в SQLite/WAL,
exact blind-token профиль, изоляцию user/scope/namespace и явное чтение
legacy-plaintext записей.
"""

from __future__ import annotations

import sqlite3

import pytest

from core.crypto import (
    CryptoError,
    EnvelopeCodec,
    EnvKeyProvider,
    Keyring,
    StaticKeyProvider,
)
from core.memory import MemoryQuery, MemoryRecord, SQLiteMemoryBackend

SECRET_BODY = "quasar decision body SECRET-BODY-5e8a"
SECRET_TITLE = "SECRET-TITLE-3d1c"
SECRET_KEY = "secret-key-9b2f"
SECRET_TAG = "secret-tag-77aa"
SECRET_META = "SECRET-META-1f0d"


def _files_bytes(path) -> bytes:
    chunks = []
    for suffix in ("", "-wal", "-shm"):
        candidate = path.with_name(path.name + suffix)
        if candidate.exists():
            chunks.append(candidate.read_bytes())
    return b"".join(chunks)


def _codec(keyring, *, user="user-a", scope="store") -> EnvelopeCodec:
    return EnvelopeCodec(keyring, user_id=user, scope=scope)


def _backend(tmp_path, codec, *, tenant="tenant-1", db_name="memory.sqlite"):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return SQLiteMemoryBackend(
        workspace, tmp_path / db_name, tenant_id=tenant, codec=codec
    )


def _record(content=SECRET_BODY, key=SECRET_KEY):
    return MemoryRecord(
        content,
        key=key,
        title=SECRET_TITLE,
        tags=(SECRET_TAG,),
        metadata={"note": SECRET_META},
        confidence=0.8,
    )


def test_protected_memory_encrypts_and_keeps_api(tmp_path):
    keyring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    backend = _backend(tmp_path, _codec(keyring))
    first = backend.remember(_record())

    loaded = backend.get(first.id)
    assert loaded is not None
    assert loaded.content == SECRET_BODY
    assert loaded.title == SECRET_TITLE and loaded.key == SECRET_KEY
    assert loaded.tags == (SECRET_TAG,) and loaded.metadata["note"] == SECRET_META
    assert [r.id for r in backend.list_records()] == [first.id]
    assert backend.stats()["total"] == 1

    hit = backend.search(MemoryQuery("quasar"))[0]
    assert hit.record.id == first.id and hit.bm25_rank is not None
    # Точный blind-token: префикс не даёт bm25-ранга (лексика может сработать).
    for prefix_hit in backend.search(MemoryQuery("quasa")):
        assert prefix_hit.bm25_rank is None

    # Supersede: старая запись остаётся читаемой, payload перешифрован.
    newer = backend.remember(_record("newer quasar decision body"), supersedes=first.id)
    old = backend.get(first.id)
    assert old.superseded_by == newer.id and old.content == SECRET_BODY
    assert backend.get(newer.id).content == "newer quasar decision body"

    # В БД только GRC2-шифртекст и HMAC-токены, plaintext-FTS отсутствует.
    conn = sqlite3.connect(str(backend.db_path))
    try:
        rows = conn.execute(
            "SELECT content, payload, memory_key, content_hash FROM l1_facts"
        ).fetchall()
        assert rows
        for content, payload, memory_key, content_hash in rows:
            assert content.startswith("g2:") and payload.startswith("g2:")
            assert memory_key != SECRET_KEY and len(memory_key) == 32
            assert len(content_hash) == 64
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_fts'"
        ).fetchone() is None
        tokens = [r[0] for r in conn.execute("SELECT token FROM memory_blind")]
        assert tokens and all(len(token) == 32 for token in tokens)
    finally:
        conn.close()

    raw = _files_bytes(backend.db_path)
    for secret in (
        SECRET_BODY.encode(), SECRET_TITLE.encode(), SECRET_KEY.encode(),
        SECRET_TAG.encode(), SECRET_META.encode(), b"quasar",
    ):
        assert secret not in raw, f"plaintext leaked into SQLite/WAL: {secret!r}"

    assert backend.forget(newer.id) is True
    assert backend.get(newer.id) is None
    conn = sqlite3.connect(str(backend.db_path))
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_blind WHERE id=?", (newer.id,)
        ).fetchone()[0] == 0
    finally:
        conn.close()
    backend.close()


def test_protected_memory_reads_legacy_plaintext_explicitly(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = tmp_path / "memory.sqlite"
    legacy = SQLiteMemoryBackend(workspace, db_path, tenant_id="tenant-1")
    old = legacy.remember(MemoryRecord("legacy plaintext fact", key="legacy-key"))
    legacy.close()

    keyring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    protected = SQLiteMemoryBackend(
        workspace, db_path, tenant_id="tenant-1", codec=_codec(keyring)
    )
    try:
        loaded = protected.get(old.id)
        assert loaded is not None and loaded.content == "legacy plaintext fact"
        hits = protected.search(MemoryQuery("legacy"))
        assert any(hit.record.id == old.id for hit in hits)
        assert [r.id for r in protected.list_records()] == [old.id]
    finally:
        protected.close()


def test_memory_user_scope_and_namespace_isolation(tmp_path):
    provider = StaticKeyProvider.generate()
    keyring = Keyring(tmp_path / "keys.sqlite", provider)
    backend = _backend(tmp_path, _codec(keyring, user="user-a", scope="store"))
    record = backend.remember(_record())
    backend.close()

    # Другой пользователь того же namespace не может открыть payload.
    other_user = _backend(tmp_path, _codec(keyring, user="user-b", scope="store"))
    try:
        with pytest.raises(CryptoError):
            other_user.get(record.id)
    finally:
        other_user.close()

    # Другой scope (chat вместо store) — отказ привязки.
    other_scope = _backend(tmp_path, _codec(keyring, user="user-a", scope="chat"))
    try:
        with pytest.raises(CryptoError):
            other_scope.get(record.id)
    finally:
        other_scope.close()

    # Другой tenant/namespace: запись не видна и поиск пуст.
    other_tenant = _backend(tmp_path, _codec(keyring, user="user-a"), tenant="tenant-2")
    try:
        assert other_tenant.get(record.id) is None
        assert other_tenant.search(MemoryQuery("quasar")) == []
    finally:
        other_tenant.close()


def test_memory_protected_fails_closed_without_root(tmp_path):
    provider = EnvKeyProvider({})
    keyring = Keyring(tmp_path / "keys.sqlite", provider)
    backend = _backend(tmp_path, _codec(keyring))
    try:
        with pytest.raises(CryptoError):
            backend.remember(_record())
    finally:
        backend.close()


def test_legacy_duplicate_is_reused_and_upgraded(tmp_path):
    """Повторная запись legacy-факта не создаёт дубликат и переводит его на GRC2."""
    import hashlib
    import json
    import sqlite3

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = tmp_path / "memory.sqlite"
    legacy = SQLiteMemoryBackend(workspace, db_path, tenant_id="tenant-1")
    record = _record(content="Комментарии на русском", key="preference.language")
    original = legacy.remember(record)
    legacy.close()

    keyring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    protected = _backend(tmp_path, _codec(keyring))
    upgraded = protected.remember(record)
    assert upgraded.id == original.id
    assert len(protected.list_records()) == 1

    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT payload, memory_key, content_hash, rev FROM l1_facts WHERE id=?",
        (original.id,),
    ).fetchone()
    conn.close()
    assert row[0].startswith("g2:")
    assert row[1] != record.key
    assert row[2] != hashlib.sha256(record.content.encode("utf-8")).hexdigest()
    assert row[3] == 2
    assert "Комментарии на русском" not in json.dumps(row, ensure_ascii=False)
    protected.close()
    keyring.close()
