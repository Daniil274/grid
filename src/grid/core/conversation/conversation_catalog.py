"""The chat catalog: one row per conversation, so listing chats is not parsing them.

A space of a few hundred chats is gigabytes if every conversation is parsed at
start. What a chat list, a title, a branch tree or a 404 check needs is small:
the chat's metadata, how many messages it holds, and the first words of its
first user message. Those live here, in ``<user_root>/chat_index.sqlite``,
beside the conversations themselves:

``chats(context_id, metadata, message_count, visible_count, first_user,
created_at, updated_at, size, mtime_ns, text)``

``size`` and ``mtime_ns`` are what the conversation's file was when the row was
taken. A start compares them with the file: a row that still matches costs no
read, a new or changed file is read once - one conversation at a time - and
indexed. Nothing is unpacked twice, and no conversation is held in memory.

``chats_fts`` is an FTS5 index over the same rows (a title and the first words
of the chat), so finding a chat by what was said in it does not need the chats
either; where the SQLite build has no FTS5 the table is left out and the search
falls back to a ``LIKE`` over the same text.

As in web_chat.trace_store, every statement runs under one lock, WAL means a
reader never waits for the writer of another row, and closing is idempotent.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import threading
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core.crypto import EnvelopeCodec, StoreType, derive_user_kek, root_fingerprint

logger = logging.getLogger("grid.core.conversation_catalog")

#: The catalog file of a space, beside its conversations.
CATALOG_NAME = "chat_index.sqlite"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS chats (
        context_id    TEXT PRIMARY KEY,
        metadata      TEXT NOT NULL DEFAULT '{}',
        message_count INTEGER NOT NULL DEFAULT 0,
        visible_count INTEGER NOT NULL DEFAULT 0,
        first_user    TEXT,
        created_at    TEXT,
        updated_at    TEXT,
        size          INTEGER,
        mtime_ns      INTEGER,
        text          TEXT NOT NULL DEFAULT ''
    );
    """,
    "CREATE INDEX IF NOT EXISTS chats_updated ON chats (updated_at);",
)

_FTS_SCHEMA = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS chats_fts USING fts5(
        context_id UNINDEXED, title, body, tokenize='unicode61'
    );
    """,
)

#: How many ids one statement may carry: well under SQLite's parameter limit.
_CHUNK = 400

#: The layout this build writes. Version 2 stopped counting a project's
#: automatic notes seed as a message and kept it out of a chat's first words and
#: search text; a row written before that still describes such a chat with the
#: seed in it, so the version is what makes the catalog re-read it once (see
#: ContextCatalog._migrate). 0 is a catalog no versioned build has opened.
CATALOG_VERSION = 2

_COLUMNS = (
    "context_id", "metadata", "message_count", "visible_count", "first_user",
    "created_at", "updated_at", "size", "mtime_ns", "text",
)

_BLIND_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS chats_blind (
        context_id TEXT NOT NULL,
        token      TEXT NOT NULL,
        PRIMARY KEY (context_id, token)
    );
    """,
    "CREATE INDEX IF NOT EXISTS chats_blind_token ON chats_blind (token);",
)

_META_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS catalog_meta ("
    "key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)

#: Префикс маркера GRC2-текста: отличает шифртекст от legacy-plaintext.
_GRC2_PREFIX = "g2:"


def _normalized_tokens(text: str) -> set[str]:
    """Токены точного blind-index: NFKC, casefold, только словесные символы."""
    normalized = unicodedata.normalize("NFKC", text or "").casefold()
    return set(re.findall(r"\w+", normalized))


def _blind_token(key: bytes, token: str) -> str:
    """Детерминированный HMAC-токен слова (без plaintext и без префиксов)."""
    return hmac.new(key, token.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _derive_blind_key(codec: EnvelopeCodec) -> bytes:
    """Ключ blind-index из ROOT через per-user KEK (домен catalog)."""
    root = codec.keyring.provider.root_key
    base = derive_user_kek(root, codec.user_id)
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None,
        info=b"grid:catalog-blind-v1",
    ).derive(base)


def catalog_path(conversation_directory: Path) -> Path:
    """Where the catalog of a space whose conversations live in *directory* is.

    The conversations of a space are ``<user_root>/conversations``; the catalog
    is ``<user_root>/chat_index.sqlite`` - beside them, never among them, so the
    store's own listing never sees it.
    """
    return Path(conversation_directory).parent / CATALOG_NAME


def _loads(value: Optional[str], default: Any) -> Any:
    """A JSON column; a damaged one reads as *default* rather than failing a list."""
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


class ContextCatalog:
    """The rows of every conversation of one space, by key."""

    def __init__(self, path: Path, *, codec: Optional[EnvelopeCodec] = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # opt-in защищённый режим: без codec поведение каталога прежнее
        # (legacy plaintext), с codec — GRC2 и exact blind-index.
        self.codec = codec
        self._protected = codec is not None
        self._blind_key_cache: Optional[bytes] = None
        self._lock = threading.RLock()
        self._closed = False
        self._fts = True
        self._db = sqlite3.connect(
            str(self.path), check_same_thread=False, isolation_level=None, timeout=10.0
        )
        with self._lock:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
            self._db.execute("PRAGMA busy_timeout = 5000")
            for statement in _SCHEMA:
                self._db.execute(statement)
            # Ревизия строки нужна для монотонного rev при перезаписи GRC2.
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(chats)").fetchall()}
            if "rev" not in columns:
                self._db.execute("ALTER TABLE chats ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
            try:
                for statement in _FTS_SCHEMA:
                    self._db.execute(statement)
            except sqlite3.OperationalError:
                # A SQLite built without FTS5: the catalog is complete, the
                # search is a LIKE over the same text (see search).
                self._fts = False
                logger.info("FTS5 is not available; chat search reads the rows instead")
            if self._protected:
                # В защищённом режиме FTS по plaintext не ведётся: только
                # отдельный exact blind-index. Старый plaintext-FTS чистим.
                for statement in _BLIND_SCHEMA:
                    self._db.execute(statement)
                for statement in _META_SCHEMA:
                    self._db.execute(statement)
                if self._fts:
                    self._db.execute("DELETE FROM chats_fts")
            self._migrate()
            if self._protected:
                # ROOT мог быть ротирован: blind-токены привязаны к ROOT,
                # поэтому при смене отпечатка индекс перестраивается из
                # расшифрованных metadata/first_user (без plaintext на диск).
                self._sync_blind_key()

    def _blind_fingerprint(self) -> str:
        """Отпечаток активного ROOT, которым выведен blind-ключ."""
        assert self.codec is not None
        return root_fingerprint(self.codec.keyring.provider.root_key).hex()

    def _meta_value(self, key: str) -> Optional[str]:
        found = self._db.execute(
            "SELECT value FROM catalog_meta WHERE key = ?", (key,)
        ).fetchone()
        return found[0] if found else None

    def _set_meta_value(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO catalog_meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _sync_blind_key(self) -> None:
        """Перестроить chats_blind, если сменился ROOT (ротация ключа)."""
        assert self.codec is not None
        stored = self._meta_value("blind_key_fp")
        rows_count = self._db.execute("SELECT COUNT(*) FROM chats").fetchone()[0] or 0
        if stored is None and not rows_count:
            # Пустой каталог без ROOT открывается (fail-closed случится на
            # первой записи/чтении); отпечаток закрепится при первой записи.
            return
        current = self._blind_fingerprint()
        if stored == current:
            return
        with self._lock:
            if self._meta_value("blind_key_fp") == current:
                return
            rows = self._db.execute(
                "SELECT context_id, metadata, first_user FROM chats"
            ).fetchall()
            key = self._blind_key()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("DELETE FROM chats_blind")
                for context_id, metadata, first_user in rows:
                    meta_raw = self._decode_text(
                        metadata, context_id=context_id, field="metadata"
                    )
                    first_raw = self._decode_text(
                        first_user, context_id=context_id, field="first_user"
                    )
                    text = _search_text(_loads(meta_raw, {}), _loads(first_raw, None))
                    for token in sorted(_normalized_tokens(text)):
                        self._db.execute(
                            "INSERT OR IGNORE INTO chats_blind (context_id, token)"
                            " VALUES (?, ?)",
                            (context_id, _blind_token(key, token)),
                        )
                self._set_meta_value("blind_key_fp", current)
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        if stored is not None:
            logger.info(
                "Chat catalog %s: ROOT rotated, blind index rebuilt (%d rows)",
                self.path, len(rows),
            )

    def legacy_plaintext_count(self) -> int:
        """Сколько строк каталога ещё legacy-plaintext (для required-guard)."""
        with self._lock:
            if self._closed or not self._protected:
                return 0
            found = self._db.execute(
                "SELECT COUNT(*) FROM chats WHERE metadata NOT LIKE 'g2:%'"
                " OR (first_user IS NOT NULL AND first_user NOT LIKE 'g2:%')"
            ).fetchone()
        return int(found[0] or 0) if found else 0

    def _blind_key(self) -> bytes:
        """Ленивый ключ blind-index; без ROOT — fail-closed."""
        if self._blind_key_cache is None:
            assert self.codec is not None
            self._blind_key_cache = _derive_blind_key(self.codec)
        return self._blind_key_cache

    def _decode_text(self, value: Optional[str], *, context_id: str, field: str) -> Optional[str]:
        """Расшифровать поле строки; legacy-plaintext читается явно."""
        if value is None or not self._protected:
            return value
        if isinstance(value, str) and value.startswith(_GRC2_PREFIX):
            assert self.codec is not None
            raw = self.codec.open_text(
                value, store_type=StoreType.CATALOG, scope_id=context_id,
                record_id=None, field=field,
            )
            return raw.decode("utf-8")
        # Явный путь чтения legacy: строка записана до включения codec.
        return value

    def _migrate(self) -> None:
        """Clear what an older build indexed, once, before anything reads a row.

        Only the catalog is touched - it is a derived index, never a chat. Every
        stamp is cleared and the FTS index emptied, so the manager's first
        load sees no row as up to date, reads each conversation once and writes
        the row again (``_load_from_store`` compares ``size``/``mtime_ns``).
        Opening the catalog again finds the version current and does nothing.
        """
        with self._lock:
            found = self._db.execute("PRAGMA user_version").fetchone()
            version = int(found[0] or 0) if found else 0
            if version >= CATALOG_VERSION:
                return
            self._db.execute("BEGIN IMMEDIATE")
            try:
                # Another opener may have migrated while we waited for the lock.
                found = self._db.execute("PRAGMA user_version").fetchone()
                if found and int(found[0]) >= CATALOG_VERSION:
                    self._db.execute("COMMIT")
                    return
                cleared = self._db.execute("UPDATE chats SET size = NULL, mtime_ns = NULL").rowcount
                if self._fts:
                    self._db.execute("DELETE FROM chats_fts")
                self._db.execute(f"PRAGMA user_version = {int(CATALOG_VERSION)}")
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            if cleared:
                logger.info(
                    "Chat catalog %s brought to version %s: %d rows are re-read once",
                    self.path, CATALOG_VERSION, cleared,
                )

    def close(self) -> None:
        """Stop taking writes and close the file. Idempotent (core.context.close)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._db.close()
            except sqlite3.Error:
                logger.exception("Could not close the chat catalog at %s", self.path)

    # -- reading ---------------------------------------------------------------
    def rows(self) -> Dict[str, Dict[str, Any]]:
        """Every row, by conversation id; nothing is parsed but the JSON columns."""
        with self._lock:
            if self._closed:
                return {}
            found = self._db.execute(
                "SELECT context_id, metadata, message_count, visible_count, first_user,"
                " created_at, updated_at, size, mtime_ns FROM chats"
            ).fetchall()
        return {row[0]: self._row(row) for row in found}

    def count(self) -> int:
        """How many conversations the catalog holds; counted, not parsed."""
        with self._lock:
            if self._closed:
                return 0
            found = self._db.execute("SELECT COUNT(*) FROM chats").fetchone()
        return int(found[0] or 0) if found else 0

    def row(self, context_id: str) -> Optional[Dict[str, Any]]:
        """One row, or None when the catalog does not hold that conversation."""
        with self._lock:
            if self._closed:
                return None
            found = self._db.execute(
                "SELECT context_id, metadata, message_count, visible_count, first_user,"
                " created_at, updated_at, size, mtime_ns FROM chats WHERE context_id = ?",
                (context_id,),
            ).fetchone()
        return self._row(found) if found is not None else None

    def _row(self, values: tuple) -> Dict[str, Any]:
        """A catalog row as the manager reads it (web_chat.views' title works on it)."""
        context_id, metadata, message_count, visible_count, first_user, created_at, updated_at, size, mtime_ns = values
        metadata = self._decode_text(metadata, context_id=context_id, field="metadata")
        first = _loads(
            self._decode_text(first_user, context_id=context_id, field="first_user"),
            None,
        )
        return {
            "id": context_id,
            "context_id": context_id,
            "metadata": _loads(metadata, {}),
            "message_count": int(message_count or 0),
            "visible_count": int(visible_count or 0),
            "messages": [first] if isinstance(first, dict) else [],
            "created_at": created_at,
            "updated_at": updated_at,
            "size": size,
            "mtime_ns": mtime_ns,
        }

    def unstamped(self) -> List[str]:
        """The conversations indexed here whose file has not been measured yet."""
        with self._lock:
            if self._closed:
                return []
            found = self._db.execute(
                "SELECT context_id FROM chats WHERE size IS NULL OR mtime_ns IS NULL"
            ).fetchall()
        return [row[0] for row in found]

    def search(self, query: str, limit: int = 50) -> List[str]:
        """Ids of the chats whose title or first words hold *query*, newest first."""
        terms = (query or "").strip()
        if not terms:
            return []
        with self._lock:
            if self._closed:
                return []
            if self._protected:
                return self._search_protected(terms, limit)
            if self._fts:
                try:
                    found = self._db.execute(
                        "SELECT chats.context_id FROM chats_fts"
                        " JOIN chats ON chats.context_id = chats_fts.context_id"
                        " WHERE chats_fts MATCH ? ORDER BY chats.updated_at DESC LIMIT ?",
                        (_fts_query(terms), limit),
                    ).fetchall()
                    return [row[0] for row in found]
                except sqlite3.OperationalError:
                    # A query FTS5 cannot parse (punctuation only, say): no
                    # chat matches it rather than no search working at all.
                    return []
            found = self._db.execute(
                "SELECT context_id FROM chats WHERE text LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (f"%{terms}%", limit),
            ).fetchall()
        return [row[0] for row in found]

    def _search_protected(self, terms: str, limit: int) -> List[str]:
        """Поиск в защищённом режиме: exact blind-index + явный legacy-fallback.

        Новые строки имеют пустой plaintext ``text``, поэтому LIKE-fallback
        касается только строк, записанных до включения codec.
        """
        tokens = sorted(_normalized_tokens(terms))
        if not tokens:
            return []
        key = self._blind_key()
        blind_tokens = [_blind_token(key, token) for token in tokens]
        marks = ",".join("?" for _ in blind_tokens)
        found = self._db.execute(
            "SELECT c.context_id FROM chats c WHERE c.context_id IN ("
            " SELECT context_id FROM chats_blind WHERE token IN (" + marks + ")"
            " GROUP BY context_id HAVING COUNT(DISTINCT token) = ?"
            ") ORDER BY c.updated_at DESC LIMIT ?",
            (*blind_tokens, len(blind_tokens), limit),
        ).fetchall()
        ids = [row[0] for row in found]
        if len(ids) < limit:
            legacy = self._db.execute(
                "SELECT context_id FROM chats WHERE text != '' AND metadata NOT LIKE 'g2:%'"
                " AND text LIKE ? ORDER BY updated_at DESC LIMIT ?",
                (f"%{terms}%", limit),
            ).fetchall()
            for row in legacy:
                if row[0] not in ids:
                    ids.append(row[0])
        return ids[:limit]

    # -- writing ---------------------------------------------------------------
    def put(self, record: Dict[str, Any]) -> None:
        """Index one conversation; a row already there is replaced."""
        self.put_many([record])

    def put_many(self, records: Iterable[Dict[str, Any]]) -> None:
        """Index a batch of conversations in one transaction."""
        rows = [self._record(row) for row in records]
        if not rows:
            return
        with self._lock:
            if self._closed:
                return
            try:
                self._db.execute("BEGIN IMMEDIATE")
                for row in rows:
                    self._write_row(row)
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def delete(self, context_id: str) -> None:
        """Forget one conversation."""
        self.delete_many([context_id])

    def delete_many(self, context_ids: Iterable[str]) -> None:
        """Forget a batch of conversations in one transaction."""
        ids = [context_id for context_id in context_ids if isinstance(context_id, str) and context_id]
        if not ids:
            return
        with self._lock:
            if self._closed:
                return
            try:
                self._db.execute("BEGIN IMMEDIATE")
                for start in range(0, len(ids), _CHUNK):
                    chunk = ids[start:start + _CHUNK]
                    marks = ",".join("?" for _ in chunk)
                    self._db.execute(f"DELETE FROM chats WHERE context_id IN ({marks})", chunk)
                    if self._fts:
                        self._db.execute(f"DELETE FROM chats_fts WHERE context_id IN ({marks})", chunk)
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def stamp(self, context_id: str, size: int, mtime_ns: int) -> None:
        """Record the file a row was indexed from, so the next start reads none."""
        with self._lock:
            if self._closed:
                return
            self._db.execute(
                "UPDATE chats SET size = ?, mtime_ns = ? WHERE context_id = ?",
                (int(size), int(mtime_ns), context_id),
            )

    # -- the row of one conversation ------------------------------------------
    @staticmethod
    def _record(record: Dict[str, Any]) -> Dict[str, Any]:
        """A record as the columns hold it (JSON where the shape is structured)."""
        metadata = record.get("metadata")
        first = record.get("first_user") if "first_user" in record else (record.get("messages") or [None])[0]
        return {
            "context_id": record["context_id"],
            "metadata": metadata if isinstance(metadata, str) else json.dumps(metadata or {}, ensure_ascii=False, default=str),
            "message_count": int(record.get("message_count") or 0),
            "visible_count": int(record.get("visible_count") or 0),
            "first_user": first if first is None or isinstance(first, str) else json.dumps(first, ensure_ascii=False, default=str),
            "created_at": record.get("created_at"),
            "updated_at": record.get("updated_at"),
            "size": record.get("size"),
            "mtime_ns": record.get("mtime_ns"),
            "text": record.get("text") if "text" in record else _search_text(metadata if not isinstance(metadata, str) else _loads(metadata, {}), first),
        }

    def _write_row(self, row: Dict[str, Any]) -> None:
        """Upsert one row and its search entry; the caller holds the lock."""
        if self._protected:
            self._write_protected_row(row)
            return
        self._db.execute(
            "INSERT INTO chats (context_id, metadata, message_count, visible_count, first_user,"
            " created_at, updated_at, size, mtime_ns, text)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(context_id) DO UPDATE SET"
            " metadata = excluded.metadata, message_count = excluded.message_count,"
            " visible_count = excluded.visible_count, first_user = excluded.first_user,"
            " created_at = excluded.created_at, updated_at = excluded.updated_at,"
            " size = excluded.size, mtime_ns = excluded.mtime_ns, text = excluded.text",
            tuple(row[column] for column in _COLUMNS),
        )
        if not self._fts:
            return
        self._db.execute("DELETE FROM chats_fts WHERE context_id = ?", (row["context_id"],))
        metadata = _loads(row["metadata"], {})
        self._db.execute(
            "INSERT INTO chats_fts (context_id, title, body) VALUES (?, ?, ?)",
            (row["context_id"], str(metadata.get("title") or ""), row["text"]),
        )

    def _write_protected_row(self, row: Dict[str, Any]) -> None:
        """Зашифровать чувствительные поля GRC2 и обновить blind-index."""
        assert self.codec is not None
        context_id = row["context_id"]
        previous = self._db.execute(
            "SELECT COALESCE(rev, 0) FROM chats WHERE context_id = ?", (context_id,)
        ).fetchone()
        rev = (int(previous[0]) if previous else 0) + 1
        metadata_cipher = self.codec.seal_text(
            store_type=StoreType.CATALOG, scope_id=context_id, record_id=None,
            field="metadata", plaintext=str(row["metadata"]).encode("utf-8"), rev=rev,
        )
        first_raw = row["first_user"]
        first_cipher = None
        if first_raw is not None:
            first_cipher = self.codec.seal_text(
                store_type=StoreType.CATALOG, scope_id=context_id, record_id=None,
                field="first_user", plaintext=str(first_raw).encode("utf-8"), rev=rev,
            )
        # В открытом виде остаются только служебные поля строки; text пустой.
        self._db.execute(
            "INSERT INTO chats (context_id, metadata, message_count, visible_count, first_user,"
            " created_at, updated_at, size, mtime_ns, text, rev)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)"
            " ON CONFLICT(context_id) DO UPDATE SET"
            " metadata = excluded.metadata, message_count = excluded.message_count,"
            " visible_count = excluded.visible_count, first_user = excluded.first_user,"
            " created_at = excluded.created_at, updated_at = excluded.updated_at,"
            " size = excluded.size, mtime_ns = excluded.mtime_ns, text = '', rev = excluded.rev",
            (
                context_id, metadata_cipher, row["message_count"], row["visible_count"],
                first_cipher, row["created_at"], row["updated_at"], row["size"],
                row["mtime_ns"], rev,
            ),
        )
        # Exact blind-index по словам title/workspace/project_id/first_user.
        self._db.execute("DELETE FROM chats_blind WHERE context_id = ?", (context_id,))
        key = self._blind_key()
        for token in sorted(_normalized_tokens(row.get("text") or "")):
            self._db.execute(
                "INSERT OR IGNORE INTO chats_blind (context_id, token) VALUES (?, ?)",
                (context_id, _blind_token(key, token)),
            )
        # Отпечаток ROOT, которым выведен blind-ключ: при ротации он
        # изменится и следующий старт перестроит chats_blind.
        if self._meta_value("blind_key_fp") is None:
            self._set_meta_value("blind_key_fp", self._blind_fingerprint())
        if self._fts:
            # Plaintext-FTS в защищённом режиме не хранит новых строк.
            self._db.execute("DELETE FROM chats_fts WHERE context_id = ?", (context_id,))


def _search_text(metadata: Any, first_user: Any) -> str:
    """What the search index keeps of a chat: its title, its first words, where it works."""
    metadata = metadata if isinstance(metadata, dict) else {}
    parts = [
        str(metadata.get("title") or ""),
        str(metadata.get("workspace") or ""),
        str(metadata.get("project_id") or ""),
    ]
    if isinstance(first_user, dict):
        parts.append(str(first_user.get("content") or ""))
    elif isinstance(first_user, str):
        parts.append(first_user)
    return "\n".join(part for part in parts if part)


def _fts_query(terms: str) -> str:
    """*terms* as an FTS5 phrase query: every word, prefix-matched, quoted.

    A user types what they remember of a chat; the words are quoted so no
    punctuation of theirs can be read as FTS5 syntax, and each is a prefix so a
    half-typed word still finds the chat.
    """
    words = [word.replace('"', '""') for word in terms.split() if word]
    if not words:
        return '""'
    return " ".join('"' + word + '"*' for word in words)
