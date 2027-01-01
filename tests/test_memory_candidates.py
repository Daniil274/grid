"""Индексированный отбор кандидатов памяти: полнота, обновление и fallback.

Проверяем, что n-граммный индекс даёт тот же результат, что и эталонный
полный проход (включая короткие токены и края), что в применимых случаях
payload декодируется только у кандидатов, а старые БД и изменения индекса
поддерживаются; защищённый режим и пустой запрос идут прежним полным путём.
"""
from __future__ import annotations

import sqlite3

import pytest

from core.crypto import EnvelopeCodec, Keyring, StaticKeyProvider
from core.memory import (
    MemoryLayer,
    MemoryQuery,
    MemoryRecord,
    MemoryScope,
    SQLiteMemoryBackend,
)
from tests.test_memory_search_equivalence import _assert_same, legacy_search


def _count_terms(db_path, namespace: str) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM memory_terms n"
            " JOIN memory_ns ns ON ns.ns_id = n.ns_id WHERE ns.namespace=?",
            (namespace,),
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


def test_indexed_candidates_equivalent_on_edges(tmp_path):
    backend = SQLiteMemoryBackend(tmp_path)
    records = [
        MemoryRecord("alpha beta gamma database", key="k1", tags=("sql",),
                     scope=MemoryScope.PROJECT),
        MemoryRecord("a ab abc x_y q7", key="short", layer=MemoryLayer.L2,
                     scope=MemoryScope.USER),
        MemoryRecord("Café Straße ＤＡＴＡＢＡＳＥ", key="unicode",
                     scope=MemoryScope.SYSTEM, tags=("mut",)),
        MemoryRecord("!!! punctuation only ???", key="punct"),
        MemoryRecord("token-37 subsystem-37 uniquezqx", key="rare"),
        MemoryRecord("sub-system_9 alpha", key="sub", layer=MemoryLayer.L3),
    ]
    for record in records:
        backend.remember(record)
    queries = [
        MemoryQuery("rare", limit=10), MemoryQuery("uniquezqx", limit=10),
        MemoryQuery("token-37 subsystem-37", limit=10),
        MemoryQuery("a", limit=100), MemoryQuery("ab", limit=100),
        MemoryQuery("q7", limit=100), MemoryQuery("x_y", limit=100),
        MemoryQuery("!!!", limit=100), MemoryQuery("Café", limit=100),
        MemoryQuery("ＤＡＴＡＢＡＳＥ", limit=100),
        MemoryQuery("alpha beta", scopes=(MemoryScope.USER, MemoryScope.SYSTEM)),
        MemoryQuery("alpha", layers=(MemoryLayer.L2,), include_superseded=True),
        MemoryQuery("", limit=100), MemoryQuery("   ", limit=100),
    ]
    for query in queries:
        _assert_same(backend, query)
    backend.close()


def test_selective_query_decodes_only_candidates(tmp_path, monkeypatch):
    backend = SQLiteMemoryBackend(tmp_path)
    target = backend.remember(MemoryRecord("zzqxjv rare needle", key="target"))
    for i in range(120):
        backend.remember(MemoryRecord(f"common filler {i} alpha beta", key=f"f-{i}"))

    original = backend._decode_payload
    decoded: list[str] = []

    def counted(payload: str, record_id: str):
        decoded.append(record_id)
        return original(payload, record_id)

    monkeypatch.setattr(backend, "_decode_payload", counted)
    hits = backend.search(MemoryQuery("zzqxjv", limit=10))
    assert [hit.record.id for hit in hits] == [target.id]
    assert len(decoded) == 1

    # Запрос с коротким токеном тоже идёт через индекс (точный токен-индекс).
    backend.remember(MemoryRecord("q7 short only", key="short-target"))
    decoded.clear()
    hits = backend.search(MemoryQuery("q7", limit=10))
    assert len(hits) == 1
    assert len(decoded) == 1

    # Пустой запрос — прежний полный путь (сортировка по updated_at), декодирует все.
    decoded.clear()
    backend.search(MemoryQuery("", limit=10))
    assert len(decoded) > 100
    backend.close()


def test_old_database_backfill_and_incremental_updates(tmp_path):
    backend = SQLiteMemoryBackend(tmp_path)
    backend.remember(MemoryRecord(id="rec-1", content="hootzqx", key="k1"))
    backend.remember(MemoryRecord(id="rec-2", content="beta otherword", key="k2"))
    namespace = backend.namespace
    db_path = backend.db_path
    assert _count_terms(db_path, namespace) > 0
    backend.close()

    # Имитируем старую БД: производных таблиц/метки индекса ещё нет.
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute("DROP TABLE memory_terms")
        conn.execute("DROP TABLE memory_docs")
        conn.execute("DROP TABLE memory_ns")
        conn.execute("DELETE FROM memory_meta WHERE namespace=? AND key='ngram_index_version'",
                     (namespace,))
    conn.close()

    reopened = SQLiteMemoryBackend(tmp_path)
    try:
        assert _count_terms(db_path, namespace) > 0
        assert [h.record.id for h in reopened.search(MemoryQuery("hootzqx"))] == ["rec-1"]
        _assert_same(reopened, MemoryQuery("hootzqx"))

        reopened.remember(MemoryRecord(id="rec-1", content="blimyvq", key="k1"))
        assert [h.record.id for h in reopened.search(MemoryQuery("blimyvq"))] == ["rec-1"]
        assert "rec-1" not in [h.record.id for h in reopened.search(MemoryQuery("hootzqx"))]
        _assert_same(reopened, MemoryQuery("blimyvq"))

        assert reopened.forget("rec-1") is True
        assert "rec-1" not in [h.record.id for h in reopened.search(MemoryQuery("blimyvq"))]
        conn = sqlite3.connect(str(db_path))
        try:
            left = conn.execute(
                "SELECT COUNT(*) FROM memory_docs d JOIN memory_ns ns ON ns.ns_id=d.ns_id"
                " WHERE ns.namespace=? AND d.record_id='rec-1'",
                (namespace,),
            ).fetchone()[0]
            assert left == 0
        finally:
            conn.close()

        reopened.forget_namespace()
        assert _count_terms(db_path, namespace) == 0
    finally:
        reopened.close()


def test_protected_mode_uses_full_path_and_clears_plaintext_index(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    db_path = tmp_path / "mem.sqlite"
    plain = SQLiteMemoryBackend(workspace, db_path)
    plain.remember(MemoryRecord("legacy secret phrase", key="legacy"))
    namespace = plain.namespace
    assert _count_terms(db_path, namespace) > 0
    plain.close()

    keyring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    codec = EnvelopeCodec(keyring, user_id="user-a", scope="store")
    protected = SQLiteMemoryBackend(workspace, db_path, codec=codec)
    try:
        # Открытие защищённого режима убирает прежний plaintext-индекс.
        assert _count_terms(db_path, namespace) == 0
        assert protected.search(MemoryQuery("legacy secret"))[0].record.content == "legacy secret phrase"
        protected.remember(MemoryRecord("new protected secret", key="secret"))
        _assert_same(protected, MemoryQuery("new protected secret"))
        _assert_same(protected, MemoryQuery("legacy secret"))
        # Защищённые данные не наполняют plaintext-индекс.
        assert _count_terms(db_path, namespace) == 0
    finally:
        protected.close()


def test_wide_query_uses_safe_full_scan_fallback(tmp_path, monkeypatch):
    """Широкий запрос: статистика индекса > порога → полный проход без потерь."""
    backend = SQLiteMemoryBackend(tmp_path, enable_fts=False)
    for i in range(80):
        backend.remember(MemoryRecord(
            f"alpha beta common filler {i}", key=f"common-{i}",
            scope=MemoryScope.PROJECT,
        ))
    backend.remember(MemoryRecord("alpha uniquezqx marker", key="rare",
                                  scope=MemoryScope.USER))

    original = backend._decode_payload
    decoded: list[str] = []

    def counted(payload: str, record_id: str):
        decoded.append(record_id)
        return original(payload, record_id)

    monkeypatch.setattr(backend, "_decode_payload", counted)
    query = MemoryQuery("alpha", limit=100, scopes=(MemoryScope.PROJECT, MemoryScope.USER))
    hits = backend.search(query)
    assert len(hits) == 81
    # Fallback декодирует все строки (широкий запрос), а не только индексных кандидатов.
    assert len(decoded) == 81
    _assert_same(backend, query)

    # Узкий запрос по-прежнему идёт через индекс и декодирует только кандидата.
    decoded.clear()
    narrow = MemoryQuery("uniquezqx", limit=10)
    assert [h.record.key for h in backend.search(narrow)] == ["rare"]
    assert len(decoded) == 1
    _assert_same(backend, narrow)
    backend.close()
