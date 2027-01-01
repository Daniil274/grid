"""The heavy half of a turn's trace, kept outside the conversation.

A step describes work: what a tool was called with, what it returned, what an
agent said. Most of that fits in a few hundred bytes, and it travels with the
message it belongs to - ``ContextMessage.metadata["trace"]`` - so history, the
plan board and the map read it without asking anything else. A *few* steps hold
the megabytes: a file read, a build log, a sub-agent's report. Those are the ones
:func:`web_chat.trace.slim_step` cuts, marking the step ``lazy`` so the chat
fetches it when a reader opens it.

This module is where they are fetched from. ``trace_steps.sqlite`` sits beside
the conversations (``<user_root>/trace_steps.sqlite``) and holds one row per
heavy step, compressed:

``step_payloads(context_id, message_id, step_id, payload, bytes, created_at)``

A step is keyed by the message that recorded it - the same ids the conversation
view and the step endpoint use - so a step is read by key, never by scanning a
chat. The table is written a turn at a time, in one transaction, and every write
is optional: if it fails, the caller keeps the full step inline and the chat
behaves exactly as it did before this module existed.

Rows are copied when a chat is forked and deleted with the chat
(:meth:`TraceStepStore.copy_context`, :meth:`TraceStepStore.delete_contexts`).
A conversation written before the store existed is lightened the first time it
is opened (:func:`migrate_conversation`).

As in web_chat.review.store, every statement runs under one lock, and WAL means
a reader never waits for a writer of another chat.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

from core.crypto import EnvelopeCodec, StoreType
from web_chat.trace import slim_step

logger = logging.getLogger("grid.web_chat.trace_store")

#: The file the steps live in, beside the space's conversations.
DB_NAME = "trace_steps.sqlite"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS step_payloads (
        context_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        step_id    TEXT NOT NULL,
        payload    BLOB NOT NULL,
        bytes      INTEGER NOT NULL,
        created_at REAL NOT NULL,
        format     TEXT NOT NULL DEFAULT 'plain',
        rev        INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (context_id, message_id, step_id)
    );
    """,
    "CREATE INDEX IF NOT EXISTS step_payloads_by_context ON step_payloads (context_id);",
)

#: Формат строки: 'plain' (legacy, zlib+JSON) или 'grc2' (конверт GRC2).
_FORMAT_PLAIN = "plain"
_FORMAT_GRC2 = "grc2"
#: Поле конверта для payload шага (входит в AAD).
_CRYPTO_FIELD = "payload"

#: How many ids one statement may carry: well under SQLite's parameter limit.
_CHUNK = 400
#: Compression of a step: JSON is verbose, and zlib is in the standard library.
_LEVEL = 6


def _pack(step: dict[str, Any]) -> bytes:
    """*step* as a compressed row payload."""
    return zlib.compress(json.dumps(step, ensure_ascii=False).encode("utf-8"), _LEVEL)


def _unpack(blob: bytes) -> Any:
    """The step a row holds; the caller treats a failure as "not stored"."""
    return json.loads(zlib.decompress(blob).decode("utf-8"))


def _heavy(step: Any) -> bool:
    """Whether *step* carries a payload the wire leaves out (``slim_step`` cuts it)."""
    return isinstance(step, dict) and slim_step(step) is not step


def _message_id(message: Any) -> str:
    """The stable id of a stored message, or "" for one from a build without ids."""
    metadata = getattr(message, "metadata", None) or {}
    value = metadata.get("message_id")
    return value if isinstance(value, str) else ""


def _record_id(message_id: str, step_id: str) -> str:
    """Стабильный record_id шага внутри контекста (входит в AAD конверта)."""
    return f"{message_id}:{step_id}"


class TraceStepStore:
    """The heavy steps of every conversation of one space, by key."""

    def __init__(self, path: Path, *, codec: Optional[EnvelopeCodec] = None) -> None:
        #: Opt-in кодек GRC2; при None сохраняется прежнее поведение (plaintext).
        self.codec = codec
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._db = sqlite3.connect(
            str(self.path), check_same_thread=False, isolation_level=None, timeout=10.0
        )
        with self._lock:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
            self._db.execute("PRAGMA busy_timeout = 5000")
            for statement in _SCHEMA:
                self._db.execute(statement)
            self._migrate_schema()

    def _migrate_schema(self) -> None:
        """Добавить колонки format/rev в уже существующую БД (legacy -> 'plain')."""
        columns = {
            row[1] for row in self._db.execute("PRAGMA table_info(step_payloads)").fetchall()
        }
        if "format" not in columns:
            self._db.execute(
                "ALTER TABLE step_payloads ADD COLUMN format TEXT NOT NULL DEFAULT 'plain'"
            )
        if "rev" not in columns:
            self._db.execute(
                "ALTER TABLE step_payloads ADD COLUMN rev INTEGER NOT NULL DEFAULT 0"
            )

    def close(self) -> None:
        """Stop taking writes and close the file. Idempotent (web_chat.space.close)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._db.close()
            except sqlite3.Error:
                logger.exception("Could not close the trace step store at %s", self.path)

    # -- writing -----------------------------------------------------------
    def put_steps(
        self, context_id: str, message_id: str, steps: Optional[list]
    ) -> Optional[list]:
        """Store the heavy steps of *steps*; return the same list, lightened.

        Each step that lost a payload to :func:`web_chat.trace.slim_step` is
        written whole to this store, and its slim copy is returned in its place -
        the shape the wire already uses. A step that lost nothing, or one without
        an id to fetch it by, is returned as it is. The returned list is the very
        *steps* object when nothing was written, so a caller can tell a fallback
        from a success by identity: when the write fails, the full steps stay
        where they were and the conversation behaves as before.
        """
        if self._closed or not steps or not isinstance(message_id, str) or not message_id:
            return steps
        rows: list[tuple[str, dict[str, Any]]] = []
        kept: list[Any] = []
        for step in steps:
            if not _heavy(step):
                kept.append(step)
                continue
            step_id = step.get("id")
            if not isinstance(step_id, str) or not step_id:
                # Nothing to ask for it by: the step stays whole, as it always did.
                kept.append(step)
                continue
            rows.append((step_id, step))
            kept.append(slim_step(step))
        if not rows:
            return steps
        try:
            self._write(context_id, message_id, rows)
        except Exception:  # noqa: BLE001 - a full step inline beats a lost one
            logger.exception(
                "Could not store %d trace step(s) of %s/%s; they stay inline",
                len(rows), context_id, message_id,
            )
            return steps
        return kept

    def _write(self, context_id: str, message_id: str, rows: Sequence[tuple[str, dict[str, Any]]]) -> None:
        """Write *rows* of one message in one transaction."""
        now = time.time()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                values = []
                for step_id, step in rows:
                    packed = _pack(step)
                    if self.codec is not None:
                        # Перезапись той же записи обязана увеличить rev (одноразовый MK).
                        previous = self._db.execute(
                            "SELECT rev FROM step_payloads"
                            " WHERE context_id = ? AND message_id = ? AND step_id = ?",
                            (context_id, message_id, step_id),
                        ).fetchone()
                        rev = (int(previous[0]) if previous is not None else 0) + 1
                        blob = self.codec.seal(
                            store_type=StoreType.TRACE_STEPS,
                            scope_id=context_id,
                            record_id=_record_id(message_id, step_id),
                            field=_CRYPTO_FIELD,
                            plaintext=packed,
                            rev=rev,
                        )
                        fmt = _FORMAT_GRC2
                    else:
                        blob, fmt, rev = packed, _FORMAT_PLAIN, 0
                    values.append(
                        (context_id, message_id, step_id, blob, len(blob), now, fmt, rev)
                    )
                self._db.executemany(
                    "INSERT OR REPLACE INTO step_payloads"
                    " (context_id, message_id, step_id, payload, bytes, created_at, format, rev)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    values,
                )
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _decode_payload(
        self,
        context_id: str,
        message_id: str,
        step_id: str,
        blob: Any,
        fmt: Any,
    ) -> dict:
        """Расшифровать/распаковать payload; legacy 'plain' читается как раньше."""
        raw = bytes(blob) if isinstance(blob, (bytearray, memoryview)) else blob
        encrypted = fmt == _FORMAT_GRC2 or (
            isinstance(raw, (bytes, bytearray)) and bytes(raw).startswith(b"GRC2")
        )
        if encrypted:
            if self.codec is None:
                raise RuntimeError("encrypted trace step requires a codec")
            packed = self.codec.open(
                bytes(raw),
                store_type=StoreType.TRACE_STEPS,
                scope_id=context_id,
                record_id=_record_id(message_id, step_id),
                field=_CRYPTO_FIELD,
            )
            step = _unpack(packed)
        else:
            step = _unpack(raw)
        if not isinstance(step, dict):
            raise ValueError("stored trace step is not an object")
        return step

    # -- reading -----------------------------------------------------------
    def get_step(self, context_id: str, message_id: str, step_id: str) -> Optional[dict]:
        """The full step stored under that key, or None when it is not here.

        O(1): the primary key is the whole lookup - no chat is scanned, and a
        step the chat never externalised (a small one, still in its message)
        simply answers None.
        """
        if self._closed or not (context_id and message_id and step_id):
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT payload, format FROM step_payloads"
                " WHERE context_id = ? AND message_id = ? AND step_id = ?",
                (context_id, message_id, step_id),
            ).fetchone()
        if row is None:
            return None
        try:
            step = self._decode_payload(context_id, message_id, step_id, row[0], row[1])
        except Exception:  # noqa: BLE001 - a damaged row must not break a chat
            logger.exception("Unreadable trace step %s/%s/%s", context_id, message_id, step_id)
            return None
        return step

    def get_message_steps(self, context_id: str, message_id: str) -> dict[str, dict]:
        """Every stored step of one message, by step id (an export reads a message whole)."""
        if self._closed or not (context_id and message_id):
            return {}
        with self._lock:
            rows = self._db.execute(
                "SELECT step_id, payload, format FROM step_payloads"
                " WHERE context_id = ? AND message_id = ?",
                (context_id, message_id),
            ).fetchall()
        steps: dict[str, dict] = {}
        for step_id, blob, fmt in rows:
            try:
                step = self._decode_payload(context_id, message_id, step_id, blob, fmt)
            except Exception:  # noqa: BLE001 - one damaged row must not hide the rest
                logger.exception("Unreadable trace step %s/%s/%s", context_id, message_id, step_id)
                continue
            steps[step_id] = step
        return steps

    def count(self, context_id: Optional[str] = None) -> int:
        """How many steps are stored, for a chat or for the whole space."""
        if self._closed:
            return 0
        with self._lock:
            if context_id is None:
                row = self._db.execute("SELECT COUNT(*) FROM step_payloads").fetchone()
            else:
                row = self._db.execute(
                    "SELECT COUNT(*) FROM step_payloads WHERE context_id = ?", (context_id,)
                ).fetchone()
        return int(row[0]) if row is not None else 0

    # -- the chat's own lifecycle -----------------------------------------
    def copy_context(
        self, source_id: str, target_id: str, message_ids: Optional[Iterable[str]] = None
    ) -> int:
        """Copy the steps of *source_id* to its branch or fork *target_id*.

        *message_ids* keeps only the messages the new chat actually holds: a fork
        is a prefix of its parent, and a step of a message that is not there is
        never asked for - keeping it would be a copy nobody can reach. None
        copies the whole chat. Returns how many steps were copied.
        """
        if self._closed or not source_id or not target_id or source_id == target_id:
            return 0
        wanted = None if message_ids is None else [m for m in message_ids if isinstance(m, str) and m]
        if wanted is not None and not wanted:
            return 0
        copied = 0
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if self.codec is None:
                    # Без кодека прежний быстрый SQL-путь (legacy/plaintext).
                    select = (
                        "INSERT OR REPLACE INTO step_payloads"
                        " (context_id, message_id, step_id, payload, bytes, created_at, format, rev)"
                        " SELECT ?, message_id, step_id, payload, bytes, created_at, format, rev"
                        " FROM step_payloads WHERE context_id = ?"
                    )
                    if wanted is None:
                        copied = self._db.execute(select, (target_id, source_id)).rowcount
                    else:
                        for chunk in _chunks(wanted):
                            placeholders = ", ".join("?" for _ in chunk)
                            copied += self._db.execute(
                                select + f" AND message_id IN ({placeholders})",
                                (target_id, source_id, *chunk),
                            ).rowcount
                else:
                    # Копия в другой контекст: AAD привязан к scope_id, поэтому
                    # строки перешифровываются под target_id (rev=1 для новых).
                    copied = self._copy_resealed(source_id, target_id, wanted)
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
        return copied

    def _copy_resealed(
        self, source_id: str, target_id: str, wanted: Optional[list]
    ) -> int:
        """Перешифровать строки source в scope target (вызывается под BEGIN)."""
        sql = (
            "SELECT message_id, step_id, payload, format, created_at FROM step_payloads"
            " WHERE context_id = ?"
        )
        params: list[Any] = [source_id]
        if wanted is not None:
            placeholders = ", ".join("?" for _ in wanted)
            sql += f" AND message_id IN ({placeholders})"
            params.extend(wanted)
        rows = self._db.execute(sql, params).fetchall()
        copied = 0
        for message_id, step_id, blob, fmt, created_at in rows:
            step = self._decode_payload(source_id, message_id, step_id, blob, fmt)
            packed = _pack(step)
            record_id = _record_id(message_id, step_id)
            previous = self._db.execute(
                "SELECT rev FROM step_payloads"
                " WHERE context_id = ? AND message_id = ? AND step_id = ?",
                (target_id, message_id, step_id),
            ).fetchone()
            rev = (int(previous[0]) if previous is not None else 0) + 1
            sealed = self.codec.seal(
                store_type=StoreType.TRACE_STEPS,
                scope_id=target_id,
                record_id=record_id,
                field=_CRYPTO_FIELD,
                plaintext=packed,
                rev=rev,
            )
            self._db.execute(
                "INSERT OR REPLACE INTO step_payloads"
                " (context_id, message_id, step_id, payload, bytes, created_at, format, rev)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (target_id, message_id, step_id, sealed, len(sealed), created_at,
                 _FORMAT_GRC2, rev),
            )
            copied += 1
        return copied

    def delete_contexts(self, context_ids: Iterable[str]) -> int:
        """Delete the steps of the chats that are gone (delete_family). Returns how many."""
        if self._closed:
            return 0
        ids = [cid for cid in context_ids if isinstance(cid, str) and cid]
        if not ids:
            return 0
        deleted = 0
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for chunk in _chunks(ids):
                    placeholders = ", ".join("?" for _ in chunk)
                    cursor = self._db.execute(
                        f"DELETE FROM step_payloads WHERE context_id IN ({placeholders})", chunk
                    )
                    deleted += cursor.rowcount
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
        return deleted

    # -- chats written before this store existed --------------------------
    def migrate_context_messages(
        self,
        context_id: str,
        messages: Optional[Iterable[Any]],
        *,
        write: Optional[Callable[[str, list], Any]] = None,
    ) -> bool:
        """Externalize the heavy steps a stored chat still holds in its messages.

        A conversation written before this store kept whole payloads in
        ``metadata["trace"]``: megabytes in RAM and in the conversation's file for
        steps nobody is reading. Each such message is lightened once - its heavy
        steps are written here and *write* receives ``(message_id, slim_trace)``,
        which is how the caller puts the light copy back where the chat reads it.
        Returns True when at least one message was lightened.
        """
        changed = False
        for message in messages or ():
            metadata = getattr(message, "metadata", None) or {}
            trace = metadata.get("trace")
            message_id = _message_id(message)
            if not isinstance(trace, list) or not trace or not message_id:
                continue
            if not any(_heavy(step) for step in trace):
                continue
            light = self.put_steps(context_id, message_id, trace)
            if light is trace:
                continue  # the write failed: the steps stay inline, as they were
            changed = True
            if write is not None:
                write(message_id, light)
        return changed


def _chunks(values: Sequence[Any]) -> list:
    """*values* in statement-sized chunks, for an ``IN`` clause of any length."""
    return [values[index:index + _CHUNK] for index in range(0, len(values), _CHUNK)]


def migrate_conversation(store: TraceStepStore, manager: Any, context_id: str) -> bool:
    """Lighten a stored chat's heavy trace steps (see :meth:`TraceStepStore.migrate_context_messages`).

    Called when a chat is opened, from a thread: it reads the conversation, moves
    the heavy steps into *store* and writes the light traces back through
    *manager*, exactly where the chat reads them. A chat that is already light
    costs one pass over its messages and writes nothing.
    """
    view = manager.conversation_view(context_id)
    if view is None or not view.get("messages"):
        return False

    def write(message_id: str, trace: list) -> None:
        # By id, never "the last message": a migration must not land on a
        # neighbour of the message it read.
        manager.update_message_metadata_by_id(context_id, message_id, {"trace": trace})

    return store.migrate_context_messages(context_id, view["messages"], write=write)
