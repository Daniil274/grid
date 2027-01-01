"""Workspace/tenant isolated SQLite memory with optional FTS5 and lexical RRF."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import stat
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import RLock
from types import MappingProxyType
from typing import ClassVar, Optional, Self

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core.crypto import EnvelopeCodec, StoreType, derive_user_kek, root_fingerprint
from core.crypto.errors import EnvelopeBindingError

from .models import (
    MemoryContextPack,
    MemoryLayer,
    MemoryQuery,
    MemoryRecord,
    MemoryScope,
    MemorySearchHit,
    StaleStatus,
    build_context_pack,
    list_records_via_search,
    reciprocal_rank_fusion,
    record_from_dict,
    record_to_dict,
    utc_now,
)

logger = logging.getLogger("grid.memory.sqlite")


_WORD_RE = re.compile(r"\w+")


def _normalize_text(text: str) -> str:
    """NFKC + casefold; для ASCII это ровно lower() (быстрый путь без копий NFKC)."""
    if text.isascii():
        return text.lower()
    return unicodedata.normalize("NFKC", text).casefold()


def _tokens_normalized(normalized: str) -> set[str]:
    return set(_WORD_RE.findall(normalized))


def _trigrams_normalized(normalized: str) -> set[str]:
    text = " ".join(normalized.split())
    if len(text) < 3:
        return set()
    # zip в C-цикле + join заметно дешевле индексации-срезов на каждую запись.
    return set(map("".join, zip(text, text[1:], text[2:])))


def _search_text(content: str, title: str, key: str, tags: Iterable[str]) -> str:
    """Текст, по которому считается лексический score (одинаково в индексе и поиске)."""
    return " ".join((content, title, key, *tags))


def _search_text_from_data(data: Mapping[str, object]) -> str:
    return _search_text(data["content"], data["title"], data["key"], data["tags"])  # type: ignore[arg-type]


def _index_terms(text: str) -> tuple[set[str], set[str]]:
    """N-граммы (триграммы) и короткие токены текста в нормализованном виде.

    Триграммы покрывают пересечение токенов длиной >=3 и саму триграммную
    компоненту score; для токенов длиной 1-2 отдельно храним точные токены.
    """
    normalized = _normalize_text(text)
    trigrams = _trigrams_normalized(normalized)
    short_tokens = {token for token in _tokens_normalized(normalized) if len(token) < 3}
    return trigrams, short_tokens


def _tokens(text: str) -> set[str]:
    return _tokens_normalized(_normalize_text(text))


def _trigrams(text: str) -> set[str]:
    return _trigrams_normalized(_normalize_text(text))


def _content_hash(content: str) -> str:
    normalized = " ".join(unicodedata.normalize("NFKC", content).casefold().split())
    return hashlib.sha256(normalized.encode()).hexdigest()


#: Префикс маркера GRC2-текста: отличает шифртекст от legacy-plaintext.
_GRC2_PREFIX = "g2:"

#: Версия схемы производного n-граммного индекса (legacy-plaintext).
_NGRAM_INDEX_VERSION = "1"

#: Доля документов namespace, выше которой индексный отбор кандидатов
#: невыгоден (широкий запрос): безопасно откатываемся к полному проходу.
_NGRAM_SELECTIVITY_LIMIT = 0.2


def _blind_token(key: bytes, token: str) -> str:
    """Детерминированный HMAC-токен слова (exact blind-index, без plaintext)."""
    return hmac.new(key, token.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _derive_blind_key(codec: EnvelopeCodec, namespace: str) -> bytes:
    """Ключ blind-index памяти: ROOT -> per-user KEK -> домен памяти/namespace."""
    root = codec.keyring.provider.root_key
    base = derive_user_kek(root, codec.user_id)
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=namespace.encode("utf-8"),
        info=b"grid:memory-blind-v1",
    ).derive(base)


class SQLiteMemoryBackend:
    name = "sqlite"
    _tables: ClassVar[Mapping[MemoryLayer, str]] = MappingProxyType({
        MemoryLayer.L0: "l0_refs", MemoryLayer.L1: "l1_facts",
        MemoryLayer.L2: "l2_scenarios", MemoryLayer.L3: "l3_profile",
    })

    def __init__(self, workspace_root: str | Path, db_path: str | Path | None = None,
                 *, tenant_id: str = "default", enable_fts: bool = True,
                 codec: Optional[EnvelopeCodec] = None) -> None:
        self.workspace_root = Path(workspace_root).resolve(strict=True)
        if not self.workspace_root.is_dir() or not tenant_id:
            raise ValueError("A workspace directory and tenant_id are required")
        self.db_path = Path(db_path) if db_path is not None else self.workspace_root / ".grid/memory.sqlite"
        if not self.db_path.is_absolute():
            self.db_path = self.workspace_root / self.db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.namespace = hashlib.sha256(json.dumps(
            [str(self.workspace_root), tenant_id], ensure_ascii=False).encode()).hexdigest()
        # opt-in защищённый режим: без codec поведение прежнее (legacy plaintext),
        # с codec — GRC2 для content/payload и exact blind-index вместо plaintext FTS.
        self.codec = codec
        self._protected = codec is not None
        self._blind_key_cache: Optional[bytes] = None
        self._lock = RLock()
        self._closed = False
        self._fts = False
        self._blind = False
        self._ngram = False
        self._ns_id: Optional[int] = None
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            for table in self._tables.values():
                conn.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
                    namespace TEXT NOT NULL, id TEXT NOT NULL, scope TEXT NOT NULL,
                    category TEXT NOT NULL, memory_key TEXT NOT NULL, content_hash TEXT NOT NULL,
                    content TEXT NOT NULL, payload TEXT NOT NULL, superseded_by TEXT,
                    rev INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(namespace, id))""")
                # Миграция существующих таблиц: колонка rev для монотонного GRC2.
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if "rev" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
                conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_dedup ON {table} "
                             "(namespace,scope,category,memory_key,content_hash) WHERE superseded_by IS NULL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_meta ("
                "namespace TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,"
                " PRIMARY KEY(namespace, key))"
            )
            # Компактный производный n-граммный индекс: namespace/запись
            # интернированы в целые id, чтобы не дублировать 64-байтный
            # namespace и UUID на каждой триграмме.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_ns ("
                "namespace TEXT PRIMARY KEY, ns_id INTEGER NOT NULL UNIQUE)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_docs ("
                "doc_id INTEGER PRIMARY KEY, ns_id INTEGER NOT NULL,"
                " layer TEXT NOT NULL, record_id TEXT NOT NULL,"
                " UNIQUE(ns_id, layer, record_id))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_terms ("
                "ns_id INTEGER NOT NULL, kind INTEGER NOT NULL, term TEXT NOT NULL,"
                " doc_id INTEGER NOT NULL,"
                " PRIMARY KEY(ns_id, kind, term, doc_id)) WITHOUT ROWID"
            )
            if self._protected:
                # Plaintext FTS в защищённом режиме не наполняем; старые
                # производные plaintext-строки этого namespace чистим.
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_fts'"
                ).fetchone():
                    conn.execute("DELETE FROM memory_fts WHERE namespace=?", (self.namespace,))
                self._clear_ngram_index(conn)
                if enable_fts:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS memory_blind ("
                        "namespace TEXT NOT NULL, id TEXT NOT NULL, layer TEXT NOT NULL,"
                        " token TEXT NOT NULL, PRIMARY KEY(namespace, id, layer, token))"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS memory_blind_token "
                        "ON memory_blind(namespace, token)"
                    )
                    self._blind = True
            elif enable_fts:
                try:
                    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(namespace UNINDEXED, id UNINDEXED, layer UNINDEXED, content)")
                    self._fts = True
                    # Reconcile indices also when a database was previously opened without FTS.
                    conn.execute("DELETE FROM memory_fts WHERE namespace=?", (self.namespace,))
                    for layer, table in self._tables.items():
                        conn.execute(f"INSERT INTO memory_fts(namespace,id,layer,content) SELECT namespace,id,?,content FROM {table} WHERE namespace=?", (layer.value, self.namespace))
                except sqlite3.OperationalError as exc:
                    if "no such module" not in str(exc).lower():
                        raise
            if not self._protected:
                self._ensure_ngram_index(conn)
        if self._protected:
            self._sync_derived_key()

    def _meta_value(self, conn: sqlite3.Connection, key: str) -> Optional[str]:
        row = conn.execute(
            "SELECT value FROM memory_meta WHERE namespace=? AND key=?",
            (self.namespace, key),
        ).fetchone()
        return row[0] if row else None

    def _set_meta_value(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO memory_meta(namespace, key, value) VALUES (?, ?, ?)"
            " ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value",
            (self.namespace, key, value),
        )

    def _clear_ngram_index(self, conn: sqlite3.Connection) -> None:
        """Удалить plaintext-производный n-граммный индекс этого namespace."""
        row = conn.execute(
            "SELECT ns_id FROM memory_ns WHERE namespace=?", (self.namespace,)
        ).fetchone()
        if row:
            ns_id = int(row[0])
            conn.execute("DELETE FROM memory_terms WHERE ns_id=?", (ns_id,))
            conn.execute("DELETE FROM memory_docs WHERE ns_id=?", (ns_id,))
        conn.execute(
            "DELETE FROM memory_meta WHERE namespace=? AND key=?",
            (self.namespace, "ngram_index_version"),
        )

    def _ensure_ngram_index(self, conn: sqlite3.Connection) -> None:
        """Создать/донаполнить n-граммный индекс, в том числе для старой БД."""
        row = conn.execute(
            "SELECT ns_id FROM memory_ns WHERE namespace=?", (self.namespace,)
        ).fetchone()
        if row:
            ns_id = int(row[0])
        else:
            max_id = int(conn.execute(
                "SELECT COALESCE(MAX(ns_id), 0) FROM memory_ns"
            ).fetchone()[0])
            ns_id = max_id + 1
            conn.execute(
                "INSERT INTO memory_ns(namespace, ns_id) VALUES (?, ?)",
                (self.namespace, ns_id),
            )
        self._ns_id = ns_id
        if self._meta_value(conn, "ngram_index_version") != _NGRAM_INDEX_VERSION:
            self._rebuild_ngram_index(conn, ns_id)
            self._set_meta_value(conn, "ngram_index_version", _NGRAM_INDEX_VERSION)
        self._ngram = True

    def _rebuild_ngram_index(self, conn: sqlite3.Connection, ns_id: int) -> None:
        """Полная перестройка индекса namespace (старая БД или смена версии)."""
        conn.execute("DELETE FROM memory_terms WHERE ns_id=?", (ns_id,))
        conn.execute("DELETE FROM memory_docs WHERE ns_id=?", (ns_id,))
        batch: list[tuple[int, int, str, int]] = []
        for layer, table in self._tables.items():
            rows = conn.execute(
                f"SELECT id, payload FROM {table} WHERE namespace=?", (self.namespace,)
            )
            for rid, raw_payload in rows:
                data = self._decode_payload(raw_payload, rid)
                trigrams, short_tokens = _index_terms(_search_text_from_data(data))
                cursor = conn.execute(
                    "INSERT INTO memory_docs(ns_id, layer, record_id) VALUES (?, ?, ?)",
                    (ns_id, layer.value, rid),
                )
                doc_id = int(cursor.lastrowid)
                batch.extend((ns_id, 0, term, doc_id) for term in trigrams)
                batch.extend((ns_id, 1, term, doc_id) for term in short_tokens)
                if len(batch) >= 50_000:
                    conn.executemany(
                        "INSERT OR IGNORE INTO memory_terms(ns_id, kind, term, doc_id)"
                        " VALUES (?, ?, ?, ?)",
                        batch,
                    )
                    batch.clear()
        if batch:
            conn.executemany(
                "INSERT OR IGNORE INTO memory_terms(ns_id, kind, term, doc_id)"
                " VALUES (?, ?, ?, ?)",
                batch,
            )

    def _delete_ngram_terms(
        self, conn: sqlite3.Connection, doc_id: int, record: Optional[MemoryRecord],
    ) -> None:
        """Удалить термины документа: точно по старым терминам или скан-fallback."""
        assert self._ns_id is not None
        if record is not None:
            trigrams, short_tokens = _index_terms(
                _search_text(record.content, record.title, record.key, record.tags)
            )
            deletes = [(self._ns_id, 0, term, doc_id) for term in trigrams]
            deletes.extend((self._ns_id, 1, term, doc_id) for term in short_tokens)
            conn.executemany(
                "DELETE FROM memory_terms WHERE ns_id=? AND kind=? AND term=? AND doc_id=?",
                deletes,
            )
        else:
            # Редкий путь (не удалось восстановить старый текст, например import):
            # без индекса по doc_id допустим один проход по namespace.
            conn.execute(
                "DELETE FROM memory_terms WHERE ns_id=? AND doc_id=?",
                (self._ns_id, doc_id),
            )

    def _replace_ngram_record(
        self, conn: sqlite3.Connection, record: MemoryRecord,
        old_record: Optional[MemoryRecord] = None,
    ) -> None:
        """Обновить индекс записи после remember/upsert."""
        if not self._ngram or self._ns_id is None:
            return
        layer_value = record.layer.value
        row = conn.execute(
            "SELECT doc_id FROM memory_docs WHERE ns_id=? AND layer=? AND record_id=?",
            (self._ns_id, layer_value, record.id),
        ).fetchone()
        if row is not None:
            doc_id = int(row[0])
            old_for_layer = old_record if (
                old_record is not None and old_record.layer == record.layer
            ) else None
            self._delete_ngram_terms(conn, doc_id, old_for_layer)
        else:
            cursor = conn.execute(
                "INSERT INTO memory_docs(ns_id, layer, record_id) VALUES (?, ?, ?)",
                (self._ns_id, layer_value, record.id),
            )
            doc_id = int(cursor.lastrowid)
        trigrams, short_tokens = _index_terms(
            _search_text(record.content, record.title, record.key, record.tags)
        )
        if trigrams or short_tokens:
            conn.executemany(
                "INSERT OR IGNORE INTO memory_terms(ns_id, kind, term, doc_id)"
                " VALUES (?, ?, ?, ?)",
                [(self._ns_id, 0, term, doc_id) for term in trigrams]
                + [(self._ns_id, 1, term, doc_id) for term in short_tokens],
            )

    def _purge_ngram_record(
        self, conn: sqlite3.Connection, layer_value: str, record_id: str,
        record: Optional[MemoryRecord] = None,
    ) -> None:
        """Убрать запись из plaintext-индекса (forget или переход в protected)."""
        row = conn.execute(
            "SELECT d.ns_id, d.doc_id FROM memory_ns n"
            " JOIN memory_docs d ON d.ns_id = n.ns_id"
            " WHERE n.namespace=? AND d.layer=? AND d.record_id=?",
            (self.namespace, layer_value, record_id),
        ).fetchone()
        if row is None:
            return
        ns_id, doc_id = int(row[0]), int(row[1])
        previous = self._ns_id
        self._ns_id = ns_id
        try:
            self._delete_ngram_terms(conn, doc_id, record)
        finally:
            self._ns_id = previous
        conn.execute("DELETE FROM memory_docs WHERE doc_id=?", (doc_id,))

    def _indexed_candidate_ids(
        self, conn: sqlite3.Connection, layers: tuple[MemoryLayer, ...],
        query_tri: set[str], short_tokens: set[str],
    ) -> Optional[set[str]]:
        """Точный надмножественный отбор id, у которых score может быть > 0.

        Возвращает None, если n-граммные статистики показывают широкий запрос:
        тогда вызывающий использует прежний полный проход (результат тот же,
        без потери полноты и без вычитывания миллионов posting-строк).
        """
        assert self._ns_id is not None
        candidates: set[str] = set()
        layer_values = [layer.value for layer in layers]
        if not layer_values or (not query_tri and not short_tokens):
            return candidates
        groups = [(0, sorted(query_tri)), (1, sorted(short_tokens))]
        total_docs = int(conn.execute(
            "SELECT COUNT(*) FROM memory_docs WHERE ns_id=?", (self._ns_id,)
        ).fetchone()[0] or 0)
        if total_docs == 0:
            return candidates
        # Предварительная статистика: сумма posting-строк по терминам запроса —
        # верхняя оценка числа кандидатов. Считаем без материализации id.
        postings = 0
        for kind, terms in groups:
            for start in range(0, len(terms), 300):
                chunk = terms[start:start + 300]
                marks = ",".join("?" for _ in chunk)
                postings += int(conn.execute(
                    "SELECT COUNT(*) FROM memory_terms"
                    f" WHERE ns_id=? AND kind=? AND term IN ({marks})",
                    (self._ns_id, kind, *chunk),
                ).fetchone()[0] or 0)
        limit = max(64, int(total_docs * _NGRAM_SELECTIVITY_LIMIT))
        if postings > limit:
            return None
        doc_ids: set[int] = set()
        for kind, terms in groups:
            if not terms:
                continue
            for start in range(0, len(terms), 300):
                chunk = terms[start:start + 300]
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "SELECT doc_id FROM memory_terms"
                    f" WHERE ns_id=? AND kind=? AND term IN ({marks})"
                    " LIMIT ?",
                    (self._ns_id, kind, *chunk, limit + 1),
                )
                found = [row[0] for row in rows]
                if len(found) > limit:
                    return None
                doc_ids.update(found)
        if not doc_ids:
            return candidates
        layer_set = set(layer_values)
        ordered_docs = sorted(doc_ids)
        for start in range(0, len(ordered_docs), 500):
            chunk = ordered_docs[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT layer, record_id FROM memory_docs WHERE doc_id IN ({marks})",
                chunk,
            )
            for layer, record_id in rows:
                if layer in layer_set:
                    candidates.add(record_id)
        return candidates

    def _derived_fingerprint(self) -> str:
        assert self.codec is not None
        return root_fingerprint(self.codec.keyring.provider.root_key).hex()

    def _sync_derived_key(self) -> None:
        """Перестроить keyed memory_key/content_hash/blind после ротации ROOT.

        Привязанные к ROOT производные поля (memory_key, content_hash,
        memory_blind) после смены активного ROOT устаревают; строки с g2:
        payload пересчитываются из расшифрованной записи. Pure-legacy строки
        не трогаем: они и так читаются явным legacy-путём.
        """
        if not self._protected:
            return
        with self._connection() as conn:
            stored = self._meta_value(conn, "derived_root_fp")
            protected_rows = sum(
                int(conn.execute(
                    f"SELECT COUNT(*) FROM {table}"
                    " WHERE namespace=? AND payload LIKE 'g2:%'",
                    (self.namespace,),
                ).fetchone()[0] or 0)
                for table in self._tables.values()
            )
            if stored is None and not protected_rows:
                return
            current = self._derived_fingerprint()
            if stored == current:
                return
            key = self._blind_key()
            for layer, table in self._tables.items():
                rows = conn.execute(
                    f"SELECT id, payload FROM {table}"
                    " WHERE namespace=? AND payload LIKE 'g2:%'",
                    (self.namespace,),
                ).fetchall()
                for row in rows:
                    try:
                        record = record_from_dict(self._decode_payload(row["payload"], row["id"]))
                    except EnvelopeBindingError:
                        # Общая keyring может содержать записи другого пользователя.
                        continue
                    conn.execute(
                        f"UPDATE {table} SET memory_key=?, content_hash=?"
                        " WHERE namespace=? AND id=?",
                        (self._stored_key(record.key), self._content_hash(record.content),
                         self.namespace, row["id"]),
                    )
                    if self._blind:
                        conn.execute(
                            "DELETE FROM memory_blind WHERE namespace=? AND id=? AND layer=?",
                            (self.namespace, row["id"], layer.value),
                        )
                        text = " ".join((record.content, record.title, record.key, *record.tags))
                        for token in sorted(_tokens(text)):
                            conn.execute(
                                "INSERT OR IGNORE INTO memory_blind(namespace,id,layer,token)"
                                " VALUES (?,?,?,?)",
                                (self.namespace, row["id"], layer.value,
                                 _blind_token(key, token)),
                            )
            self._set_meta_value(conn, "derived_root_fp", current)
        logger.info(
            "Memory namespace %s: ROOT rotated, derived index rebuilt (%d rows)",
            self.namespace, protected_rows,
        )

    def _blind_key(self) -> bytes:
        """Ленивый ключ exact blind-index; без ROOT — fail-closed."""
        if self._blind_key_cache is None:
            assert self.codec is not None
            self._blind_key_cache = _derive_blind_key(self.codec, self.namespace)
        return self._blind_key_cache

    def _stored_key(self, key: str) -> str:
        """memory_key в БД: в защищённом режиме — blind-токен, не plaintext."""
        if not self._protected:
            return key
        return _blind_token(self._blind_key(), "key:" + key)

    def _content_hash(self, content: str) -> str:
        """content_hash для dedup: в защищённом режиме keyed HMAC, не sha256."""
        normalized = " ".join(unicodedata.normalize("NFKC", content).casefold().split())
        if not self._protected:
            return _content_hash(content)
        return hmac.new(
            self._blind_key(), b"hash:" + normalized.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def _seal_field(self, plaintext: str, *, record_id: str, field: str, rev: int) -> str:
        """Зашифровать поле записи GRC2-текстом (g2:...)."""
        assert self.codec is not None
        return self.codec.seal_text(
            store_type=StoreType.MEMORY, scope_id=self.namespace, record_id=record_id,
            field=field, plaintext=plaintext.encode("utf-8"), rev=rev,
        )

    def _encode_row_fields(self, record: MemoryRecord, *, rev: int) -> tuple[str, str]:
        """Вернуть (payload, content) для записи: GRC2 в protected, plaintext иначе."""
        payload_plain = json.dumps(record_to_dict(record))
        if not self._protected:
            return payload_plain, record.content
        payload = self._seal_field(payload_plain, record_id=record.id, field="payload", rev=rev)
        content = self._seal_field(record.content, record_id=record.id, field="content", rev=rev)
        return payload, content

    def _decode_payload(self, payload: str, record_id: str) -> dict:
        """Расшифровать payload; legacy-plaintext читается явным путём."""
        if self._protected and isinstance(payload, str) and payload.startswith(_GRC2_PREFIX):
            assert self.codec is not None
            raw = self.codec.open_text(
                payload, store_type=StoreType.MEMORY, scope_id=self.namespace,
                record_id=record_id, field="payload",
            )
            return json.loads(raw.decode("utf-8"))
        # Явный путь чтения legacy: строка записана до включения codec.
        return json.loads(payload)

    def _update_indexes(
        self, conn: sqlite3.Connection, record: MemoryRecord,
        old_record: Optional[MemoryRecord] = None,
    ) -> None:
        """Обновить производный индекс записи (n-граммы/FTS либо blind)."""
        if self._protected:
            # Защищённый режим не хранит plaintext-производные; на случай
            # старой строки убираем её из n-граммного индекса.
            self._purge_ngram_record(conn, record.layer.value, record.id, old_record)
            if self._blind:
                conn.execute(
                    "DELETE FROM memory_blind WHERE namespace=? AND id=? AND layer=?",
                    (self.namespace, record.id, record.layer.value),
                )
                key = self._blind_key()
                text = _search_text(record.content, record.title, record.key, record.tags)
                for token in sorted(_tokens(text)):
                    conn.execute(
                        "INSERT OR IGNORE INTO memory_blind(namespace,id,layer,token) "
                        "VALUES (?,?,?,?)",
                        (self.namespace, record.id, record.layer.value,
                         _blind_token(key, token)),
                    )
            return
        self._replace_ngram_record(conn, record, old_record)
        if self._fts:
            conn.execute(
                "DELETE FROM memory_fts WHERE namespace=? AND id=? AND layer=?",
                (self.namespace, record.id, record.layer),
            )
            conn.execute(
                "INSERT INTO memory_fts VALUES (?,?,?,?)",
                (self.namespace, record.id, record.layer, record.content),
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._closed:
                raise RuntimeError("Memory backend is closed")
            conn = sqlite3.connect(str(self.db_path), timeout=10)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA busy_timeout=10000")
                with conn:
                    yield conn
            finally:
                conn.close()

    def forget(self, record_id: str) -> bool:
        """Delete only within this host-bound namespace, including the index."""
        removed = False
        with self._connection() as conn:
            for layer, table in self._tables.items():
                row = conn.execute(
                    f"SELECT payload FROM {table} WHERE namespace=? AND id=?",
                    (self.namespace, record_id),
                ).fetchone()
                old_record = None
                if self._ngram and row is not None:
                    try:
                        old_record = record_from_dict(
                            self._decode_payload(row["payload"], record_id)
                        )
                    except Exception:
                        old_record = None
                self._purge_ngram_record(conn, layer.value, record_id, old_record)
                cursor = conn.execute(f"DELETE FROM {table} WHERE namespace=? AND id=?",
                                      (self.namespace, record_id))
                removed = removed or cursor.rowcount > 0
            if self._fts:
                conn.execute("DELETE FROM memory_fts WHERE namespace=? AND id=?", (self.namespace, record_id))
            if self._blind:
                conn.execute("DELETE FROM memory_blind WHERE namespace=? AND id=?", (self.namespace, record_id))
        return removed

    def forget_namespace(self) -> int:
        """Delete every record of this namespace - every layer, superseded ones,
        the index and the vectors; how many records went. A chat's or a
        project's memory goes so when the chat or project does."""
        removed = 0
        with self._connection() as conn:
            for table in self._tables.values():
                removed += conn.execute(f"DELETE FROM {table} WHERE namespace=?", (self.namespace,)).rowcount
            ns_row = conn.execute(
                "SELECT ns_id FROM memory_ns WHERE namespace=?", (self.namespace,)
            ).fetchone()
            if ns_row:
                ns_id = int(ns_row[0])
                conn.execute("DELETE FROM memory_terms WHERE ns_id=?", (ns_id,))
                conn.execute("DELETE FROM memory_docs WHERE ns_id=?", (ns_id,))
            if self._fts:
                conn.execute("DELETE FROM memory_fts WHERE namespace=?", (self.namespace,))
            if self._blind:
                conn.execute("DELETE FROM memory_blind WHERE namespace=?", (self.namespace,))
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vectors'").fetchone():
                conn.execute("DELETE FROM memory_vectors WHERE namespace=?", (self.namespace,))
        return removed

    def _safe_path(self, file_path: str) -> Path:
        path = Path(file_path)
        path = (path if path.is_absolute() else self.workspace_root / path).resolve()
        if not path.is_relative_to(self.workspace_root):
            raise ValueError("Memory file_path escapes workspace")
        return path

    def _fingerprint(self, path: Path) -> tuple[int, str]:
        """Stream a regular file through anchored, no-follow descriptors (POSIX).

        Resolving alone is not sufficient: a symlink could be swapped between
        validation and opening. Descriptor traversal closes that escape route.
        """
        parts = path.relative_to(self.workspace_root).parts
        if not parts or not hasattr(os, "O_NOFOLLOW"):
            raise OSError("Secure regular-file access unavailable")
        fd = os.open(self.workspace_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for component in parts[:-1]:
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(file_fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise OSError("Memory source is not a regular file")
                digest = hashlib.sha256()
                while chunk := stream.read(65536):
                    digest.update(chunk)
                after = os.fstat(stream.fileno())
                if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                    raise OSError("Memory source changed while being read")
                return after.st_mtime_ns, digest.hexdigest()
        finally:
            os.close(fd)

    def _snapshot(self, record: MemoryRecord) -> MemoryRecord:
        if not record.file_path and record.source_ref:
            if record.source_ref.startswith("file:"):
                record = replace(record, file_path=record.source_ref[5:])
            elif ":" not in record.source_ref:
                candidate = self._safe_path(record.source_ref)
                if candidate.is_file():
                    record = replace(record, file_path=record.source_ref)
        if not record.file_path:
            return replace(record, stale_status=StaleStatus.UNVERIFIED)
        path = self._safe_path(record.file_path)
        relative = str(path.relative_to(self.workspace_root))
        try:
            mtime, digest = self._fingerprint(path)
        except OSError:
            return replace(record, file_path=relative, file_mtime_ns=None,
                           file_sha256=None, stale_status=StaleStatus.UNVERIFIED)
        return replace(record, file_path=relative, file_mtime_ns=mtime,
                       file_sha256=digest, stale_status=StaleStatus.FRESH)

    def check_staleness(self, record: MemoryRecord) -> MemoryRecord:
        if not record.file_path:
            # Запись без файла всегда UNVERIFIED; в сохранённом payload это уже
            # так, поэтому replace (дорогая копия frozen-dataclass) не нужен.
            if record.stale_status == StaleStatus.UNVERIFIED:
                return record
            return replace(record, stale_status=StaleStatus.UNVERIFIED)
        try:
            path = self._safe_path(record.file_path)
            mtime = path.stat().st_mtime_ns
            if record.file_sha256 is None:
                status = StaleStatus.UNVERIFIED
            elif mtime == record.file_mtime_ns:
                status = StaleStatus.FRESH
            else:
                status = (StaleStatus.FRESH if self._fingerprint(path)[1]
                          == record.file_sha256 else StaleStatus.STALE)
        except (OSError, ValueError):
            status = StaleStatus.STALE
        return replace(record, stale_status=status)

    def remember(self, record: MemoryRecord, *, supersedes: str | None = None) -> MemoryRecord:
        record = self._snapshot(replace(record, updated_at=utc_now()))
        table = self._tables[record.layer]
        stored_key = self._stored_key(record.key)
        digest = self._content_hash(record.content)
        with self._connection() as conn:
            # Serialize read-modify-write across processes as well as threads.
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                f"SELECT id, payload, rev FROM {table} WHERE namespace=? AND scope=? AND category=?"
                " AND memory_key=? AND content_hash=? AND superseded_by IS NULL",
                (self.namespace, record.scope, record.category, stored_key, digest),
            ).fetchone()
            if existing is None and self._protected:
                # Legacy-строки имеют plaintext key/hash и не совпадают с keyed
                # индексом. Находим такую запись по содержимому, чтобы не
                # создавать дубликат; последующий upsert переведёт её на GRC2.
                legacy_rows = conn.execute(
                    f"SELECT id, payload, rev FROM {table}"
                    " WHERE namespace=? AND scope=? AND category=?"
                    " AND superseded_by IS NULL AND payload NOT LIKE 'g2:%'",
                    (self.namespace, record.scope, record.category),
                ).fetchall()
                for candidate in legacy_rows:
                    old_record = record_from_dict(
                        self._decode_payload(candidate["payload"], candidate["id"])
                    )
                    if old_record.key == record.key and old_record.content == record.content:
                        existing = candidate
                        break
            old_for_index: Optional[MemoryRecord] = None
            if existing:
                old = record_from_dict(self._decode_payload(existing["payload"], existing["id"]))
                old_for_index = old
                record = replace(record, id=old.id, created_at=old.created_at)
            # Монотонный rev строки (нужен для одноразового MK в GRC2).
            current = conn.execute(
                f"SELECT rev, payload FROM {table} WHERE namespace=? AND id=?",
                (self.namespace, record.id),
            ).fetchone()
            rev = (int(current["rev"]) if current else 0) + 1
            if current and old_for_index is None:
                try:
                    old_for_index = record_from_dict(
                        self._decode_payload(current["payload"], record.id)
                    )
                except Exception:
                    old_for_index = None
            if supersedes and supersedes != record.id:
                old_row = conn.execute(
                    f"SELECT id, payload, rev FROM {table} WHERE namespace=? AND id=?",
                    (self.namespace, supersedes),
                ).fetchone()
                if old_row is None:
                    raise ValueError("Superseded record does not exist in this namespace/layer")
                old = replace(
                    record_from_dict(self._decode_payload(old_row["payload"], old_row["id"])),
                    superseded_by=record.id, updated_at=utc_now(),
                )
                old_rev = int(old_row["rev"]) + 1
                old_payload, old_content = self._encode_row_fields(old, rev=old_rev)
                conn.execute(
                    f"UPDATE {table} SET superseded_by=?, payload=?, content=?, rev=?"
                    " WHERE namespace=? AND id=?",
                    (record.id, old_payload, old_content, old_rev, self.namespace, supersedes),
                )
            payload, content = self._encode_row_fields(record, rev=rev)
            conn.execute(f"""INSERT INTO {table}
                (namespace,id,scope,category,memory_key,content_hash,content,payload,superseded_by,rev)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(namespace,id) DO UPDATE SET scope=excluded.scope, category=excluded.category,
                memory_key=excluded.memory_key, content_hash=excluded.content_hash, content=excluded.content,
                payload=excluded.payload, superseded_by=excluded.superseded_by, rev=excluded.rev""",
                         (self.namespace, record.id, record.scope, record.category, stored_key, digest,
                          content, payload, record.superseded_by, rev))
            self._update_indexes(conn, record, old_for_index)
        return record

    def get(self, record_id: str) -> MemoryRecord | None:
        with self._connection() as conn:
            for table in self._tables.values():
                row = conn.execute(
                    f"SELECT id, payload FROM {table} WHERE namespace=? AND id=?",
                    (self.namespace, record_id),
                ).fetchone()
                if row:
                    return self.check_staleness(
                        record_from_dict(self._decode_payload(row["payload"], row["id"]))
                    )
        return None

    def search(self, query: MemoryQuery) -> list[MemorySearchHit]:
        if not query.layers or not query.scopes:
            return []
        # Лёгкий проход по декодированным payload: полный MemoryRecord строится
        # только для hits, а не для каждой строки слоя.
        rows_by_id: dict[str, dict] = {}
        bm25: list[str] = []
        # Scope — колонка строки (пишется из record.scope в remember), поэтому
        # фильтр вынесен в SQL: меньше декодирований payload при том же наборе.
        # Проверка по record.scope ниже остаётся как страховка эквивалентности.
        scope_values = [str(scope) for scope in query.scopes]
        scope_set = set(query.scopes)
        scope_marks = ",".join("?" for _ in scope_values)
        with self._connection() as conn:
            normalized_query = _normalize_text(query.text)
            query_tokens = _tokens_normalized(normalized_query)
            query_tri = _trigrams_normalized(normalized_query)
            tokens = sorted(query_tokens)
            short_tokens = {token for token in query_tokens if len(token) < 3}
            bm25_ids: list[str] = []
            if tokens and self._protected and self._blind:
                # Exact blind-index: только точное совпадение HMAC-токена слова.
                key = self._blind_key()
                blind_tokens = sorted({_blind_token(key, token) for token in tokens})
                marks = ",".join("?" for _ in blind_tokens)
                rows = conn.execute(
                    "SELECT id, COUNT(*) AS hits FROM memory_blind"
                    " WHERE namespace=? AND token IN (" + marks + ")"
                    " GROUP BY id ORDER BY hits DESC, id",
                    (self.namespace, *blind_tokens),
                )
                bm25_ids = list(dict.fromkeys(row["id"] for row in rows))
            elif tokens and self._fts:
                expression = " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)
                rows = conn.execute("SELECT id FROM memory_fts WHERE memory_fts MATCH ? AND namespace=? ORDER BY bm25(memory_fts),id", (expression, self.namespace))
                bm25_ids = list(dict.fromkeys(row[0] for row in rows))

            def collect(rows: Iterable[sqlite3.Row | tuple[str, str]]) -> None:
                for rid, raw_payload in rows:
                    data = self._decode_payload(raw_payload, rid)
                    # record_from_dict отбрасывает неизвестные ключи; для
                    # страховки повторяем проверку scope по payload.
                    if data.get("scope", MemoryScope.PROJECT) not in scope_set:
                        continue
                    if data.get("file_path"):
                        record = self.check_staleness(record_from_dict(data))
                        data["stale_status"] = record.stale_status
                    else:
                        # check_staleness без file_path всегда даёт UNVERIFIED.
                        data["stale_status"] = StaleStatus.UNVERIFIED
                    if query.include_stale or data["stale_status"] != StaleStatus.STALE:
                        rows_by_id[data["id"]] = data

            # Индекс применим только для legacy-plaintext и непустого запроса,
            # где есть триграммы или короткие токены. Защищённый режим и
            # запросы без текста идут прежним полным путём без индекса.
            indexed = (bool(query.text.strip()) and not self._protected and self._ngram
                       and bool(query_tri or short_tokens))
            if indexed:
                candidate_ids = self._indexed_candidate_ids(
                    conn, query.layers, query_tri, short_tokens
                )
                if candidate_ids is None:
                    # Широкий запрос: безопасный fallback на полный проход.
                    indexed = False
            if indexed:
                assert candidate_ids is not None
                # FTS/blind-ранжирование не обязано совпадать с лексическим,
                # поэтому все его id добавляются к кандидатам до scoring.
                candidate_ids.update(bm25_ids)
                ids = sorted(candidate_ids)
                for layer in query.layers:
                    table = self._tables[layer]
                    for start in range(0, len(ids), 300):
                        chunk = ids[start:start + 300]
                        marks = ",".join("?" for _ in chunk)
                        sql = (f"SELECT id, payload FROM {table} WHERE namespace=?"
                               f" AND id IN ({marks}) AND scope IN ({scope_marks})"
                               + ("" if query.include_superseded else " AND superseded_by IS NULL"))
                        collect(conn.execute(
                            sql, (self.namespace, *chunk, *scope_values)
                        ))
            if not indexed:
                for layer in query.layers:
                    table = self._tables[layer]
                    sql = (f"SELECT id, payload FROM {table} WHERE namespace=? AND scope IN ({scope_marks})"
                           + ("" if query.include_superseded else " AND superseded_by IS NULL"))
                    collect(conn.execute(sql, (self.namespace, *scope_values)))
            bm25 = [rid for rid in bm25_ids if rid in rows_by_id]
        if not query.text.strip():
            ordered = sorted(rows_by_id.values(), key=lambda d: (d["updated_at"], d["id"]), reverse=True)
            return [MemorySearchHit(record, record.confidence) for record in (
                record_from_dict(d) for d in ordered[:query.limit])]
        lexical_scores: dict[str, float] = {}
        if query_tokens or query_tri:
            query_tri_count = len(query_tri)
            for rid, data in rows_by_id.items():
                text = _search_text_from_data(data)
                normalized = _normalize_text(text)
                score = 0.0
                if query_tokens:
                    tokens = _tokens_normalized(normalized)
                    score += len(tokens & query_tokens) / max(1, len(query_tokens))
                if query_tri:
                    tri = _trigrams_normalized(normalized)
                    common = len(tri & query_tri)
                    # |A∪B| = |A|+|B|−|A∩B|: не строим лишнее объединение.
                    score += common / max(1, len(tri) + query_tri_count - common)
                if score > 0:
                    lexical_scores[rid] = score
        lexical = sorted(lexical_scores, key=lambda rid: (-lexical_scores[rid], rid))
        fused = reciprocal_rank_fusion([bm25, lexical])
        bm_ranks = {rid: i for i, rid in enumerate(bm25, 1)}
        lex_ranks = {rid: i for i, rid in enumerate(lexical, 1)}
        return [MemorySearchHit(record_from_dict(rows_by_id[rid]), score,
                                bm_ranks.get(rid), lex_ranks.get(rid), score)
                for rid, score in list(fused.items())[:query.limit]]

    def build_context(self, query: MemoryQuery) -> MemoryContextPack:
        return build_context_pack(self, query)

    def list_records(self, **options: object) -> list[MemoryRecord]:
        """Browse this namespace (see models.list_records_via_search)."""
        return list_records_via_search(self, **options)  # type: ignore[arg-type]

    def stats(self) -> dict[str, object]:
        """Exact live record counts per layer, with staleness checked now."""
        counts: dict[str, int] = {}
        stale = 0
        with self._connection() as conn:
            for layer, table in self._tables.items():
                rows = conn.execute(f"SELECT id, payload FROM {table} WHERE namespace=? AND superseded_by IS NULL",
                                    (self.namespace,)).fetchall()
                counts[layer.value] = len(rows)
                stale += sum(1 for row in rows if self.check_staleness(
                    record_from_dict(self._decode_payload(row["payload"], row["id"]))
                ).stale_status == StaleStatus.STALE)
        return {"counts": counts, "stale_count": stale, "total": sum(counts.values())}

    def healthcheck(self) -> bool:
        try:
            with self._connection() as conn:
                return conn.execute("SELECT 1").fetchone()[0] == 1
        except (sqlite3.Error, RuntimeError):
            return False

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
