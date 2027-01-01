"""
Session Manager for agent sessions.

Manages SQLite sessions for agents, providing session isolation
per system/agent/context pair when a system namespace is supplied.

Two things are added to the SDK's session here:

- :class:`FileSQLiteSession` keeps one connection per session, not one per
  thread, and can be measured without being loaded: how many items it holds,
  how many tokens they take, which rows are newer than a row id
  (:class:`SessionMark`). The factory's turn loop asks those questions on every
  step; reading a whole session to answer them made a long run cost O(N) per
  step.
- :class:`SessionManager` keeps at most ``max_cached`` sessions open and closes
  the least recently used of them, so a server whose users open many chats does
  not hold a file handle and a page cache per agent and chat for its whole life.
"""

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from agents import SQLiteSession

from core.conversation.context_budget import item_tokens
from core.crypto import EnvelopeCodec, StoreType

logger = logging.getLogger("grid.session_manager")

#: How many sessions one manager keeps open; the rest are closed (the history stays on disk).
MAX_CACHED_SESSIONS = 32

#: Текстовый префикс конверта GRC2; строки без него — legacy JSON.
_ENC_PREFIX = "g2:"
#: Поле конверта для message_data (входит в AAD).
_CRYPTO_FIELD = "message"


def agent_session_id(agent_key: str, context_id: str, namespace: Optional[str] = None) -> str:
    """The SDK session id of one agent, system and conversation.

    An empty namespace keeps existing single-system session IDs readable.
    """
    if namespace:
        system_id = hashlib.sha256(namespace.encode("utf-8")).hexdigest()[:16]
        return f"system_{system_id}_agent_{agent_key}_{context_id}"
    return f"agent_{agent_key}_{context_id}"


def _json_item(message_data: Any) -> Optional[dict]:
    """One stored row as an item; None for a row that is not JSON (the SDK skips those)."""
    try:
        item = json.loads(message_data)
    except (json.JSONDecodeError, TypeError):
        return None
    return item if isinstance(item, dict) else None


def _row_tokens(message_data: Any) -> int:
    """The tokens one stored row adds to a request, as request_tokens counts it."""
    item = _json_item(message_data)
    return item_tokens(item) if item is not None else 0


class FileSQLiteSession(SQLiteSession):
    """A file-backed SDK session with one serialized connection and SQL cursors.

    The SDK opens one connection per thread - every ``asyncio.to_thread``
    worker that touches the session gets its own - and its close() reaches only
    the caller's. A session touched by the tool threads held thirty-odd file
    handles, as many page caches and as many allocator arenas; on Windows the
    file could not be deleted at all while they lived. This session opens one
    connection, serialized by :attr:`_db_lock`, and one close() releases it.

    Beside the SDK's API it measures the session with a query instead of a
    load: :meth:`count_items`, :meth:`token_estimate_and_count`,
    :meth:`max_row_id`, :meth:`items_since`, :meth:`items_slice` and
    :meth:`copy_prefix_to` (each with an ``a``-prefixed async wrapper that runs
    it off the event loop). ``token_estimate_and_count`` is exactly
    ``core.context_budget.request_tokens`` of the session's items - it counts
    the rows appended since the last count and keeps the sum of the rest, so it
    never drifts from a full read.
    """

    #: What every connection of this session is opened with. ``cache_size=-512``
    #: is half a megabyte of page cache per session rather than the SDK's two,
    #: and ``mmap_size=0`` keeps a shared file from being mapped again by every
    #: session that reads it.
    PRAGMAS = (
        "PRAGMA journal_mode=WAL",
        "PRAGMA synchronous=NORMAL",
        "PRAGMA busy_timeout=5000",
        "PRAGMA cache_size=-512",
        "PRAGMA mmap_size=0",
    )

    def __init__(
        self,
        session_id: str,
        db_path: str,
        *,
        codec: Optional[EnvelopeCodec] = None,
        scope_id: Optional[str] = None,
    ) -> None:
        #: Opt-in кодек GRC2; при None поведение полностью прежнее (plaintext).
        self._codec = codec
        #: Привязка к контексту/сессии в AAD (scope_id конверта).
        self._crypto_scope_id = scope_id or session_id
        #: Serializes everything this session does with the file: one connection,
        #: many threads (asyncio.to_thread workers, tool threads).
        self._db_lock = threading.RLock()
        self._connection: Optional[sqlite3.Connection] = None
        #: ``(rows, newest row id, tokens)`` as last counted (token_estimate_and_count).
        self._tokens_cache: Optional[Tuple[int, int, int]] = None
        super().__init__(session_id=session_id, db_path=db_path)

    # -- opt-in GRC2 (шифрование message_data на диске) -----------------------

    def _record_id(self, row_id: int, session_id: Optional[str] = None) -> str:
        """record_id строки: сессия + id строки (уникален в scope)."""
        return f"{session_id or self.session_id}:{int(row_id)}"

    def _seal_item(
        self,
        row_id: int,
        item: Any,
        *,
        session_id: Optional[str] = None,
        scope_id: Optional[str] = None,
    ) -> str:
        """Зашифровать один элемент в ``g2:``-строку (rev=1, строка неизменяема)."""
        plaintext = json.dumps(item).encode("utf-8")
        return self._codec.seal_text(
            store_type=StoreType.SESSIONS,
            scope_id=scope_id or self._crypto_scope_id,
            record_id=self._record_id(row_id, session_id),
            field=_CRYPTO_FIELD,
            plaintext=plaintext,
            rev=1,
        )

    def _decode_row(self, row_id: int, message_data: Any) -> Optional[dict]:
        """Расшифровать строку GRC2 или прочитать legacy JSON; None при отказе."""
        text = message_data
        encrypted = isinstance(text, str) and text.startswith(_ENC_PREFIX)
        if encrypted:
            if self._codec is None:
                # Fail-closed: без кодека шифртекст не превращается в plaintext.
                logger.error(
                    "Encrypted session row %s/%s requires a codec", self.session_id, row_id
                )
                return None
            try:
                raw = self._codec.open_text(
                    text,
                    store_type=StoreType.SESSIONS,
                    scope_id=self._crypto_scope_id,
                    record_id=self._record_id(row_id),
                    field=_CRYPTO_FIELD,
                )
                text = raw.decode("utf-8")
            except Exception:  # noqa: BLE001 - повреждённая строка не ломает сессию
                logger.exception("Unreadable session row %s/%s", self.session_id, row_id)
                return None
        return _json_item(text)

    # -- the connection --------------------------------------------------------

    def _get_connection(self) -> sqlite3.Connection:
        """The session's one connection, opened on first use by any thread."""
        if self._is_memory_db:
            return super()._get_connection()
        with self._db_lock:
            if self._connection is None:
                connection = sqlite3.connect(
                    str(self.db_path), timeout=5.0, check_same_thread=False
                )
                try:
                    for pragma in self.PRAGMAS:
                        connection.execute(pragma)
                except sqlite3.Error:
                    connection.close()
                    raise
                self._connection = connection
            return self._connection

    def close(self) -> None:
        """Close the connection; the session's next use opens a new one.

        The history is the file's, so a closed session is not lost: it is only
        no longer holding a handle (a manager that let it go, web_chat.spaces'
        upkeep, or the process shutting down).
        """
        if self._is_memory_db:
            super().close()
            return
        with self._db_lock:
            connection, self._connection = self._connection, None
            self._tokens_cache = None
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:  # already closed by someone: nothing to release
                logger.debug("Closing the session of %s failed", self.session_id, exc_info=True)

    # -- the SDK's API, over that one connection -------------------------------

    async def get_items(self, limit: Optional[int] = None) -> list:
        """The session's items, oldest first; the newest *limit* of them."""
        return await asyncio.to_thread(self._get_items, limit)

    def _get_items(self, limit: Optional[int] = None) -> list:
        with self._db_lock:
            connection = self._get_connection()
            if limit is None:
                rows = connection.execute(
                    f"SELECT id, message_data FROM {self.messages_table}"
                    " WHERE session_id = ? ORDER BY id ASC",
                    (self.session_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    f"SELECT id, message_data FROM {self.messages_table}"
                    " WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                    (self.session_id, int(limit)),
                ).fetchall()
                rows.reverse()
        return [
            item
            for row_id, message_data in rows
            if (item := self._decode_row(row_id, message_data)) is not None
        ]

    async def add_items(self, items: list) -> None:
        """Append *items* to the session."""
        if not items:
            return
        await asyncio.to_thread(self._add_items, items)

    def _add_items(self, items: list) -> None:
        # Для кэша токенов всегда держим plaintext JSON в памяти (не на диске).
        plaintext_payload = [(self.session_id, json.dumps(item)) for item in items]
        with self._db_lock:
            connection = self._get_connection()
            with connection:
                connection.execute(
                    f"INSERT OR IGNORE INTO {self.sessions_table} (session_id) VALUES (?)",
                    (self.session_id,),
                )
                if self._codec is None:
                    connection.executemany(
                        f"INSERT INTO {self.messages_table} (session_id, message_data)"
                        " VALUES (?, ?)",
                        plaintext_payload,
                    )
                else:
                    # Сначала пустая заглушка (без plaintext!), затем шифртекст с
                    # record_id, выведенным из полученного id строки.
                    for item in items:
                        cursor = connection.execute(
                            f"INSERT INTO {self.messages_table} (session_id, message_data)"
                            " VALUES (?, ?)",
                            (self.session_id, ""),
                        )
                        row_id = cursor.lastrowid
                        connection.execute(
                            f"UPDATE {self.messages_table} SET message_data = ? WHERE id = ?",
                            (self._seal_item(row_id, item), row_id),
                        )
                connection.execute(
                    f"UPDATE {self.sessions_table} SET updated_at = CURRENT_TIMESTAMP"
                    " WHERE session_id = ?",
                    (self.session_id,),
                )
            self._note_appended(plaintext_payload)

    def _note_appended(self, payload: list) -> None:
        """Keep the token count going from what was just written, not from a re-read."""
        cached = self._tokens_cache
        if cached is None:
            return
        rows, newest = self._stats()
        if rows != cached[0] + len(payload):
            # Something else wrote to this session too: count it whole next time.
            self._tokens_cache = None
            return
        tokens = cached[2] + sum(_row_tokens(message_data) for _, message_data in payload)
        self._tokens_cache = (rows, newest, tokens)

    async def pop_item(self) -> Optional[dict]:
        """Remove and return the newest item, or None when the session is empty."""
        return await asyncio.to_thread(self._pop_item)

    def _pop_item(self) -> Optional[dict]:
        with self._db_lock:
            connection = self._get_connection()
            with connection:
                row = connection.execute(
                    f"DELETE FROM {self.messages_table} WHERE id = ("
                    f"SELECT id FROM {self.messages_table} WHERE session_id = ?"
                    " ORDER BY id DESC LIMIT 1) RETURNING id, message_data",
                    (self.session_id,),
                ).fetchone()
            self._tokens_cache = None
        return self._decode_row(row[0], row[1]) if row else None

    async def clear_session(self) -> None:
        """Delete every item of the session."""
        await asyncio.to_thread(self._clear_session)

    def _clear_session(self) -> None:
        with self._db_lock:
            connection = self._get_connection()
            with connection:
                connection.execute(
                    f"DELETE FROM {self.messages_table} WHERE session_id = ?", (self.session_id,)
                )
                connection.execute(
                    f"DELETE FROM {self.sessions_table} WHERE session_id = ?", (self.session_id,)
                )
            self._tokens_cache = (0, 0, 0)

    # -- measuring without loading ---------------------------------------------

    def _stats(self) -> Tuple[int, int]:
        """``(rows, newest row id)`` of the session: one lookup in its own index."""
        row = self._get_connection().execute(
            f"SELECT COUNT(*), COALESCE(MAX(id), 0) FROM {self.messages_table}"
            " WHERE session_id = ?",
            (self.session_id,),
        ).fetchone()
        return int(row[0]), int(row[1])

    def count_items(self) -> int:
        """How many rows the session holds; counted, never loaded.

        This is the row count, which the fast reads take as the position of a
        session mark: a row our writer stored is always an item (a row that is
        not JSON is skipped by the readers and by the token count).
        """
        with self._db_lock:
            return self._stats()[0]

    def max_row_id(self) -> int:
        """The id of the newest row of the session; 0 when it is empty."""
        with self._db_lock:
            return self._stats()[1]

    def token_estimate_and_count(self) -> Tuple[int, int]:
        """``(tokens, rows)`` of the session - exactly what a full read would count.

        Each row contributes ``core.context_budget.item_tokens`` of its parsed
        JSON, as ``request_tokens`` counts the items of a full read. The sum is
        kept between calls: the rows appended since the last count are parsed,
        the rest is not read again. A delete or a rewrite of the session (by
        this connection or another) changes the count or the newest row id, and
        the session is counted whole once more.
        """
        with self._db_lock:
            rows, newest = self._stats()
            cached = self._tokens_cache
            if cached is not None and cached[0] == rows and cached[1] == newest:
                return cached[2], rows
            tokens = 0
            cursor = self._get_connection().execute(
                f"SELECT id, message_data FROM {self.messages_table}"
                " WHERE session_id = ? ORDER BY id ASC",
                (self.session_id,),
            )
            for row_id, message_data in cursor:
                item = self._decode_row(row_id, message_data)
                if item is not None:
                    tokens += item_tokens(item)
            self._tokens_cache = (rows, newest, tokens)
            return tokens, rows

    def rows_since(self, after_id: int) -> List[Tuple[int, dict]]:
        """``(row id, item)`` of the rows newer than *after_id*, oldest first."""
        with self._db_lock:
            rows = self._get_connection().execute(
                f"SELECT id, message_data FROM {self.messages_table}"
                " WHERE session_id = ? AND id > ? ORDER BY id ASC",
                (self.session_id, int(after_id or 0)),
            ).fetchall()
        found: List[Tuple[int, dict]] = []
        for row_id, message_data in rows:
            item = self._decode_row(row_id, message_data)
            if item is not None:
                found.append((int(row_id), item))
        return found

    def items_since(self, after_id: int) -> list:
        """The items newer than *after_id*, oldest first."""
        return [item for _, item in self.rows_since(after_id)]

    def mark_since(self, after_id: int) -> Tuple[int, List[Tuple[int, dict]]]:
        """``(rows now, the rows newer than after_id)`` - one consistent look."""
        with self._db_lock:
            rows = self._stats()[0]
            return rows, self.rows_since(after_id)

    def items_slice(self, start: int, stop: Optional[int] = None) -> list:
        """The items at ``[start, stop)`` by position, oldest first.

        *stop* None reads to the end; a *start* past the end reads nothing.
        """
        start = max(0, int(start))
        limit = -1 if stop is None else max(0, int(stop) - start)
        with self._db_lock:
            rows = self._get_connection().execute(
                f"SELECT id, message_data FROM {self.messages_table}"
                " WHERE session_id = ? ORDER BY id ASC LIMIT ? OFFSET ?",
                (self.session_id, limit, start),
            ).fetchall()
        return [
            item
            for row_id, message_data in rows
            if (item := self._decode_row(row_id, message_data)) is not None
        ]

    def copy_prefix_to(
        self,
        target_session_id: str,
        count: int,
        *,
        target_scope_id: Optional[str] = None,
    ) -> int:
        """Make *target_session_id* hold this session's first *count* items.

        A conversation's fork (core.factory.sessions) copies a session's prefix
        into the branch's session; both live in this file, so SQLite copies the
        rows without them passing through Python: ``DELETE`` then
        ``INSERT .. SELECT`` in one transaction, so a failed copy leaves the
        target as it was. Returns the rows the target holds afterwards.
        """
        target = str(target_session_id)
        if target == self.session_id:
            raise ValueError("A session cannot copy its prefix onto itself")
        count = max(0, int(count))
        target_scope = target_scope_id or target
        with self._db_lock:
            connection = self._get_connection()
            with connection:
                source_items: list[Any] = []
                if self._codec is not None and count:
                    # Расшифровать источник до удаления target (та же транзакция).
                    rows = connection.execute(
                        f"SELECT id, message_data FROM {self.messages_table}"
                        " WHERE session_id = ? ORDER BY id ASC LIMIT ?",
                        (self.session_id, count),
                    ).fetchall()
                    for row_id, message_data in rows:
                        item = self._decode_row(row_id, message_data)
                        if item is None:
                            raise ValueError("cannot decrypt session row for copy")
                        source_items.append(item)
                connection.execute(
                    f"DELETE FROM {self.messages_table} WHERE session_id = ?", (target,)
                )
                connection.execute(
                    f"DELETE FROM {self.sessions_table} WHERE session_id = ?", (target,)
                )
                if count:
                    connection.execute(
                        f"INSERT INTO {self.sessions_table} (session_id) VALUES (?)", (target,)
                    )
                    if self._codec is None:
                        connection.execute(
                            f"INSERT INTO {self.messages_table} (session_id, message_data)"
                            f" SELECT ?, message_data FROM {self.messages_table}"
                            " WHERE session_id = ? ORDER BY id ASC LIMIT ?",
                            (target, self.session_id, count),
                        )
                    else:
                        # Новая привязка: scope/record_id цели (branch) и rev=1.
                        for item in source_items:
                            cursor = connection.execute(
                                f"INSERT INTO {self.messages_table} (session_id, message_data)"
                                " VALUES (?, ?)",
                                (target, ""),
                            )
                            row_id = cursor.lastrowid
                            connection.execute(
                                f"UPDATE {self.messages_table} SET message_data = ?"
                                " WHERE id = ?",
                                (
                                    self._seal_item(
                                        row_id,
                                        item,
                                        session_id=target,
                                        scope_id=target_scope,
                                    ),
                                    row_id,
                                ),
                            )
        return count

    # -- the same, off the event loop ------------------------------------------

    async def acount_items(self) -> int:
        return await asyncio.to_thread(self.count_items)

    async def amax_row_id(self) -> int:
        return await asyncio.to_thread(self.max_row_id)

    async def atoken_estimate_and_count(self) -> Tuple[int, int]:
        return await asyncio.to_thread(self.token_estimate_and_count)

    async def arows_since(self, after_id: int) -> List[Tuple[int, dict]]:
        return await asyncio.to_thread(self.rows_since, after_id)

    async def aitems_since(self, after_id: int) -> list:
        return await asyncio.to_thread(self.items_since, after_id)

    async def amark_since(self, after_id: int) -> Tuple[int, List[Tuple[int, dict]]]:
        return await asyncio.to_thread(self.mark_since, after_id)

    async def aitems_slice(self, start: int, stop: Optional[int] = None) -> list:
        return await asyncio.to_thread(self.items_slice, start, stop)

    async def acopy_prefix_to(
        self,
        target_session_id: str,
        count: int,
        *,
        target_scope_id: Optional[str] = None,
    ) -> int:
        return await asyncio.to_thread(
            self.copy_prefix_to, target_session_id, count, target_scope_id=target_scope_id
        )


def _call_outputs(items: Iterable[Any]) -> set:
    """The ``call_id``s of the tool results among *items*."""
    return {
        item.get("call_id")
        for item in items
        if isinstance(item, dict)
        and item.get("type") == "function_call_output"
        and item.get("call_id")
    }


class SessionMark:
    """How far a run has written into its session, and which tool results it holds.

    A turn's retry decisions (core.factory.turns' ``_AttemptTools``) need two
    things about the session: whether anything was appended since the attempt
    started, and which tool results are there now - nothing else. The cheap form
    of a session with the cursor API (FileSQLiteSession) answers with its row
    count, its newest row id and the ``call_id``s of its tool results, extended
    with only the rows appended since the previous mark. A session that has no
    cursor API (a test double, the SDK's own) gets the list form, which keeps
    the items and compares as the list it is.
    """

    __slots__ = ("count", "row_id", "outputs", "items")

    def __init__(
        self,
        count: int = 0,
        row_id: int = 0,
        outputs: Iterable[str] = (),
        items: Optional[list] = None,
    ) -> None:
        self.count = int(count)
        self.row_id = int(row_id)
        self.outputs = frozenset(outputs)
        self.items = items

    @classmethod
    def of_items(cls, items: list, row_id: int = 0) -> "SessionMark":
        """The mark of a session read whole."""
        items = list(items)
        return cls(len(items), row_id if items else 0, _call_outputs(items), items)

    @property
    def cursor(self) -> bool:
        """Whether this mark came from the cursor API, so rows can extend it."""
        return self.items is None

    def extended(self, count: int, rows: List[Tuple[int, dict]]) -> "SessionMark":
        """This mark plus *rows* - ``(row id, item)`` - appended since it."""
        return SessionMark(
            count,
            int(rows[-1][0]) if rows else self.row_id,
            self.outputs | _call_outputs(item for _, item in rows),
        )

    def __eq__(self, other: Any) -> Any:
        if not isinstance(other, SessionMark):
            return NotImplemented
        if self.items is not None or other.items is not None:
            return self.items == other.items
        return (self.count, self.row_id) == (other.count, other.row_id)

    def __ne__(self, other: Any) -> Any:
        equal = self.__eq__(other)
        return equal if equal is NotImplemented else not equal

    __hash__ = None  # a mark is compared, never a key

    def __repr__(self) -> str:
        return f"SessionMark(count={self.count}, row_id={self.row_id}, outputs={len(self.outputs)})"


async def session_mark(session: Any, previous: Optional[SessionMark] = None) -> SessionMark:
    """What *session* holds now, reading only what was appended since *previous*.

    A session with the cursor API is measured with one query for its row count
    and one for the rows newer than the previous mark, instead of loading every
    tool result of the run again on every step; a session that only has
    ``get_items`` (a test double, the SDK's own) is read whole, exactly as
    before.
    """
    if session is None:
        return SessionMark()
    since = getattr(session, "amark_since", None)
    if callable(since) and (previous is None or previous.cursor):
        after_id = previous.row_id if previous is not None else 0
        count, rows = await since(after_id)
        if previous is None:
            return SessionMark(
                count, int(rows[-1][0]) if rows else 0, _call_outputs(item for _, item in rows)
            )
        if previous.count + len(rows) == count:
            return previous.extended(count, rows)
        # A row went since the previous mark: nothing to extend from, read it whole.
    items = await session.get_items()
    newest = getattr(session, "amax_row_id", None)
    row_id = await newest() if callable(newest) else 0
    return SessionMark.of_items(items, row_id)


async def fast(session: Any, method: str, *args: Any) -> Any:
    """*session*'s cheap SQL accessor *method*, awaited; None when it has none.

    The factory's session reads (core.factory.sessions, core.factory.turns) ask
    for a count, a token estimate, a slice or a prefix copy through this: a
    session that is not a FileSQLiteSession - a test double, another SDK
    session - answers None and the caller reads the session whole instead. None
    of the accessors returns None itself, so the two cases stay apart.
    """
    accessor = getattr(session, method, None)
    if not callable(accessor):
        return None
    return await accessor(*args)


def delete_context_sessions(db_path: str, context_ids: Iterable[str]) -> int:
    """Delete every stored session of *context_ids* from the file at *db_path*.

    A session's id holds its agent's and its conversation's
    (:func:`agent_session_id`), so a conversation's sessions are the ids that
    end with its own. They are found by listing the ids and matching their
    suffix, not with a ``LIKE`` pattern a context id could carry wildcards in.
    Deleted in batches, so a chat with many agents never holds the write lock
    for long. Returns the number of rows deleted (messages and their session
    rows); 0 when the file is not there yet.
    """
    ids = [str(context_id) for context_id in context_ids if context_id]
    if not ids or not Path(db_path).is_file():
        return 0
    suffixes = tuple(f"_{context_id}" for context_id in ids)
    deleted = 0
    connection = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=10000")
        stored = [
            row[0]
            for row in connection.execute(
                "SELECT session_id FROM agent_messages"
                " UNION SELECT session_id FROM agent_sessions"
            ).fetchall()
            if isinstance(row[0], str) and row[0].endswith(suffixes)
        ]
        for start in range(0, len(stored), 100):
            batch = stored[start : start + 100]
            marks = ",".join("?" * len(batch))
            with connection:
                for table in ("agent_messages", "agent_sessions"):
                    deleted += connection.execute(
                        f"DELETE FROM {table} WHERE session_id IN ({marks})", batch
                    ).rowcount
        if deleted:
            logger.info(
                "Deleted the agent sessions of %d conversation(s): %d rows", len(ids), deleted
            )
            connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
    finally:
        connection.close()
    return deleted


class SessionManager:
    """
    Manages agent sessions with proper lifecycle management.

    Each session is scoped to a namespace and (agent_key, context_id) pair,
    ensuring that agent memory is properly isolated between
    different conversations and contexts.

    The cache is bounded: a server whose users open many chats would otherwise
    hold one open file and one page cache per agent and chat for the life of the
    process. Beyond *max_cached* sessions, and for sessions unused longer than
    *idle_seconds*, the least recently used one is closed and dropped - the
    history is the file's, so the next use opens it again.
    """

    def __init__(
        self,
        session_factory: Optional[Callable[[str], SQLiteSession]] = None,
        *,
        namespace: Optional[str] = None,
        db_path: Optional[str] = None,
        max_cached: Optional[int] = MAX_CACHED_SESSIONS,
        idle_seconds: Optional[float] = None,
        codec: Optional[EnvelopeCodec] = None,
    ) -> None:
        """Initialize SessionManager with an empty session cache.

        *db_path* is the file the factory's sessions live in, when the manager
        is told it: with it, the sessions of a deleted conversation are deleted
        (:meth:`delete_context_sessions`) instead of only closed.
        """
        # Session management for agent memory (per agent/context pair)
        self._agent_sessions: Dict[Tuple[str, str], SQLiteSession] = {}
        #: When each cached session was last asked for (time.monotonic).
        self._last_used: Dict[Tuple[str, str], float] = {}
        self._lock = threading.RLock()
        #: Opt-in кодек GRC2: применяется только к сессиям, которые создаёт сам
        #: менеджер (без пользовательской фабрики); фабрика получает codec сама.
        self._codec = codec
        self._custom_factory = session_factory is not None
        self._session_factory = session_factory or SQLiteSession
        self.namespace = namespace
        self.db_path = db_path
        self.max_cached = max_cached
        self.idle_seconds = idle_seconds

    def get_agent_session(self, agent_key: str, context_id: str) -> SQLiteSession:
        """
        Get or create a session scoped to an agent/context pair.

        Args:
            agent_key: Agent identifier
            context_id: Context identifier

        Returns:
            SQLiteSession instance for the given agent/context pair

        Example:
            >>> manager = SessionManager()
            >>> session = manager.get_agent_session("my_agent", "ctx-12345")
            >>> # Session is cached for subsequent calls
            >>> same_session = manager.get_agent_session("my_agent", "ctx-12345")
            >>> assert session is same_session
        """
        session_key = (agent_key, context_id)
        with self._lock:
            self._last_used[session_key] = time.monotonic()
            session = self._agent_sessions.get(session_key)
            if session is None:
                session_id = agent_session_id(agent_key, context_id, self.namespace)
                if self._codec is not None and not self._custom_factory:
                    session = FileSQLiteSession(
                        session_id,
                        self.db_path or ":memory:",
                        codec=self._codec,
                        scope_id=context_id,
                    )
                else:
                    session = self._session_factory(session_id)
                self._agent_sessions[session_key] = session
                logger.debug(
                    "Created new session",
                    extra={
                        "agent_key": agent_key,
                        "context_id": context_id,
                        "session_id": session_id,
                    },
                )
            self._release_unused(keep=session_key)
            return session

    def _release_unused(self, keep: Tuple[str, str]) -> None:
        """Close what is beyond the cache's bounds; *keep* stays (the caller holds it)."""
        now = time.monotonic()
        doomed: List[Tuple[str, str]] = []
        if self.idle_seconds is not None:
            doomed.extend(
                key
                for key in self._agent_sessions
                if key != keep and now - self._last_used.get(key, now) >= self.idle_seconds
            )
        if self.max_cached is not None:
            free = [key for key in self._agent_sessions if key != keep and key not in doomed]
            excess = len(self._agent_sessions) - len(doomed) - max(0, int(self.max_cached))
            if excess > 0:
                free.sort(key=lambda key: self._last_used.get(key, 0.0))
                doomed.extend(free[:excess])
        for key in doomed:
            self._forget(key)

    def _forget(self, key: Tuple[str, str]) -> None:
        """Drop and close one cached session; the caller holds the lock."""
        session = self._agent_sessions.pop(key, None)
        self._last_used.pop(key, None)
        if session is None:
            return
        try:
            session.close()
        except Exception:  # noqa: BLE001 - a session that cannot close must not fail the caller
            logger.warning(
                "Failed to close the session of %s",
                key,
                extra={"agent_key": key[0], "context_id": key[1]},
                exc_info=True,
            )

    def delete_context_sessions(self, context_ids: Iterable[str]) -> int:
        """Forget the sessions of conversations that are gone.

        Their cached sessions are closed and dropped, and - when this manager
        knows its file (*db_path*) - their rows are deleted from it, together
        with those of agents whose session is cached nowhere any more. Called
        when a chat is deleted (web_chat.space's release_chats), so the agents'
        sessions do not outlive the chat.

        Returns the rows deleted from the file.
        """
        ids = {str(context_id) for context_id in context_ids if context_id}
        if not ids:
            return 0
        with self._lock:
            for key in [key for key in self._agent_sessions if key[1] in ids]:
                self._forget(key)
            db_path = self.db_path
        if not db_path:
            return 0
        return delete_context_sessions(db_path, ids)

    def stats(self) -> Dict[str, Any]:
        """What the cache holds now (web_chat.server's /api/admin/server)."""
        with self._lock:
            return {
                "cached": len(self._agent_sessions),
                "max_cached": self.max_cached,
                "idle_seconds": self.idle_seconds,
            }

    def sessions_of(self, context_ids: Iterable[str]) -> List[SQLiteSession]:
        """The cached sessions of *context_ids* (what a chat's agents did in it)."""
        ids = {str(context_id) for context_id in context_ids if context_id}
        with self._lock:
            return [session for key, session in self._agent_sessions.items() if key[1] in ids]

    async def cleanup_sessions(self) -> None:
        """
        Close active sessions and release resources without erasing history.

        This method properly closes all database connections
        and should be called during application shutdown.

        Note:
            This method is async to support potential async cleanup
            operations in the future.
        """
        logger.info(
            "Cleaning up sessions",
            extra={"session_count": len(self._agent_sessions)},
        )

        with self._lock:
            cached = list(self._agent_sessions.items())
        for session_key, session in cached:
            try:
                session.close()
                logger.debug(
                    "Session cleaned up",
                    extra={
                        "agent_key": session_key[0],
                        "context_id": session_key[1],
                    },
                )
            except asyncio.CancelledError:
                logger.debug(
                    "Session cleanup cancelled",
                    extra={"session_key": session_key},
                    exc_info=True,
                )
            except Exception as e:
                logger.warning(
                    "Failed to cleanup agent session",
                    extra={
                        "agent_key": session_key[0],
                        "context_id": session_key[1],
                        "error": str(e),
                    },
                    exc_info=e,
                )

        with self._lock:
            self._agent_sessions.clear()
            self._last_used.clear()
        logger.info("All sessions cleaned up")

    def clear_sessions(self) -> None:
        """
        Clear all sessions from cache without cleanup.

        This is a lightweight operation that just removes sessions
        from the cache. For proper resource cleanup, use cleanup_sessions().

        Warning:
            This does not close database connections or release resources.
            Use this only when you're sure sessions are no longer needed
            and cleanup_sessions() cannot be called.
        """
        with self._lock:
            session_count = len(self._agent_sessions)
            self._agent_sessions.clear()
            self._last_used.clear()
        logger.debug(
            "Sessions cleared from cache",
            extra={"session_count": session_count},
        )

    def get_session_count(self) -> int:
        """
        Get the number of active sessions.

        Returns:
            Number of sessions in cache
        """
        return len(self._agent_sessions)

    def has_session(self, agent_key: str, context_id: str) -> bool:
        """
        Check if a session exists for the given agent/context pair.

        Args:
            agent_key: Agent identifier
            context_id: Context identifier

        Returns:
            True if session exists in cache
        """
        return (agent_key, context_id) in self._agent_sessions
