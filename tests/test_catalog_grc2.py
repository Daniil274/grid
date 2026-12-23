"""GRC2-каталог: opt-in codec, шифрование metadata/preview, blind-index, legacy.

Проверяем, что в защищённом режиме открытый каталог не содержит plaintext
чувствительных полей (metadata/инструкций/preview/first_user) ни в основном
файле SQLite, ни в WAL, при этом list/get/search API сохранены, а legacy-строки
читаются явным путём.
"""

from __future__ import annotations

import sqlite3

import pytest

from core.conversation_catalog import ContextCatalog
from core.crypto import (
    CryptoError,
    EnvelopeCodec,
    EnvKeyProvider,
    Keyring,
    StaticKeyProvider,
)

SECRET_INSTRUCTIONS = "SYSTEM-INSTRUCTION-DO-NOT-LEAK-9f3a"
SECRET_PREVIEW = "PREVIEW-ONLY-SECRET-7c2d"
SECRET_FIRST = "nebula secret question 41b7"
SECRET_TITLE = "Project Aurora"


def _files_bytes(path) -> bytes:
    """Сырые байты основного файла и WAL/SHM (если есть)."""
    chunks = []
    for suffix in ("", "-wal", "-shm"):
        candidate = path.with_name(path.name + suffix)
        if candidate.exists():
            chunks.append(candidate.read_bytes())
    return b"".join(chunks)


def _codec(keyring, *, user="user-a", scope="chat") -> EnvelopeCodec:
    return EnvelopeCodec(keyring, user_id=user, scope=scope)


def _record(context_id="ctx-secret-1"):
    return {
        "context_id": context_id,
        "metadata": {
            "title": SECRET_TITLE,
            "workspace": "/work/aurora",
            "project_id": "proj-7",
            "agent_instructions": SECRET_INSTRUCTIONS,
            "last_context_assembly": {"preview": SECRET_PREVIEW},
            "preview": SECRET_PREVIEW,
        },
        "message_count": 4,
        "visible_count": 3,
        "first_user": {
            "role": "user",
            "content": SECRET_FIRST,
            "timestamp": "2026-01-01T00:00:00Z",
        },
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
        "size": 123,
        "mtime_ns": 456,
    }


def test_protected_catalog_encrypts_and_keeps_api(tmp_path):
    keyring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    codec = _codec(keyring)
    catalog = ContextCatalog(tmp_path / "chat_index.sqlite", codec=codec)
    catalog.put(_record())

    row = catalog.row("ctx-secret-1")
    assert row is not None
    assert row["metadata"]["title"] == SECRET_TITLE
    assert row["metadata"]["agent_instructions"] == SECRET_INSTRUCTIONS
    assert row["metadata"]["last_context_assembly"]["preview"] == SECRET_PREVIEW
    assert row["messages"][0]["content"] == SECRET_FIRST
    assert row["message_count"] == 4 and row["visible_count"] == 3
    assert catalog.count() == 1
    assert set(catalog.rows()) == {"ctx-secret-1"}

    # Точный blind-index: слово из title/first_user находится, префикс — нет.
    assert catalog.search("aurora") == ["ctx-secret-1"]
    assert catalog.search("nebula") == ["ctx-secret-1"]
    assert catalog.search("nebu") == []

    # В БД только служебные поля открытым текстом, чувствительные — GRC2.
    conn = sqlite3.connect(str(catalog.path))
    try:
        metadata, first_user, text = conn.execute(
            "SELECT metadata, first_user, text FROM chats WHERE context_id=?",
            ("ctx-secret-1",),
        ).fetchone()
        assert metadata.startswith("g2:") and first_user.startswith("g2:")
        assert text == ""
        assert conn.execute("SELECT COUNT(*) FROM chats_fts").fetchone()[0] == 0
        tokens = [r[0] for r in conn.execute("SELECT token FROM chats_blind")]
        assert tokens and all(len(token) == 32 for token in tokens)
    finally:
        conn.close()

    raw = _files_bytes(catalog.path)
    for secret in (
        SECRET_INSTRUCTIONS.encode(),
        SECRET_PREVIEW.encode(),
        SECRET_FIRST.encode(),
        SECRET_TITLE.encode(),
        b"agent_instructions",
        b"last_context_assembly",
    ):
        assert secret not in raw, f"plaintext leaked into SQLite/WAL: {secret!r}"
    catalog.close()


def test_protected_catalog_rewrite_uses_new_revision(tmp_path):
    keyring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    catalog = ContextCatalog(tmp_path / "chat_index.sqlite", codec=_codec(keyring))
    catalog.put(_record())
    changed = _record()
    changed["metadata"] = {**changed["metadata"], "title": "Renamed Omega"}
    catalog.put(changed)

    row = catalog.row("ctx-secret-1")
    assert row["metadata"]["title"] == "Renamed Omega"
    assert catalog.search("omega") == ["ctx-secret-1"]
    # Токен старого заголовка исчез из blind-index после перезаписи.
    assert catalog.search("project") == []

    conn = sqlite3.connect(str(catalog.path))
    try:
        rev, metadata = conn.execute(
            "SELECT rev, metadata FROM chats WHERE context_id=?", ("ctx-secret-1",)
        ).fetchone()
        assert rev == 2 and metadata.startswith("g2:")
    finally:
        conn.close()
    catalog.close()


def test_protected_catalog_reads_legacy_plaintext_explicitly(tmp_path):
    path = tmp_path / "chat_index.sqlite"
    legacy = ContextCatalog(path)
    legacy.put({
        "context_id": "ctx-legacy",
        "metadata": {"title": "Legacy Title"},
        "message_count": 2,
        "visible_count": 2,
        "first_user": {"role": "user", "content": "legacy question"},
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-02T00:00:00Z",
    })
    legacy.close()

    keyring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    protected = ContextCatalog(path, codec=_codec(keyring))
    try:
        row = protected.row("ctx-legacy")
        assert row["metadata"]["title"] == "Legacy Title"
        assert row["messages"][0]["content"] == "legacy question"
        assert protected.search("legacy") == ["ctx-legacy"]
    finally:
        protected.close()


def test_catalog_user_and_scope_isolation(tmp_path):
    provider = StaticKeyProvider.generate()
    keyring = Keyring(tmp_path / "keys.sqlite", provider)
    path = tmp_path / "chat_index.sqlite"
    catalog = ContextCatalog(path, codec=_codec(keyring, user="user-a", scope="chat"))
    catalog.put(_record())
    catalog.close()

    other_user = ContextCatalog(path, codec=_codec(keyring, user="user-b", scope="chat"))
    try:
        with pytest.raises(CryptoError):
            other_user.row("ctx-secret-1")
    finally:
        other_user.close()

    other_scope = ContextCatalog(path, codec=_codec(keyring, user="user-a", scope="store"))
    try:
        with pytest.raises(CryptoError):
            other_scope.row("ctx-secret-1")
    finally:
        other_scope.close()


def test_catalog_protected_fails_closed_without_root(tmp_path):
    provider = EnvKeyProvider({})
    keyring = Keyring(tmp_path / "keys.sqlite", provider)
    catalog = ContextCatalog(tmp_path / "chat_index.sqlite", codec=_codec(keyring))
    try:
        with pytest.raises(CryptoError):
            catalog.put(_record())
    finally:
        catalog.close()
