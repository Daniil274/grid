"""
ExecutionTracer — saves the agent execution tree in SQLite.
Hooks into the Agents SDK tracing system via TracingExporter.
Supports live updates through WebSocket callbacks.

Data is stored in data/timeline.db:
  - traces: top-level runs
  - nodes: individual steps (spans) with parent-child relationships
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from agents.tracing.processor_interface import TracingExporter
from agents.tracing.traces import Trace
from agents.tracing.spans import Span

from core.crypto import CryptoError, EnvelopeCodec, StoreType, decode_text, parse_header

logger = logging.getLogger("grid.timeline")

#: What one span's input or output may hold, in characters. A tool that returns
#: a whole file, or an agent that reads a GUI tree, would otherwise write
#: megabytes per step into a database a page reads: the timeline keeps the shape
#: of the exchange, not its whole payload.
MAX_SPAN_PAYLOAD_CHARS = int(os.environ.get("GRID_TIMELINE_MAX_PAYLOAD", "65536"))
#: What a payload cut at that limit ends with.
TRUNCATED_SUFFIX = " ... [truncated]"
#: How many finished traces one process writes between timeline prunes; 0 turns
#: the automatic prune off (an operator's own maintenance still can call it).
PRUNE_EVERY_TRACES = int(os.environ.get("GRID_TIMELINE_PRUNE_EVERY", "200"))
#: What a prune keeps: traces younger than this many days (0 keeps every age)...
PRUNE_MAX_AGE_DAYS = int(os.environ.get("GRID_TIMELINE_PRUNE_DAYS", "14"))
#: ...and at most this many of them, newest first (0 keeps every trace).
PRUNE_MAX_TRACES = int(os.environ.get("GRID_TIMELINE_PRUNE_TRACES", "5000"))
#: Rows deleted per statement, so a prune never holds the write lock for long.
_PRUNE_BATCH = 200

#: How many pages one compaction may hand back (about a second of work, ~16 MiB).
#: An incremental vacuum step returns the pages of one transaction at a time -
#: roughly one page per call - so a timeline larger than this budget shrinks over
#: the next prunes instead of holding a prune for minutes.
_VACUUM_PAGES = 4096


# ─── Default DB path ─────────────────────────────────────────────────────────
_DEFAULT_DB = Path(
    os.environ.get("GRID_TIMELINE_DB", Path.cwd() / ".grid" / "timeline.db")
).expanduser()


# ─── DDL ─────────────────────────────────────────────────────────────────────
_SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    id            TEXT PRIMARY KEY,
    workflow_name TEXT,
    group_id      TEXT,
    metadata      TEXT,
    status        TEXT DEFAULT 'running',
    started_at    TEXT,
    ended_at      TEXT,
    owner_user_id    TEXT,
    owner_context_id TEXT,
    created_at    TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS nodes (
    id            TEXT PRIMARY KEY,
    trace_id      TEXT NOT NULL,
    parent_id     TEXT,
    node_type     TEXT,
    name          TEXT,
    input_data    TEXT,
    output_data   TEXT,
    status        TEXT DEFAULT 'running',
    started_at    TEXT,
    ended_at      TEXT,
    duration_ms   REAL,
    metadata      TEXT,
    edited_output TEXT,
    owner_user_id    TEXT,
    owner_context_id TEXT,
    FOREIGN KEY(trace_id) REFERENCES traces(id)
);

CREATE INDEX IF NOT EXISTS idx_nodes_trace  ON nodes(trace_id);
CREATE INDEX IF NOT EXISTS idx_nodes_parent ON nodes(parent_id);
CREATE INDEX IF NOT EXISTS idx_traces_started ON traces(started_at DESC);
"""

#: Текстовый префикс конверта GRC2; строки без него — legacy plaintext.
_ENC_PREFIX = "g2:"
#: Тип хранилища для конвертов timeline (входит в AAD).
_STORE_TYPE = StoreType.TIMELINE


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _duration_ms(started_at: str | None, ended_at: str | None) -> float | None:
    if not started_at or not ended_at:
        return None
    try:
        s = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        e = datetime.fromisoformat(ended_at.replace("Z", "+00:00"))
        return (e - s).total_seconds() * 1000
    except Exception:
        return None


def _dumps(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, ensure_ascii=False)
    except Exception:
        return str(v)


def _payload(v: Any) -> str | None:
    """*v* as a span column keeps it: JSON, cut to MAX_SPAN_PAYLOAD_CHARS."""
    text = _dumps(v)
    if text is None or MAX_SPAN_PAYLOAD_CHARS <= 0 or len(text) <= MAX_SPAN_PAYLOAD_CHARS:
        return text
    return text[:MAX_SPAN_PAYLOAD_CHARS] + TRUNCATED_SUFFIX


class ExecutionTracer(TracingExporter):
    """
    Writes traces and spans from Agents SDK to SQLite.
    Registers as TracingExporter in ImmediateTraceProcessor.
    """

    def __init__(
        self,
        db_path: str | Path = _DEFAULT_DB,
        *,
        codec: EnvelopeCodec | None = None,
        user_id: str | None = None,
        context_id: str | None = None,
        codec_resolver: Callable[[str, str], EnvelopeCodec | None] | None = None,
    ):
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        #: Opt-in кодек GRC2; при None поведение полностью прежнее (plaintext).
        self._codec = codec
        #: Узкий адаптер для БД с несколькими пользователями: (user, context) -> codec.
        self._codec_resolver = codec_resolver
        #: Владелец по умолчанию для новых записей (обязателен при codec).
        self._owner_user_id = user_id
        self._owner_context_id = context_id
        #: Потокобезопасный override владельца для одного export_with_owner.
        self._owner_local = threading.local()
        if codec is not None:
            if not user_id:
                raise ValueError("user_id is required when codec is provided")
            if user_id != codec.user_id:
                raise ValueError("user_id must match codec.user_id")
        self._ws_callbacks: list[Callable[[dict], None]] = []
        #: Finished traces since the last automatic prune, and whether one runs now.
        self._finished = 0
        self._pruning = False
        self._init_db()

    # ──────────────────────────────────────────────────────────────────────────
    # Owner / узкий adapter API (интеграция: фабрика/ход задаёт владельца)
    # ──────────────────────────────────────────────────────────────────────────

    def set_owner(self, user_id: str | None, context_id: str | None) -> None:
        """Задать владельца по умолчанию для последующих новых записей.

        В шифрованном режиме (codec) owner обязателен: user_id должен совпадать
        с codec.user_id, context_id — непустой (входит в AAD как scope_id).
        В legacy/plaintext режиме допустимо None (неатрибутированные записи).
        """
        with self._lock:
            if self._codec is not None:
                if not user_id or user_id != self._codec.user_id:
                    raise CryptoError("owner user_id must match codec.user_id")
                if not context_id:
                    raise ValueError("owner context_id is required in encrypted mode")
            self._owner_user_id = user_id
            self._owner_context_id = context_id

    def get_owner(self) -> tuple[str | None, str | None]:
        with self._lock:
            return self._owner_user_id, self._owner_context_id

    def _current_owner(self) -> tuple[str | None, str | None]:
        """Владелец текущего потока: override export_with_owner или значение по умолчанию."""
        override = getattr(self._owner_local, "owner", None)
        if override is not None:
            return override
        with self._lock:
            return self._owner_user_id, self._owner_context_id

    def export_with_owner(
        self, items: list[Trace | Span[Any]], user_id: str, context_id: str
    ) -> None:
        """Узкий adapter API: экспортировать *items* от имени (user_id, context_id).

        Нужен, пока внешний SDK-экспортер не пробрасывает владельца сам: ход
        вызывает этот метод на время своей работы, не меняя глобальный tracer.
        """
        if self._codec is not None:
            if user_id != self._codec.user_id:
                raise CryptoError("owner user_id must match codec.user_id")
            if not context_id:
                raise ValueError("owner context_id is required in encrypted mode")
        previous = getattr(self._owner_local, "owner", None)
        self._owner_local.owner = (user_id, context_id)
        try:
            self.export(items)
        finally:
            self._owner_local.owner = previous

    # ──────────────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────────────

    def register_ws_callback(self, cb: Callable[[dict], None]) -> None:
        """Register a callback for WebSocket live updates."""
        with self._lock:
            self._ws_callbacks.append(cb)

    def unregister_ws_callback(self, cb: Callable[[dict], None]) -> None:
        with self._lock:
            self._ws_callbacks = [c for c in self._ws_callbacks if c is not cb]

    def get_traces(self, limit: int = 50, offset: int = 0) -> list[dict]:
        """List of traces (newest first)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*,
                       COUNT(n.id) as node_count
                FROM traces t
                LEFT JOIN nodes n ON n.trace_id = t.id
                GROUP BY t.id
                ORDER BY t.started_at DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return [self._decrypt_trace_row(dict(r)) for r in rows]

    def get_trace(self, trace_id: str) -> dict | None:
        """Full trace tree: trace + nested nodes."""
        with self._connect() as conn:
            cur = conn.execute("SELECT * FROM traces WHERE id = ?", (trace_id,))
            row = cur.fetchone()
            if not row:
                return None
            trace = self._decrypt_trace_row(dict(row))

            cur2 = conn.execute(
                "SELECT * FROM nodes WHERE trace_id = ? ORDER BY started_at",
                (trace_id,),
            )
            nodes = [self._decrypt_node_row(dict(r)) for r in cur2.fetchall()]

        trace["nodes"] = self._build_tree(nodes)
        trace["nodes_flat"] = nodes
        return trace

    def update_node_output(self, node_id: str, edited_output: str) -> bool:
        """Save the edited output of a node."""
        with self._connect() as conn:
            stored = edited_output
            if self._codec is not None:
                row = conn.execute(
                    "SELECT edited_output, owner_user_id, owner_context_id"
                    " FROM nodes WHERE id = ?",
                    (node_id,),
                ).fetchone()
                if row is not None:
                    user_id, context_id = row["owner_user_id"], row["owner_context_id"]
                    if not user_id or not context_id:
                        raise CryptoError("legacy timeline node has no owner for encryption")
                    stored = self._seal_field(
                        edited_output,
                        record_id=node_id,
                        field="edited_output",
                        rev=self._next_rev(row["edited_output"]),
                        user_id=user_id,
                        context_id=context_id,
                    )
            elif edited_output is not None:
                existing = conn.execute(
                    "SELECT edited_output FROM nodes WHERE id = ?", (node_id,)
                ).fetchone()
                if existing and isinstance(existing["edited_output"], str) and existing[
                    "edited_output"
                ].startswith(_ENC_PREFIX):
                    raise CryptoError("encrypted timeline node requires a codec")
            conn.execute(
                "UPDATE nodes SET edited_output = ? WHERE id = ?",
                (stored, node_id),
            )
        return True

    def get_node(self, node_id: str) -> dict | None:
        with self._connect() as conn:
            cur = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,))
            row = cur.fetchone()
            return self._decrypt_node_row(dict(row)) if row else None

    # ──────────────────────────────────────────────────────────────────────────
    # Полевое шифрование GRC2 (opt-in) и legacy-чтение
    # ──────────────────────────────────────────────────────────────────────────

    def _codec_for(self, user_id: str | None, context_id: str | None) -> EnvelopeCodec | None:
        """Кодек для владельца строки; чужой пользователь без резолвера — отказ."""
        if self._codec_resolver is not None:
            return self._codec_resolver(user_id or "", context_id or "")
        if self._codec is not None and user_id == self._codec.user_id:
            return self._codec
        return None

    def _seal_field(
        self,
        text: str | None,
        *,
        record_id: str,
        field: str,
        rev: int,
        user_id: str | None,
        context_id: str | None,
    ) -> str | None:
        """Зашифровать текстовую колонку в ``g2:``-строку (None остаётся None)."""
        if text is None:
            return None
        codec = self._codec
        if codec is None:
            return text
        if not user_id or user_id != codec.user_id:
            raise CryptoError("owner user_id must match codec.user_id")
        if not context_id:
            raise ValueError("owner context_id is required in encrypted mode")
        return codec.seal_text(
            store_type=_STORE_TYPE,
            scope_id=context_id,
            record_id=record_id,
            field=field,
            plaintext=text.encode("utf-8"),
            rev=rev,
        )

    @staticmethod
    def _next_rev(existing: Any) -> int:
        """Следующая ревизия поля: rev из существующего конверта + 1."""
        if isinstance(existing, str) and existing.startswith(_ENC_PREFIX):
            try:
                return parse_header(decode_text(existing))[0].rev + 1
            except Exception:  # noqa: BLE001 - повреждённый заголовок: новая ревизия
                return 1
        return 1

    def _open_field(
        self,
        value: Any,
        *,
        user_id: str | None,
        context_id: str | None,
        record_id: str,
        field: str,
    ) -> Any:
        """Расшифровать поле GRC2; legacy plaintext (без ``g2:``) вернуть как есть."""
        if value is None:
            return None
        if not isinstance(value, str) or not value.startswith(_ENC_PREFIX):
            return value
        if not context_id:
            raise CryptoError("encrypted timeline field has no owner context")
        codec = self._codec_for(user_id, context_id)
        if codec is None:
            raise CryptoError("encrypted timeline field requires a matching codec")
        raw = codec.open_text(
            value,
            store_type=_STORE_TYPE,
            scope_id=context_id,
            record_id=record_id,
            field=field,
        )
        return raw.decode("utf-8")

    def _decrypt_trace_row(self, row: dict) -> dict:
        row["metadata"] = self._open_field(
            row.get("metadata"),
            user_id=row.get("owner_user_id"),
            context_id=row.get("owner_context_id"),
            record_id=row.get("id") or "",
            field="metadata",
        )
        return row

    def _decrypt_node_row(self, row: dict) -> dict:
        user_id = row.get("owner_user_id")
        context_id = row.get("owner_context_id")
        record_id = row.get("id") or ""
        for field in ("input_data", "output_data", "metadata", "edited_output"):
            row[field] = self._open_field(
                row.get(field),
                user_id=user_id,
                context_id=context_id,
                record_id=record_id,
                field=field,
            )
        return row

    # ──────────────────────────────────────────────────────────────────────────
    # Rotation: a timeline keeps the recent past, not every step ever taken
    # ──────────────────────────────────────────────────────────────────────────

    def prune(
        self,
        max_age_days: int = PRUNE_MAX_AGE_DAYS,
        max_traces: int = PRUNE_MAX_TRACES,
    ) -> dict:
        """Drop the traces the timeline no longer needs, with their nodes.

        Two rules, both optional (0 turns one off): traces older than
        *max_age_days*, and all but the newest *max_traces*. Deleted in batches
        of :data:`_PRUNE_BATCH` traces with their nodes, so a busy timeline is
        never held long; afterwards the WAL is checkpointed and truncated, and
        the file is offered the chance to shrink (incremental_vacuum, where the
        database was created for it). Slow by nature - callers run it in a
        thread (:meth:`_maybe_prune` does, on the exporter's own thread).

        Returns ``{"traces": n, "nodes": m, "bytes": size}``.
        """
        deleted = {"traces": 0, "nodes": 0}
        cutoff = (
            (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
            if max_age_days and max_age_days > 0
            else None
        )
        while True:
            doomed = self._doomed_traces(cutoff, max_traces)
            if not doomed:
                break
            marks = ",".join("?" * len(doomed))
            with self._connect() as conn:
                deleted["nodes"] += conn.execute(
                    f"DELETE FROM nodes WHERE trace_id IN ({marks})", doomed
                ).rowcount
                deleted["traces"] += conn.execute(
                    f"DELETE FROM traces WHERE id IN ({marks})", doomed
                ).rowcount
        if deleted["traces"] or deleted["nodes"]:
            self._compact()
            logger.info(
                "Pruned the timeline: %d trace(s), %d node(s), %d bytes left",
                deleted["traces"], deleted["nodes"], self._size(),
            )
        deleted["bytes"] = self._size()
        return deleted

    def _doomed_traces(self, cutoff: str | None, max_traces: int) -> list[str]:
        """The next batch of traces to delete: too old, or past the newest *max_traces*."""
        found: list[str] = []
        age_order = "COALESCE(started_at, replace(created_at, ' ', 'T'))"
        with self._connect() as conn:
            if cutoff:
                found = [
                    row[0]
                    for row in conn.execute(
                        f"SELECT id FROM traces WHERE {age_order} < ?"
                        f" ORDER BY {age_order} ASC LIMIT ?",
                        (cutoff, _PRUNE_BATCH),
                    ).fetchall()
                ]
            if len(found) < _PRUNE_BATCH and max_traces and max_traces > 0:
                # Everything after the newest *max_traces*: the offset counts
                # the rows the age rule already doomed, which only makes this
                # batch smaller, never wrong.
                found += [
                    row[0]
                    for row in conn.execute(
                        f"SELECT id FROM traces ORDER BY {age_order} DESC LIMIT ? OFFSET ?",
                        (_PRUNE_BATCH - len(found), max_traces),
                    ).fetchall()
                ]
        # A trace can answer both rules: delete it once.
        return list(dict.fromkeys(found))

    def _compact(self) -> None:
        """Give the deleted space back: truncate the WAL, vacuum what can be vacuumed."""
        try:
            with self._connect() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                # A step takes only a page or two back, so the free list is
                # emptied step by step within the pass budget: a pruned timeline
                # is then as small as its traces, not as small as one step left it.
                for _ in range(_VACUUM_PAGES):
                    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
                    if free <= 0:
                        break
                    conn.execute(f"PRAGMA incremental_vacuum({min(free, 1000)})")
                # The steps above wrote to the WAL themselves: truncate it once
                # more, or the file keeps what the vacuum just gave back.
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:  # a busy timeline loses nothing: the pages are free anyway
            logger.warning("Compacting the timeline failed", exc_info=True)

    def _size(self) -> int:
        """The bytes the timeline file holds now (its WAL included)."""
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += Path(f"{self._db_path}{suffix}").stat().st_size
            except OSError:
                continue
        return total

    def _maybe_prune(self, finished: bool) -> None:
        """Prune every PRUNE_EVERY_TRACES finished traces, on a thread of its own.

        A run costs microseconds; a prune costs a write. Keeping the two apart
        is what lets the timeline grow forever without the exporter ever
        waiting for it.
        """
        if not finished or PRUNE_EVERY_TRACES <= 0:
            return
        with self._lock:
            self._finished += 1
            if self._finished < PRUNE_EVERY_TRACES or self._pruning:
                return
            self._finished = 0
            self._pruning = True
        threading.Thread(
            target=self._prune_in_background, name="grid-timeline-prune", daemon=True
        ).start()

    def _prune_in_background(self) -> None:
        try:
            self.prune()
        except Exception:  # noqa: BLE001 - upkeep must never break the export path
            logger.warning("Pruning the timeline failed", exc_info=True)
        finally:
            with self._lock:
                self._pruning = False

    # ──────────────────────────────────────────────────────────────────────────
    # TracingExporter interface
    # ──────────────────────────────────────────────────────────────────────────

    def export(self, items: list[Trace | Span[Any]]) -> None:
        for item in items:
            try:
                # The timeline database is the product's own reader (timeline/server.py
                # shows span names and their inputs/outputs), so it keeps the full
                # export. Content-free minimization belongs to exporters that leave
                # the machine (core.tracing.config).
                data = item.export()
                if not data:
                    continue
                obj_type = data.get("object")
                if obj_type == "trace":
                    self._handle_trace(data)
                elif obj_type == "trace.span":
                    self._handle_span(data)
            except Exception as e:
                logger.debug("Execution trace export failed")

    # ──────────────────────────────────────────────────────────────────────────
    # Internal: trace / span handling
    # ──────────────────────────────────────────────────────────────────────────

    def _handle_trace(self, data: dict) -> None:
        trace_id = data.get("id") or ""
        if not trace_id:
            return
        owner_user, owner_ctx = self._current_owner()
        if self._codec is not None:
            if not owner_user or owner_user != self._codec.user_id:
                raise CryptoError("owner user_id must match codec.user_id")
            if not owner_ctx:
                raise ValueError("owner context_id is required in encrypted mode")
        row = {
            "id": trace_id,
            "workflow_name": data.get("workflow_name"),
            "group_id": data.get("group_id"),
            "metadata": _dumps(data.get("metadata")),
            "started_at": data.get("started_at") or _now_iso(),
            "ended_at": data.get("ended_at"),
            "status": "completed" if data.get("ended_at") else "running",
            "owner_user_id": owner_user,
            "owner_context_id": owner_ctx,
        }
        stored = dict(row)

        with self._connect() as conn:
            if self._codec is not None:
                existing = conn.execute(
                    "SELECT metadata, owner_user_id, owner_context_id FROM traces WHERE id = ?",
                    (trace_id,),
                ).fetchone()
                existing_meta = None
                if existing is not None:
                    if existing["owner_user_id"] not in (None, owner_user) or existing[
                        "owner_context_id"
                    ] not in (None, owner_ctx):
                        raise CryptoError("trace belongs to another owner")
                    existing_meta = existing["metadata"]
                stored["metadata"] = self._seal_field(
                    row["metadata"],
                    record_id=trace_id,
                    field="metadata",
                    rev=self._next_rev(existing_meta),
                    user_id=owner_user,
                    context_id=owner_ctx,
                )
            cur = conn.execute(
                """
                UPDATE traces SET
                    ended_at = :ended_at,
                    status   = :status,
                    metadata = COALESCE(:metadata, metadata),
                    owner_user_id = COALESCE(:owner_user_id, owner_user_id),
                    owner_context_id = COALESCE(:owner_context_id, owner_context_id)
                WHERE id = :id
                """,
                stored,
            )
            if cur.rowcount == 0:
                conn.execute(
                    """
                    INSERT INTO traces (id, workflow_name, group_id, metadata, started_at, ended_at,
                                        status, owner_user_id, owner_context_id)
                    VALUES (:id, :workflow_name, :group_id, :metadata, :started_at, :ended_at,
                            :status, :owner_user_id, :owner_context_id)
                    """,
                    stored,
                )

        self._notify_ws({"event": "trace_update", "trace": row})
        # A run that just ended may be one trace past what the timeline keeps.
        self._maybe_prune(row["ended_at"] is not None)

    def _handle_span(self, data: dict) -> None:
        span_id = data.get("id") or ""
        trace_id = data.get("trace_id") or ""
        if not span_id or not trace_id:
            return

        span_data = data.get("span_data") or {}
        span_type = span_data.get("type") or "unknown"

        # Don't track mcp_tools (only tool initialization, not calls)
        if span_type == "mcp_tools":
            return

        started_at = data.get("started_at") or _now_iso()
        ended_at = data.get("ended_at")
        duration = _duration_ms(started_at, ended_at)

        name = (
            span_data.get("name")
            or span_data.get("server")
            or span_type
        )

        # input / output depend on the span type
        input_data: Any = None
        output_data: Any = None
        metadata: dict = {}

        if span_type == "agent":
            input_data = span_data.get("input")
            output_data = span_data.get("output")
            name = span_data.get("name") or "agent"

        elif span_type == "generation":
            input_data = span_data.get("input")
            output_data = span_data.get("output")
            usage = span_data.get("usage") or {}
            metadata = {
                "model": span_data.get("model"),
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "input_cached_tokens": usage.get("input_tokens_details", {}).get("cached_tokens"),
            }

        elif span_type == "function":
            input_data = span_data.get("input")
            output_data = span_data.get("output")
            mcp_data = span_data.get("mcp_data") or {}
            if mcp_data:
                metadata = {"mcp_server": mcp_data.get("server"), "mcp_tool": mcp_data.get("tool")}

        elif span_type == "handoff":
            input_data = {"from_agent": span_data.get("from_agent")}
            output_data = {"to_agent": span_data.get("to_agent")}
            name = f"{span_data.get('from_agent')} → {span_data.get('to_agent')}"

        elif span_type == "custom":
            name = span_data.get("name") or "custom"
            input_data = span_data.get("data")
            output_data = None

        row = {
            "id": span_id,
            "trace_id": trace_id,
            "parent_id": data.get("parent_id"),
            "node_type": span_type,
            "name": name,
            "input_data": _payload(input_data),
            "output_data": _payload(output_data),
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_ms": duration,
            "status": "completed" if ended_at else "running",
            "metadata": _dumps(metadata) if metadata else None,
        }
        owner_user, owner_ctx = self._current_owner()
        if self._codec is not None:
            if not owner_user or owner_user != self._codec.user_id:
                raise CryptoError("owner user_id must match codec.user_id")
            if not owner_ctx:
                raise ValueError("owner context_id is required in encrypted mode")
        row["owner_user_id"] = owner_user
        row["owner_context_id"] = owner_ctx
        stored = dict(row)

        with self._connect() as conn:
            if self._codec is not None:
                existing = conn.execute(
                    "SELECT input_data, output_data, metadata, owner_user_id, owner_context_id"
                    " FROM nodes WHERE id = ?",
                    (span_id,),
                ).fetchone()
                if existing is not None:
                    if existing["owner_user_id"] not in (None, owner_user) or existing[
                        "owner_context_id"
                    ] not in (None, owner_ctx):
                        raise CryptoError("node belongs to another owner")
                    existing_values = {
                        "input_data": existing["input_data"],
                        "output_data": existing["output_data"],
                        "metadata": existing["metadata"],
                    }
                else:
                    existing_values = {}
                for field in ("input_data", "output_data", "metadata"):
                    stored[field] = self._seal_field(
                        row[field],
                        record_id=span_id,
                        field=field,
                        rev=self._next_rev(existing_values.get(field)),
                        user_id=owner_user,
                        context_id=owner_ctx,
                    )
            cur = conn.execute(
                """
                UPDATE nodes SET
                    name        = COALESCE(:name, name),
                    input_data  = COALESCE(:input_data, input_data),
                    ended_at    = :ended_at,
                    duration_ms = :duration_ms,
                    status      = :status,
                    output_data = COALESCE(:output_data, output_data),
                    metadata    = COALESCE(:metadata, metadata),
                    owner_user_id = COALESCE(:owner_user_id, owner_user_id),
                    owner_context_id = COALESCE(:owner_context_id, owner_context_id)
                WHERE id = :id
                """,
                stored,
            )
            if cur.rowcount == 0:
                conn.execute(
                    """
                    INSERT INTO nodes (id, trace_id, parent_id, node_type, name, input_data, output_data,
                                       started_at, ended_at, duration_ms, status, metadata,
                                       owner_user_id, owner_context_id)
                    VALUES (:id, :trace_id, :parent_id, :node_type, :name, :input_data, :output_data,
                            :started_at, :ended_at, :duration_ms, :status, :metadata,
                            :owner_user_id, :owner_context_id)
                    """,
                    stored,
                )

        self._notify_ws({"event": "node_update", "node": row})

    # ──────────────────────────────────────────────────────────────────────────
    # Internal helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _init_db(self) -> None:
        # auto_vacuum is fixed in the file's header while it is still empty and
        # still a rollback journal: set once the file is WAL, SQLite ignores it
        # until a full VACUUM. Hence one plain connection for this pragma alone,
        # before the journal is switched - a new timeline then gives pages back
        # as prune frees them (incremental_vacuum), an existing one keeps its
        # mode and loses nothing.
        fresh = sqlite3.connect(str(self._db_path), timeout=10.0, check_same_thread=False)
        try:
            fresh.execute("PRAGMA auto_vacuum=INCREMENTAL")
        finally:
            fresh.close()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            # Политика legacy: старые БД получают NULL-владельца (plaintext),
            # новые шифрованные записи всегда несут owner_user_id/context_id.
            for table in ("traces", "nodes"):
                columns = {
                    row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if "owner_user_id" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN owner_user_id TEXT")
                if "owner_context_id" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN owner_context_id TEXT")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _build_tree(self, nodes: list[dict]) -> list[dict]:
        """Build a tree of nodes by parent_id. Returns root nodes."""
        by_id: dict[str, dict] = {n["id"]: {**n, "children": []} for n in nodes}
        roots: list[dict] = []

        for node in by_id.values():
            pid = node.get("parent_id")
            if pid and pid in by_id:
                by_id[pid]["children"].append(node)
            else:
                roots.append(node)

        return roots

    def _notify_ws(self, payload: dict) -> None:
        with self._lock:
            callbacks = list(self._ws_callbacks)
        for cb in callbacks:
            try:
                cb(payload)
            except Exception:
                pass


# ─── Global singleton ─────────────────────────────────────────────────────
_tracer: ExecutionTracer | None = None


def get_tracer(db_path: str | Path = _DEFAULT_DB, **kwargs: Any) -> ExecutionTracer:
    """Returns (or creates) the global ExecutionTracer instance."""
    global _tracer
    if _tracer is None:
        _tracer = ExecutionTracer(db_path, **kwargs)
    return _tracer
