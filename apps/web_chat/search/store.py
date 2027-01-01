"""SQLite-хранилище производного индекса поиска: schema, FTS5, векторы, заметки.

Файл один на пользователя (``<user_root>/search.sqlite``). Индекс производный:
его можно удалить и перестроить, исходные ``.grc`` не трогаются. Тело чанка
шифруется тем же ``ConversationCodec``, если задан ``GRID_SECRETS_KEY``;
FTS posting-листы неизбежно хранят токены — это документированная остаточная
особенность, а тело и сниппеты шифруются.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import gzip
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from core.conversation_store import ConversationCodec, StoreError
from web_chat.search.text import index_tokens

logger = logging.getLogger("grid.web_chat.search.store")

#: Версия схемы файла поиска (2 — убраны дублирующие индексы, сжатие тел).
SCHEMA_VERSION = 2
#: Имя файла рядом с разговорами.
SEARCH_DB_NAME = "search.sqlite"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS chats (
        context_id TEXT PRIMARY KEY,
        root_id TEXT,
        project_id TEXT,
        agent_key TEXT,
        title TEXT NOT NULL DEFAULT '',
        title_norm TEXT NOT NULL DEFAULT '',
        updated_at TEXT,
        file_size INTEGER,
        file_mtime_ns INTEGER,
        content_sig TEXT,
        state TEXT NOT NULL DEFAULT 'pending',
        indexed_at REAL,
        last_error TEXT,
        truncated INTEGER NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        context_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        role TEXT NOT NULL,
        ord INTEGER NOT NULL,
        ts TEXT,
        text_hash TEXT NOT NULL,
        indexed_at REAL,
        PRIMARY KEY (context_id, message_id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS chunks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        context_id TEXT NOT NULL,
        root_id TEXT,
        project_id TEXT,
        agent_key TEXT,
        chunk_key TEXT NOT NULL,
        message_ids TEXT NOT NULL DEFAULT '[]',
        anchor_message_id TEXT,
        role TEXT NOT NULL DEFAULT 'user',
        ord INTEGER NOT NULL DEFAULT 0,
        text_hash TEXT NOT NULL,
        body BLOB NOT NULL,
        sealed INTEGER NOT NULL DEFAULT 0,
        chars INTEGER NOT NULL DEFAULT 0,
        spans TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT,
        UNIQUE (context_id, chunk_key)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS embeddings (
        text_hash TEXT NOT NULL,
        model TEXT NOT NULL,
        dims INTEGER NOT NULL,
        vector BLOB NOT NULL,
        norm REAL NOT NULL,
        created_at REAL,
        PRIMARY KEY (text_hash, model)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS deleted_contexts (
        context_id TEXT PRIMARY KEY,
        deleted_at REAL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS protected_titles (
        context_id TEXT PRIMARY KEY,
        tokens TEXT NOT NULL DEFAULT ''
    );
    """,
    # Уникальный индекс (context_id, chunk_key) и первичный ключ messages уже
    # покрывают выборки по context_id; дублирующие индексы только раздували
    # файл (сотни байт на чанк). Оставляем только индекс по модели векторов
    # и состоянию чатов, которые реально используются в запросах.
    "DROP INDEX IF EXISTS chunks_context;",
    "DROP INDEX IF EXISTS chunks_root;",
    "DROP INDEX IF EXISTS chunks_project;",
    "DROP INDEX IF EXISTS chunks_anchor;",
    "DROP INDEX IF EXISTS messages_context;",
    "CREATE INDEX IF NOT EXISTS chats_state ON chats (state);",
    "CREATE INDEX IF NOT EXISTS embeddings_model ON embeddings (model);",
)


class SearchStoreUnavailable(RuntimeError):
    """Файл индекса повреждён или несовместим; поиск должен деградировать."""


class SearchQueryInterrupted(RuntimeError):
    """SQLite-запрос прерван кооперативной отменой или дедлайном."""


class SearchStore:
    """Одно соединение с ``search.sqlite`` под одним RLock."""

    def __init__(
        self,
        path: Path,
        *,
        codec: Optional[ConversationCodec] = None,
        protected: Any = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.codec = codec
        # Protected-профиль инъектируется явно (opt-in); None = legacy-режим.
        self.protected = protected
        self._lock = threading.RLock()
        self._closed = False
        self._fts = False
        self._fts_contentless = False
        self._db: Optional[sqlite3.Connection] = None
        try:
            self._open()
        except sqlite3.DatabaseError as exc:
            logger.warning("Search index %s is damaged (%s), rebuilding", self.path, exc)
            self._quarantine()
            self._open()

    @staticmethod
    def path_of(conversation_directory: Path) -> Path:
        return Path(conversation_directory).parent / SEARCH_DB_NAME

    def _quarantine(self) -> None:
        """Отложить несовместимый/битый файл в ``search.sqlite.bad`` и начать заново."""
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(self.path) + suffix)
            if not source.exists():
                continue
            target = Path(str(self.path) + ".bad" + suffix)
            try:
                if target.exists():
                    os.replace(source, target)
                else:
                    os.replace(source, target)
            except OSError:
                logger.warning("Could not move %s aside", source, exc_info=True)

    def _open(self) -> None:
        with self._lock:
            self._closed = False
            self._db = sqlite3.connect(
                str(self.path), check_same_thread=False, isolation_level=None, timeout=10.0
            )
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
            self._db.execute("PRAGMA busy_timeout = 5000")
            if self.protected is not None:
                # В protected-режиме удалённые страницы затираются, чтобы
                # старые данные не оставались в свободных блоках/WAL.
                self._db.execute("PRAGMA secure_delete = ON")
            found = self._db.execute("PRAGMA user_version").fetchone()
            version = int(found[0] or 0) if found else 0
            if version > SCHEMA_VERSION:
                self._db.close()
                raise sqlite3.DatabaseError(
                    f"search index version {version} is newer than supported {SCHEMA_VERSION}"
                )
            for statement in _SCHEMA:
                self._db.execute(statement)
            self._create_fts()
            self._db.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
            self.set_meta("schema_version", str(SCHEMA_VERSION))
            self._configure_profile()
            # Права 0600 и на WAL/SHM: в WAL попадает свежая запись (включая
            # тела чанков без ключа и токены FTS), поэтому файлы рядом с
            # основной БД не должны быть доступны другим пользователям ОС.
            for suffix in ("", "-wal", "-shm", "-journal"):
                candidate = Path(str(self.path) + suffix)
                try:
                    if candidate.exists():
                        os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def _configure_profile(self) -> None:
        """Согласовать meta индекса с инъектированным профилем (fail-closed).

        Индекс производный: при первом включении protected-профиля, смене
        версии нормализатора/ключа blind-токенов старые строки (включая
        legacy plaintext) удаляются и индекс перестраивается. Обратный случай
        (protected-БД без профиля) — отказ, чтобы не читать шифртекст как
        plaintext и не деградировать молча.
        """
        assert self._db is not None
        existing = self.get_meta("protected_profile")
        if self.protected is None:
            if existing:
                raise SearchStoreUnavailable(
                    "protected search index requires injected protected profile"
                )
            return
        marker = self.protected.profile_marker
        if existing == marker:
            return
        self._purge_derived()
        self.set_meta("protected_profile", marker)
        self.set_meta("protected_normalizer", self.protected.normalizer_version)
        self.set_meta("protected_token_key_version", str(self.protected.token_key_version))
        self.set_meta("protected_rev", "0")
        # Закрепить очистку на диске: WAL -> основной файл и сжать.
        self.checkpoint()
        try:
            self._db.execute("VACUUM")
        except sqlite3.Error:
            logger.debug("Protected search index vacuum failed", exc_info=True)

    def _purge_derived(self) -> None:
        """Полностью очистить производные таблицы (включая FTS) в одной транзакции."""
        assert self._db is not None
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for table in (
                    "chunks", "messages", "chats", "embeddings",
                    "protected_titles", "deleted_contexts",
                ):
                    self._db.execute(f"DELETE FROM {table}")
                self._db.execute("DROP TABLE IF EXISTS chunks_fts")
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            self._fts = False
            self._fts_contentless = False
            self._create_fts()

    def _next_rev(self) -> int:
        """Монотонный rev для GRC2-конвертов protected-профиля (в meta)."""
        with self._lock:
            raw = self.get_meta("protected_rev", "0") or "0"
            try:
                value = int(raw)
            except ValueError:
                value = 0
            value = (value + 1) & 0xFFFFFFFFFFFFFFFF
            if value == 0:
                value = 1
            self.set_meta("protected_rev", str(value))
            return value

    def _create_fts(self) -> None:
        """FTS5 contentless_delete, если сборка умеет; иначе обычный FTS5.

        Без FTS5 вообще lexical деградирует до LIKE/catalog в сервисе.
        """
        assert self._db is not None
        exists = self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='chunks_fts'"
        ).fetchone()
        if exists:
            try:
                self._db.execute("SELECT rowid FROM chunks_fts LIMIT 1").fetchall()
                self._fts = True
                mode = self.get_meta("fts_mode")
                self._fts_contentless = mode != "contentful"
                return
            except sqlite3.OperationalError:
                self._fts = False
                return
        modes = (
            ("contentless", (
                "CREATE VIRTUAL TABLE chunks_fts USING fts5("
                "tokens, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2')"
            )),
            ("contentful", (
                "CREATE VIRTUAL TABLE chunks_fts USING fts5("
                "tokens, tokenize='unicode61 remove_diacritics 2')"
            )),
        )
        for mode, statement in modes:
            try:
                self._db.execute(statement)
                self._fts = True
                self._fts_contentless = mode == "contentless"
                self.set_meta("fts_mode", mode)
                return
            except sqlite3.OperationalError:
                continue
        self._fts = False
        logger.info("FTS5 is not available; chat search falls back to LIKE/catalog")

    @property
    def fts_available(self) -> bool:
        return self._fts

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._db is not None:
                try:
                    self._db.close()
                except sqlite3.Error:
                    logger.debug("Could not close search index", exc_info=True)
                self._db = None

    def checkpoint(self) -> None:
        """Перенести WAL в основной файл и укоротить его (для замеров размера)."""
        with self._lock:
            if self._db is None or self._closed:
                return
            try:
                self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                logger.debug("Search index checkpoint failed", exc_info=True)

    @contextmanager
    def _tx(self):
        assert self._db is not None
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            else:
                self._db.execute("COMMIT")

    # -- ограниченные по времени чтения --------------------------------------
    def _bounded_fetch(
        self,
        sql: str,
        args: Sequence[Any] = (),
        *,
        cancel: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> List[sqlite3.Row]:
        """Выполнить SELECT с progress_handler, чтобы прервать его по времени.

        SQLite вызывает handler каждые ~1000 инструкций виртуальной машины;
        возврат 1 рвёт запрос ошибкой ``interrupted``. Это даёт кооперативную
        отмену из другого потока (``cancel``) и жёсткий дедлайн: после
        таймаута запрос не продолжает работать в фоне.
        """
        with self._lock:
            if self._closed or self._db is None:
                raise SearchStoreUnavailable("search store is closed")
            bounded = cancel is not None or deadline is not None

            def handler() -> int:
                if cancel is not None and cancel.is_set():
                    return 1
                if deadline is not None and time.monotonic() >= deadline:
                    return 1
                return 0

            if bounded:
                self._db.set_progress_handler(handler, 5000)
            try:
                return self._db.execute(sql, tuple(args)).fetchall()
            except sqlite3.OperationalError as exc:
                if bounded and "interrupted" in str(exc).lower():
                    # Наш handler вернул 1 — это отмена/дедлайн, а не порча БД.
                    raise SearchQueryInterrupted("search query interrupted") from None
                raise
            finally:
                if bounded:
                    self._db.set_progress_handler(None, 0)

    # -- meta ------------------------------------------------------------------
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock:
            if self._db is None:
                return default
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            if self._db is None:
                return
            self._db.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    # -- состояние чатов -------------------------------------------------------
    def chat_state(self, context_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM chats WHERE context_id = ?", (context_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def chat_states(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM chats").fetchall()
            return {row["context_id"]: dict(row) for row in rows}

    def is_tombstoned(self, context_id: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM deleted_contexts WHERE context_id = ?", (context_id,)
            ).fetchone()
            return row is not None

    def clear_tombstone(self, context_id: str) -> None:
        """Снять tombstone после нового реального сохранения чата."""
        with self._lock:
            self._db.execute(
                "DELETE FROM deleted_contexts WHERE context_id = ?", (context_id,)
            )

    def tombstone(self, context_ids: Iterable[str]) -> None:
        now = time.time()
        with self._tx() as db:
            for context_id in context_ids:
                db.execute(
                    "INSERT INTO deleted_contexts(context_id, deleted_at) VALUES (?, ?) "
                    "ON CONFLICT(context_id) DO UPDATE SET deleted_at = excluded.deleted_at",
                    (context_id, now),
                )

    def delete_context(self, context_id: str, *, tombstone: bool = True) -> None:
        """Синхронно удалить чат из индекса (и FTS) и поставить tombstone."""
        with self._tx() as db:
            ids = [row["id"] for row in db.execute(
                "SELECT id FROM chunks WHERE context_id = ?", (context_id,)
            ).fetchall()]
            self._delete_fts(db, ids)
            db.execute("DELETE FROM chunks WHERE context_id = ?", (context_id,))
            db.execute("DELETE FROM messages WHERE context_id = ?", (context_id,))
            db.execute("DELETE FROM chats WHERE context_id = ?", (context_id,))
            db.execute("DELETE FROM protected_titles WHERE context_id = ?", (context_id,))
            if tombstone:
                db.execute(
                    "INSERT INTO deleted_contexts(context_id, deleted_at) VALUES (?, ?) "
                    "ON CONFLICT(context_id) DO UPDATE SET deleted_at = excluded.deleted_at",
                    (context_id, time.time()),
                )

    def _delete_fts(self, db: sqlite3.Connection, chunk_ids: Sequence[int]) -> None:
        if not self._fts:
            return
        for chunk_id in chunk_ids:
            try:
                db.execute("DELETE FROM chunks_fts WHERE rowid = ?", (int(chunk_id),))
            except sqlite3.OperationalError:
                # Обычный contentless FTS5 без contentless_delete не умеет DELETE;
                # таблица тогда остаётся с висящими rowid, но JOIN с chunks их отсекает.
                logger.debug("FTS rowid delete unsupported; leaving rowid %s", chunk_id)

    def update_chat_columns(self, context_id: str, fields: Dict[str, Any]) -> None:
        allowed = {
            "root_id", "project_id", "agent_key", "title", "title_norm",
            "updated_at", "file_size", "file_mtime_ns", "state", "last_error",
            "truncated",
        }
        fields = dict(fields)
        title_tokens: Optional[str] = None
        if self.protected is not None and "title" in fields:
            # В protected-режиме заголовок шифруется, а не пишется plaintext.
            title_text = str(fields.get("title") or "")
            fields["title"] = (
                self.protected.seal_title(context_id, title_text, rev=self._next_rev())
                if title_text else ""
            )
            fields["title_norm"] = ""
            title_tokens = self.protected.tokens_string(title_text)
        keys = [key for key in fields if key in allowed]
        if not keys:
            return
        with self._lock:
            exists = self._db.execute(
                "SELECT 1 FROM chats WHERE context_id = ?", (context_id,)
            ).fetchone()
            if not exists:
                # Строку создаём только в pending: колонок из metadata мало для indexed.
                self._db.execute(
                    "INSERT INTO chats(context_id, state) VALUES (?, 'pending')", (context_id,)
                )
            assignments = ", ".join(f"{key} = ?" for key in keys)
            self._db.execute(
                f"UPDATE chats SET {assignments} WHERE context_id = ?",
                tuple(fields[key] for key in keys) + (context_id,),
            )
            if title_tokens is not None:
                self._db.execute(
                    "INSERT INTO protected_titles(context_id, tokens) VALUES (?, ?) "
                    "ON CONFLICT(context_id) DO UPDATE SET tokens = excluded.tokens",
                    (context_id, title_tokens),
                )

    def update_family_columns(self, root_id: str, fields: Dict[str, Any]) -> None:
        allowed = {"project_id", "agent_key", "title", "title_norm", "updated_at"}
        fields = dict(fields)
        if self.protected is not None and "title" in fields:
            # У каждой ветки свой record_id/rev: шифруем заголовок отдельно.
            title_text = fields.get("title")
            fields.pop("title", None)
            fields.pop("title_norm", None)
            with self._lock:
                rows = self._db.execute(
                    "SELECT context_id FROM chats WHERE root_id = ? OR context_id = ?",
                    (root_id, root_id),
                ).fetchall()
            for row in rows:
                self.update_chat_columns(
                    str(row["context_id"]), {"title": title_text}
                )
        keys = [key for key in fields if key in allowed]
        if not keys:
            return
        assignments = ", ".join(f"{key} = ?" for key in keys)
        with self._lock:
            self._db.execute(
                f"UPDATE chats SET {assignments} WHERE root_id = ? OR context_id = ?",
                tuple(fields[key] for key in keys) + (root_id, root_id),
            )

    def mark_error(self, context_id: str, error: str, state: str = "error") -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO chats(context_id, state, last_error) VALUES (?, ?, ?) "
                "ON CONFLICT(context_id) DO UPDATE SET state = excluded.state, last_error = excluded.last_error",
                (context_id, state, str(error)[:500]),
            )

    # -- замена/запись контекста ----------------------------------------------
    def existing_messages(self, context_id: str) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT message_id, role, ord, text_hash FROM messages WHERE context_id = ? "
                "ORDER BY ord",
                (context_id,),
            ).fetchall()
            return {row["message_id"]: dict(row) for row in rows}

    def chunk_count(self, context_id: Optional[str] = None) -> int:
        with self._lock:
            if context_id is None:
                row = self._db.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()
            else:
                row = self._db.execute(
                    "SELECT COUNT(*) AS n FROM chunks WHERE context_id = ?", (context_id,)
                ).fetchone()
            return int(row["n"] if row is not None else 0)

    def _seal(self, context_id: str, chunk_key: str, text: str) -> Tuple[bytes, int]:
        if self.protected is not None:
            # Protected-профиль: тело чанка уходит в GRC2 (StoreType.SEARCH).
            blob = self.protected.seal_chunk(
                context_id, chunk_key, text, rev=self._next_rev()
            )
            return blob, 1
        raw = text.encode("utf-8")
        # Тело чанка сжимаем до шифрования: для обычного текста это экономит
        # ~50% файла, а для sealed-варианта сжатый plaintext ещё и не выдаёт
        # длину исходника. Флаг sealed остаётся 0/1 (совместимость с 3s).
        packed = gzip.compress(raw, compresslevel=5)
        if self.codec is None:
            return packed, 0
        binding = f"{context_id}:{chunk_key}".encode("utf-8")
        return self.codec.seal(packed, binding), 1

    def _open_body(self, context_id: str, chunk_key: str, blob: bytes, sealed: int) -> Optional[str]:
        raw = bytes(blob)
        if self.protected is not None:
            # В protected-БД незашифрованных тел быть не должно (fail-closed).
            if not sealed:
                return None
            try:
                return self.protected.open_chunk(context_id, chunk_key, raw)
            except Exception:  # noqa: BLE001 - битый/чужой конверт деградирует чанк
                return None
        if sealed:
            if self.codec is None:
                return None
            try:
                raw = self.codec.open(raw, f"{context_id}:{chunk_key}".encode("utf-8"))
            except (StoreError, KeyError, ValueError):
                return None
        # Старые строки (до сжатия) идут без gzip-магии — читаем как есть.
        if raw[:2] == b"\x1f\x8b":
            try:
                raw = gzip.decompress(raw)
            except OSError:
                return None
        try:
            return raw.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - damaged body degrades only this chunk
            return None

    def replace_context(
        self,
        context_id: str,
        *,
        chat: Dict[str, Any],
        messages: Sequence[Dict[str, Any]],
        chunks: Sequence[Dict[str, Any]],
        model: Optional[str] = None,
    ) -> bool:
        """Атомарно заменить чат в индексе (идемпотентно по ``chunk_key``).

        Возвращает False, если чат уже удалён (tombstone): гонка «воркер
        индексировал, пока пользователь удалял» не должна воскресить чат.
        """
        now = time.time()
        title_text = str(chat.get("title") or "")
        if self.protected is not None:
            # Заголовок хранится только как GRC2 (g2:...), нормализованный
            # plaintext не пишем; для поиска по заголовку — blind-токены.
            title_value = (
                self.protected.seal_title(context_id, title_text, rev=self._next_rev())
                if title_text else ""
            )
            title_norm = ""
        else:
            title_value = title_text
            title_norm = title_text.casefold()
        with self._tx() as db:
            tomb = db.execute(
                "SELECT 1 FROM deleted_contexts WHERE context_id = ?", (context_id,)
            ).fetchone()
            if tomb is not None:
                return False
            old_ids = [row["id"] for row in db.execute(
                "SELECT id FROM chunks WHERE context_id = ?", (context_id,)
            ).fetchall()]
            self._delete_fts(db, old_ids)
            db.execute("DELETE FROM chunks WHERE context_id = ?", (context_id,))
            db.execute("DELETE FROM messages WHERE context_id = ?", (context_id,))
            if self.protected is not None:
                db.execute("DELETE FROM protected_titles WHERE context_id = ?", (context_id,))
            db.execute(
                """
                INSERT INTO chats(
                    context_id, root_id, project_id, agent_key, title, title_norm,
                    updated_at, file_size, file_mtime_ns, content_sig, state,
                    indexed_at, last_error, truncated
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'indexed', ?, NULL, ?)
                ON CONFLICT(context_id) DO UPDATE SET
                    root_id = excluded.root_id,
                    project_id = excluded.project_id,
                    agent_key = excluded.agent_key,
                    title = excluded.title,
                    title_norm = excluded.title_norm,
                    updated_at = excluded.updated_at,
                    file_size = excluded.file_size,
                    file_mtime_ns = excluded.file_mtime_ns,
                    content_sig = excluded.content_sig,
                    state = 'indexed',
                    indexed_at = excluded.indexed_at,
                    last_error = NULL,
                    truncated = excluded.truncated
                """,
                (
                    context_id,
                    chat.get("root_id") or context_id,
                    chat.get("project_id"),
                    chat.get("agent_key"),
                    title_value,
                    title_norm,
                    chat.get("updated_at"),
                    chat.get("file_size"),
                    chat.get("file_mtime_ns"),
                    chat.get("content_sig"),
                    now,
                    int(bool(chat.get("truncated"))),
                ),
            )
            if self.protected is not None:
                db.execute(
                    "INSERT INTO protected_titles(context_id, tokens) VALUES (?, ?) "
                    "ON CONFLICT(context_id) DO UPDATE SET tokens = excluded.tokens",
                    (context_id, self.protected.tokens_string(title_text)),
                )
            for message in messages:
                db.execute(
                    "INSERT INTO messages(context_id, message_id, role, ord, ts, text_hash, indexed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        context_id,
                        message["message_id"],
                        message["role"],
                        int(message["ord"]),
                        message.get("timestamp"),
                        message["text_hash"],
                        now,
                    ),
                )
            for chunk in chunks:
                blob, sealed = self._seal(context_id, chunk["chunk_key"], chunk["text"])
                cursor = db.execute(
                    """
                    INSERT INTO chunks(
                        context_id, root_id, project_id, agent_key, chunk_key,
                        message_ids, anchor_message_id, role, ord, text_hash,
                        body, sealed, chars, spans, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        context_id,
                        chat.get("root_id") or context_id,
                        chat.get("project_id"),
                        chat.get("agent_key"),
                        chunk["chunk_key"],
                        chunk.get("message_ids_json") or json.dumps(chunk.get("message_ids") or []),
                        chunk.get("anchor_message_id"),
                        chunk.get("role") or "user",
                        int(chunk.get("ord") or 0),
                        chunk["text_hash"],
                        sqlite3.Binary(blob),
                        sealed,
                        int(chunk.get("chars") or len(chunk["text"])),
                        chunk.get("spans_json") or "[]",
                        chat.get("updated_at"),
                    ),
                )
                chunk_id = int(cursor.lastrowid)
                if self._fts:
                    if self.protected is not None:
                        tokens = self.protected.tokens_string(chunk["text"])
                    else:
                        tokens = index_tokens(chunk["text"])
                    db.execute(
                        "INSERT INTO chunks_fts(rowid, tokens) VALUES (?, ?)",
                        (chunk_id, tokens),
                    )
            if model:
                self.set_meta("index_model", model)
        return True

    # -- эмбеддинги ------------------------------------------------------------
    def missing_text_hashes(self, text_hashes: Iterable[str], model: str) -> Set[str]:
        hashes = list(dict.fromkeys(text_hashes))
        if not hashes:
            return set()
        found: Set[str] = set()
        with self._lock:
            for start in range(0, len(hashes), 400):
                batch = hashes[start:start + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = self._db.execute(
                    f"SELECT text_hash FROM embeddings WHERE model = ? AND text_hash IN ({placeholders})",
                    (model, *batch),
                ).fetchall()
                found.update(row["text_hash"] for row in rows)
        return set(hashes) - found

    def put_embeddings(
        self, model: str, items: Sequence[Tuple[str, int, bytes, float]]
    ) -> None:
        now = time.time()
        with self._tx() as db:
            for text_hash, dims, blob, norm in items:
                if self.protected is not None:
                    # Protected: вектор+норма только как GRC2 (StoreType.SEARCH).
                    sealed = self.protected.seal_vector(
                        text_hash, model, blob, norm, rev=self._next_rev()
                    )
                    stored_vector = sqlite3.Binary(sealed)
                    stored_norm = 0.0
                else:
                    stored_vector = sqlite3.Binary(blob)
                    stored_norm = float(norm)
                db.execute(
                    "INSERT INTO embeddings(text_hash, model, dims, vector, norm, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(text_hash, model) DO UPDATE SET "
                    "dims = excluded.dims, vector = excluded.vector, norm = excluded.norm, "
                    "created_at = excluded.created_at",
                    (text_hash, model, int(dims), stored_vector, stored_norm, now),
                )

    def has_embeddings(self, model: str) -> bool:
        """Есть ли в кэше хоть один вектор этой модели (без учёта фильтров)."""
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM embeddings WHERE model = ? LIMIT 1", (model,)
            ).fetchone()
            return row is not None

    def gc_embeddings(self, current_model: Optional[str]) -> int:
        """Удалить векторы без ссылок из chunks и векторы старых моделей."""
        with self._tx() as db:
            if current_model:
                db.execute(
                    "DELETE FROM embeddings WHERE model != ? AND model NOT IN ("
                    "SELECT COALESCE(value, '') FROM meta WHERE key = 'index_model')",
                    (current_model,),
                )
            else:
                db.execute("DELETE FROM embeddings WHERE model NOT IN (SELECT COALESCE(value, '') FROM meta WHERE key = 'index_model')")
            # NOT IN с одним подзапросом: SQLite строит временный индекс
            # по chunks.text_hash один раз. Коррелированный NOT EXISTS без
            # индекса по text_hash давал квадратичный рост при индексации.
            cursor = db.execute(
                "DELETE FROM embeddings WHERE text_hash NOT IN ("
                "SELECT text_hash FROM chunks)"
            )
            return int(cursor.rowcount or 0)

    def index_bytes(self) -> int:
        """Текущий размер файла индекса вместе с WAL/SHM."""
        size = 0
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            try:
                if candidate.exists():
                    size += candidate.stat().st_size
            except OSError:
                pass
        return size

    # -- выборки для поиска ----------------------------------------------------
    @staticmethod
    def _filters_sql(
        filters: Optional[Dict[str, Any]],
    ) -> Tuple[List[str], List[Any]]:
        clauses: List[str] = []
        args: List[Any] = []
        if not filters:
            return clauses, args
        project_ids = filters.get("project_ids")
        if project_ids is not None:
            ids = list(project_ids)
            if not ids:
                clauses.append("0")
            else:
                placeholders = ",".join("?" for _ in ids)
                clauses.append(f"ch.project_id IN ({placeholders})")
                args.extend(ids)
        agent_key = filters.get("agent_key")
        if agent_key:
            clauses.append("ch.agent_key = ?")
            args.append(agent_key)
        date_from = filters.get("date_from")
        if date_from:
            clauses.append("COALESCE(NULLIF(ch.updated_at, ''), '') >= ?")
            args.append(date_from)
        date_to = filters.get("date_to")
        if date_to:
            clauses.append("COALESCE(NULLIF(ch.updated_at, ''), '') <= ?")
            args.append(date_to)
        return clauses, args

    def search_lexical(
        self,
        match_query: str,
        *,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 50,
        role: Optional[str] = None,
        cancel: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        if not self._fts or not match_query:
            return []
        clauses, args = self._filters_sql(filters)
        if role:
            clauses.append("c.role = ?")
            args.append(role)
        where = " AND ".join(["chunks_fts MATCH ?"] + clauses)
        sql = f"""
            SELECT c.id AS chunk_id, c.context_id, c.root_id, c.project_id,
                   c.agent_key, c.anchor_message_id, c.role, c.ord, c.chars,
                   c.text_hash, c.updated_at, c.chunk_key,
                   ch.title, ch.updated_at AS chat_updated_at, ch.truncated,
                   bm25(chunks_fts) AS bm
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            JOIN chats ch ON ch.context_id = c.context_id
            WHERE {where}
            ORDER BY bm25(chunks_fts) ASC, c.updated_at DESC
            LIMIT ?
        """
        # Ошибка interrupted приходит как SearchQueryInterrupted и обрабатывается
        # сервисом как честный degraded lexical_timeout; прочие ошибки SQLite
        # поднимаются наверх (сервис уходит в catalog-fallback), а не молча
        # превращаются в пустую выдачу.
        rows = self._bounded_fetch(
            sql, (match_query, *args, int(limit)), cancel=cancel, deadline=deadline
        )
        return [dict(row) for row in rows]

    def search_lexical_like(
        self,
        terms: Sequence[str],
        *,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """LIKE-фолбэк, если FTS5 недоступен: читаем тело чанка уже после выборки."""
        if not terms:
            return []
        clauses, args = self._filters_sql(filters)
        where = " AND ".join(
            ["(" + " OR ".join("c.body LIKE ?" for _ in terms) + ")"] + clauses
        )
        sql = f"""
            SELECT c.id AS chunk_id, c.context_id, c.root_id, c.project_id,
                   c.agent_key, c.anchor_message_id, c.role, c.ord, c.chars,
                   c.text_hash, c.updated_at, c.chunk_key,
                   ch.title, ch.updated_at AS chat_updated_at, ch.truncated,
                   0.0 AS bm
            FROM chunks c
            JOIN chats ch ON ch.context_id = c.context_id
            WHERE {where}
            ORDER BY c.updated_at DESC
            LIMIT ?
        """
        like_args = [f"%{term}%" for term in terms] + args
        with self._lock:
            rows = self._db.execute(sql, (*like_args, int(limit))).fetchall()
            return [dict(row) for row in rows]

    def title_hits(
        self,
        terms: Sequence[str],
        *,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 20,
        cancel: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> List[str]:
        if not terms:
            return []
        clauses, args = self._filters_sql(filters)
        where = " AND ".join(
            ["(" + " OR ".join("ch.title_norm LIKE ?" for _ in terms) + ")"] + clauses
        )
        rows = self._bounded_fetch(
            f"SELECT ch.context_id FROM chats ch WHERE {where} "
            "ORDER BY ch.updated_at DESC LIMIT ?",
            (*[f"%{term.casefold()}%" for term in terms], *args, int(limit)),
            cancel=cancel,
            deadline=deadline,
        )
        return [row["context_id"] for row in rows]

    def title_hits_protected(
        self,
        blind_tokens: Sequence[str],
        *,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 20,
        cancel: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> List[str]:
        """Точные совпадения по заголовкам через blind-токены (protected).

        ``blind_tokens`` уже HMAC-hex; сравниваем как отдельные слова в
        строке ``tokens`` (пробелы-разделители), никакого plaintext/LIKE по
        открытому заголовку. Фильтры — только plaintext-by-design колонки.
        """
        if not blind_tokens:
            return []
        clauses, args = self._filters_sql(filters)
        or_parts = " OR ".join(
            "(' ' || pt.tokens || ' ') LIKE ?" for _ in blind_tokens
        )
        where = " AND ".join([f"({or_parts})"] + clauses)
        rows = self._bounded_fetch(
            "SELECT ch.context_id FROM protected_titles pt "
            "JOIN chats ch ON ch.context_id = pt.context_id "
            f"WHERE {where} ORDER BY ch.updated_at DESC LIMIT ?",
            (*[f"% {token} %" for token in blind_tokens], *args, int(limit)),
            cancel=cancel,
            deadline=deadline,
        )
        return [row["context_id"] for row in rows]

    def first_chunk_of_contexts(
        self,
        context_ids: Sequence[str],
        *,
        cancel: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        if not context_ids:
            return []
        placeholders = ",".join("?" for _ in context_ids)
        sql = f"""
            SELECT c.id AS chunk_id, c.context_id, c.root_id, c.project_id,
                   c.agent_key, c.anchor_message_id, c.role, c.ord, c.chars,
                   c.text_hash, c.updated_at, c.chunk_key,
                   ch.title, ch.updated_at AS chat_updated_at, ch.truncated,
                   0.0 AS bm
            FROM chunks c
            JOIN chats ch ON ch.context_id = c.context_id
            WHERE c.id IN (
                SELECT MIN(id) FROM chunks WHERE context_id IN ({placeholders}) GROUP BY context_id
            )
        """
        rows = self._bounded_fetch(
            sql, tuple(context_ids), cancel=cancel, deadline=deadline
        )
        return [dict(row) for row in rows]

    def dense_candidate_count(
        self,
        model: str,
        *,
        filters: Optional[Dict[str, Any]] = None,
        role: Optional[str] = None,
        cancel: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> int:
        """Число кандидатов dense-скана без загрузки векторов в память."""
        clauses, args = self._filters_sql(filters)
        if role:
            clauses.append("c.role = ?")
            args.append(role)
        where = " AND ".join(clauses) if clauses else "1"
        # chats нужны только фильтрам по метаданным; без них join лишний.
        chats_join = (
            " JOIN chats ch ON ch.context_id = c.context_id"
            if any("ch." in clause for clause in clauses)
            else ""
        )
        sql = f"""
            SELECT COUNT(*) AS n
            FROM chunks c
            JOIN embeddings e ON e.text_hash = c.text_hash AND e.model = ?{chats_join}
            WHERE {where}
        """
        rows = self._bounded_fetch(sql, (model, *args), cancel=cancel, deadline=deadline)
        return int(rows[0]["n"]) if rows else 0

    def dense_candidates_page(
        self,
        model: str,
        *,
        filters: Optional[Dict[str, Any]] = None,
        role: Optional[str] = None,
        after_chunk_id: int = 0,
        batch_size: int = 1024,
        cancel: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Одна ограниченная страница кандидатов dense-скана по ``c.id``.

        Память на батч — ``batch_size`` векторов (например, 1024×384×4 ≈ 1.5МБ),
        а не весь индекс. Ключевая пагинация ``c.id > ?`` не деградирует на
        OFFSET; progress_handler прерывает запрос по cancel/deadline.
        """
        clauses, args = self._filters_sql(filters)
        if role:
            clauses.append("c.role = ?")
            args.append(role)
        where = " AND ".join(["c.id > ?"] + clauses)
        # Для dense-скана нужны только id/дата/вектор: полные метаданные
        # кандидата всё равно перечитываются в _materialize по chunk_id.
        # Это заметно уменьшает число колонок и размер dict на каждом батче.
        sql = f"""
            SELECT c.id AS chunk_id, ch.updated_at AS chat_updated_at,
                   e.text_hash AS text_hash, e.vector AS vector, e.norm AS norm
            FROM chunks c
            JOIN chats ch ON ch.context_id = c.context_id
            JOIN embeddings e ON e.text_hash = c.text_hash AND e.model = ?
            WHERE {where}
            ORDER BY c.id ASC
            LIMIT ?
        """
        rows = self._bounded_fetch(
            sql,
            # Порядок параметров строго по SQL: e.model = ?, затем c.id > ?
            # и фильтры из WHERE, в конце LIMIT.
            (model, int(after_chunk_id), *args, max(1, int(batch_size))),
            cancel=cancel,
            deadline=deadline,
        )
        return self._decode_embedding_rows(rows, model)

    def _decode_embedding_rows(
        self, rows: Sequence[sqlite3.Row], model: str
    ) -> List[Dict[str, Any]]:
        """В protected-режиме расшифровать GRC2-вектор в памяти для cosine.

        На диске остаётся только шифртекст; plaintext-вектор и норма живут
        лишь в памяти процесса на время скана. Битый/чужой конверт
        пропускается (деградация только этого кандидата).
        """
        result: List[Dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            if self.protected is not None:
                try:
                    blob, norm = self.protected.open_vector(
                        str(data.get("text_hash") or ""),
                        model,
                        bytes(data["vector"]),
                    )
                except Exception:  # noqa: BLE001
                    continue
                data["vector"] = blob
                data["norm"] = norm
            result.append(data)
        return result

    def dense_candidates(
        self,
        model: str,
        *,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 50000,
        role: Optional[str] = None,
        cancel: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Чанки с векторами текущей модели + сами векторы (для точного cosine)."""
        clauses, args = self._filters_sql(filters)
        if role:
            clauses.append("c.role = ?")
            args.append(role)
        where = " AND ".join(clauses) if clauses else "1"
        sql = f"""
            SELECT c.id AS chunk_id, c.context_id, c.root_id, c.project_id,
                   c.agent_key, c.anchor_message_id, c.role, c.ord, c.chars,
                   c.text_hash, c.updated_at, c.chunk_key,
                   ch.title, ch.updated_at AS chat_updated_at, ch.truncated,
                   e.vector AS vector, e.norm AS norm, e.dims AS dims
            FROM chunks c
            JOIN chats ch ON ch.context_id = c.context_id
            JOIN embeddings e ON e.text_hash = c.text_hash AND e.model = ?
            WHERE {where}
            ORDER BY c.id ASC
            LIMIT ?
        """
        rows = self._bounded_fetch(
            sql, (model, *args, int(limit)), cancel=cancel, deadline=deadline
        )
        return self._decode_embedding_rows(rows, model)

    def chunk_details(self, chunk_ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
        if not chunk_ids:
            return {}
        placeholders = ",".join("?" for _ in chunk_ids)
        sql = f"""
            SELECT c.id AS chunk_id, c.context_id, c.root_id, c.project_id,
                   c.agent_key, c.chunk_key, c.message_ids, c.anchor_message_id,
                   c.role, c.ord, c.text_hash, c.body, c.sealed, c.chars,
                   c.spans, c.updated_at, ch.title, ch.updated_at AS chat_updated_at,
                   ch.truncated
            FROM chunks c
            JOIN chats ch ON ch.context_id = c.context_id
            WHERE c.id IN ({placeholders})
        """
        result: Dict[int, Dict[str, Any]] = {}
        with self._lock:
            rows = self._db.execute(sql, tuple(chunk_ids)).fetchall()
        for row in rows:
            data = dict(row)
            data["text"] = self._open_body(
                data["context_id"], data["chunk_key"], data["body"], int(data["sealed"] or 0)
            )
            data.pop("body", None)
            if self.protected is not None and data.get("title"):
                # Заголовок в БД — GRC2 g2:; наружу отдаём plaintext только
                # после успешной расшифровки (иначе пусто, без утечки).
                try:
                    data["title"] = self.protected.open_title(
                        str(data["context_id"]), str(data["title"])
                    )
                except Exception:  # noqa: BLE001
                    data["title"] = ""
            result[int(data["chunk_id"])] = data
        return result

    # -- статистика ------------------------------------------------------------
    def state_counts(self) -> Dict[str, int]:
        """Число чатов по состояниям индексации (pending/deferred_limit/...)."""
        with self._lock:
            if self._db is None or self._closed:
                return {}
            rows = self._db.execute(
                "SELECT state, COUNT(*) AS n FROM chats GROUP BY state"
            ).fetchall()
            return {str(row["state"] or ""): int(row["n"]) for row in rows}

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            rows = self._db.execute("SELECT COUNT(*) AS n FROM chats").fetchone()["n"]
            chunks = self._db.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()["n"]
            messages = self._db.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
            states = {
                str(row["state"] or ""): int(row["n"])
                for row in self._db.execute(
                    "SELECT state, COUNT(*) AS n FROM chats GROUP BY state"
                ).fetchall()
            }
            embeddings = self._db.execute("SELECT COUNT(*) AS n FROM embeddings").fetchone()["n"]
        pending_chats = int(states.get("pending", 0))
        error_chats = int(states.get("error", 0))
        deferred_limit = int(states.get("deferred_limit", 0))
        return {
            "rows": int(rows),
            "chunks": int(chunks),
            "messages": int(messages),
            # Совместимость: pending_jobs включает pending и error, как раньше;
            # deferred_limit раньше был скрыт и теперь виден отдельным полем.
            "pending_jobs": pending_chats + error_chats,
            "pending_chats": pending_chats,
            "deferred_limit": deferred_limit,
            "embeddings": int(embeddings),
            "index_bytes": self.index_bytes(),
            "fts": bool(self._fts),
            "protected": self.protected is not None,
        }
