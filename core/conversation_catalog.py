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

import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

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

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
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
            try:
                for statement in _FTS_SCHEMA:
                    self._db.execute(statement)
            except sqlite3.OperationalError:
                # A SQLite built without FTS5: the catalog is complete, the
                # search is a LIKE over the same text (see search).
                self._fts = False
                logger.info("FTS5 is not available; chat search reads the rows instead")
            self._migrate()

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

    @staticmethod
    def _row(values: tuple) -> Dict[str, Any]:
        """A catalog row as the manager reads it (web_chat.views' title works on it)."""
        context_id, metadata, message_count, visible_count, first_user, created_at, updated_at, size, mtime_ns = values
        first = _loads(first_user, None)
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
