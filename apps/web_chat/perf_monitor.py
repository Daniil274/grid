"""The server's own history: how fast it answers and how much it holds, over time.

``/api/admin/server`` answers what this process holds *now*. A question an
operator actually asks is a different one: "is this build slower than the last
one, and is the process growing while nothing runs?" That cannot be answered
from one reading, so this module keeps a small, bounded history of readings:

- per-minute samples for the last day and fifteen-minute ones for the last
  month, in ``perf_history.sqlite`` beside the other server databases
  (:class:`PerfMonitor`);
- route latencies (p50/p95) of the canonical baskets, collected in memory and
  flushed once a minute, so recording a request is one list append;
- the event-loop lag, so a stuck loop is told apart from a slow route;
- build markers and events (``deploy``, ``restart``, ``trim``, ``regression``);
- a verdict (:meth:`PerfMonitor.evaluate_health`): this build against the
  previous stable one, and a drift check on the idle RSS of this instance.

Nothing here is large: three tables, a fixed retention, one writer under a
lock. The detectors are arithmetic over a handful of rows, so the page that
asks for the history pays for the history, not for a monitoring daemon.

The module is deliberately free of FastAPI and of the server: it takes a plain
``runtime_status`` dict (what ``web_chat.server._runtime_status`` builds) and
returns plain dicts, so it is tested on its own.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("grid.web_chat.perf")

#: How far back the per-minute table reaches; older rows are deleted each minute.
MINUTE_RETENTION_SECONDS = 24 * 3600
#: How far back the quarter-hour table reaches.
QUARTER_RETENTION_SECONDS = 30 * 86400
#: A bucket of the rolled-up table, in seconds.
ROLLUP_BUCKET_SECONDS = 15 * 60
#: The trend window the drift detector reads.
DRIFT_WINDOW_SECONDS = 6 * 3600
#: The fewest idle points a slope may be drawn through.
DRIFT_MIN_POINTS = 6
#: A slope of at least this many MiB per hour, sustained, is a leak...
DRIFT_MIN_MB_PER_HOUR = 25.0
#: ...when the line explains at least this much of the readings.
DRIFT_MIN_R2 = 0.55
#: Memory regression between builds: this much and this fraction, together.
REGRESSION_RSS_GROWTH = 120 * 1024 * 1024
REGRESSION_RSS_RATIO = 1.30
#: Latency regression between builds: this fraction and this absolute delta.
REGRESSION_LATENCY_RATIO = 2.0
REGRESSION_LATENCY_DELTA_MS = 15.0
#: Event loop: this many milliseconds at p95, twice the previous build's.
REGRESSION_LOOP_MS = 25.0
REGRESSION_LOOP_RATIO = 2.0
#: A build needs this many samples before it can stand as a baseline.
BUILD_MIN_SAMPLES = 3
#: How many durations one route keeps per minute; more than this a minute is a
#: load test, and the p50/p95 are already read from a full sample.
BUFFER_LIMIT = 20000

_MIB = 1024.0 * 1024.0

#: The canonical baskets a latency matters in: everything else is ``api.other``.
_CHAT_LIST = re.compile(r"^/api/chat/conversations/?$")
_CHAT_OPEN = re.compile(r"^/api/chat/conversations/[^/]+/?$")
_CHAT_STEP = re.compile(r"^/api/chat/conversations/[^/]+/messages/[^/]+/steps/[^/]+/?$")
_SEARCH = re.compile(r"^/api/chat/search/?$")

#: The sample columns, in the order the tables declare them.
SAMPLE_COLUMNS: Tuple[str, ...] = (
    "ts", "build_commit", "instance_id", "rss_bytes", "pss_bytes", "glibc_free_bytes",
    "idle_rss_bytes", "active_turns", "spaces_alive", "chats_hot", "chats_known",
    "sessions_open", "db_total_bytes", "wal_total_bytes", "loop_lag_p95_ms",
    "loop_lag_max_ms", "chat_list_p50_ms", "chat_list_p95_ms", "chat_open_p50_ms",
    "chat_open_p95_ms", "chat_step_p50_ms", "chat_step_p95_ms",
    "search_p50_ms", "search_p95_ms", "req_count", "error_count",
)

#: Rolled up with MAX: the peaks and the already-computed p95s.
_AGG_MAX = frozenset({
    "rss_bytes", "pss_bytes", "loop_lag_max_ms",
    "chat_list_p95_ms", "chat_open_p95_ms", "chat_step_p95_ms",
    "search_p95_ms",
})
#: Rolled up with SUM: the counters.
_AGG_SUM = frozenset({"req_count", "error_count"})
#: Rolled up with AVG: everything else that is a number.
_AGG_AVG = frozenset(set(SAMPLE_COLUMNS) - _AGG_MAX - _AGG_SUM - {"ts", "build_commit", "instance_id"})

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS perf_samples_1m (
        ts INTEGER PRIMARY KEY,
        build_commit TEXT,
        instance_id TEXT,
        rss_bytes INTEGER,
        pss_bytes INTEGER,
        glibc_free_bytes INTEGER,
        idle_rss_bytes INTEGER,
        active_turns INTEGER,
        spaces_alive INTEGER,
        chats_hot INTEGER,
        chats_known INTEGER,
        sessions_open INTEGER,
        db_total_bytes INTEGER,
        wal_total_bytes INTEGER,
        loop_lag_p95_ms REAL,
        loop_lag_max_ms REAL,
        chat_list_p50_ms REAL,
        chat_list_p95_ms REAL,
        chat_open_p50_ms REAL,
        chat_open_p95_ms REAL,
        chat_step_p50_ms REAL,
        chat_step_p95_ms REAL,
        search_p50_ms REAL,
        search_p95_ms REAL,
        req_count INTEGER,
        error_count INTEGER
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS perf_samples_15m (
        ts INTEGER PRIMARY KEY,
        build_commit TEXT,
        instance_id TEXT,
        rss_bytes INTEGER,
        pss_bytes INTEGER,
        glibc_free_bytes INTEGER,
        idle_rss_bytes INTEGER,
        active_turns INTEGER,
        spaces_alive INTEGER,
        chats_hot INTEGER,
        chats_known INTEGER,
        sessions_open INTEGER,
        db_total_bytes INTEGER,
        wal_total_bytes INTEGER,
        loop_lag_p95_ms REAL,
        loop_lag_max_ms REAL,
        chat_list_p50_ms REAL,
        chat_list_p95_ms REAL,
        chat_open_p50_ms REAL,
        chat_open_p95_ms REAL,
        chat_step_p50_ms REAL,
        chat_step_p95_ms REAL,
        search_p50_ms REAL,
        search_p95_ms REAL,
        req_count INTEGER,
        error_count INTEGER
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS perf_builds (
        build_commit TEXT PRIMARY KEY,
        version TEXT,
        first_seen INTEGER,
        last_seen INTEGER,
        sample_count INTEGER,
        idle_samples INTEGER,
        uptime_sec INTEGER,
        idle_rss_p50 INTEGER,
        peak_rss INTEGER,
        chat_list_p95_ms REAL,
        chat_open_p95_ms REAL,
        chat_step_p95_ms REAL,
        loop_lag_p95_ms REAL,
        restarts INTEGER
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS perf_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,
        kind TEXT NOT NULL,
        build_commit TEXT,
        instance_id TEXT,
        title TEXT NOT NULL,
        detail TEXT
    );
    """,
    "CREATE INDEX IF NOT EXISTS perf_events_by_ts ON perf_events (ts);",
)


def classify_route(method: str, path: str) -> Optional[str]:
    """The canonical basket *path* falls in, or None for a non-API path.

    The path is matched, not the query string, and ids are wildcards: the
    history measures *kinds* of request, never one conversation. Everything
    else under ``/api/`` is ``api.other`` - counted, never stored one row per
    endpoint, so the table cannot grow with the number of routes.
    """
    if not path.startswith("/api/"):
        return None
    clean = path.split("?", 1)[0].split("#", 1)[0]
    if method.upper() not in {"GET", "HEAD"}:
        return "api.other"
    if _CHAT_STEP.match(clean):
        return "chat.step"
    if _CHAT_OPEN.match(clean):
        return "chat.open"
    if _CHAT_LIST.match(clean):
        return "chat.list"
    if _SEARCH.match(clean):
        return "search"
    return "api.other"


def _percentile(values: Sequence[float], q: float) -> Optional[float]:
    """The *q* quantile (0..1) of *values* by linear interpolation; None if empty."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * q
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return float(ordered[int(rank)])
    return float(ordered[low] * (high - rank) + ordered[high] * (rank - low))


def _numeric(value: Any) -> Optional[int]:
    """*value* as an int, or None when it is not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _round(value: Optional[float], digits: int = 3) -> Optional[float]:
    return None if value is None else round(float(value), digits)


def _linear_fit(points: Sequence[Tuple[float, float]]) -> Tuple[float, float]:
    """``(slope, r2)`` of the least-squares line through ``(x, y)`` points.

    The slope is in y-units per x-unit; ``r2`` is how much of the variance the
    line explains (0..1). A flat or single-point series answers ``(0.0, 0.0)``.
    """
    if len(points) < 2:
        return 0.0, 0.0
    n = len(points)
    mean_x = sum(x for x, _ in points) / n
    mean_y = sum(y for _, y in points) / n
    var_x = sum((x - mean_x) ** 2 for x, _ in points)
    if var_x == 0:
        return 0.0, 0.0
    cov = sum((x - mean_x) * (y - mean_y) for x, y in points)
    slope = cov / var_x
    intercept = mean_y - slope * mean_x
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in points)
    ss_tot = sum((y - mean_y) ** 2 for _, y in points)
    r2 = 0.0 if ss_tot == 0 else max(0.0, min(1.0, 1.0 - ss_res / ss_tot))
    return slope, r2


class PerfMonitor:
    """The bounded history of a server's own performance.

    One SQLite file (WAL, normal sync), three tables and a lock. Reads can come
    from any thread; writes are short and serialized, and the only thing a
    request thread does is append to an in-memory list.
    """

    def __init__(
        self,
        db_path: Path,
        build_info: Optional[Dict[str, Any]] = None,
        *,
        instance_id: Optional[str] = None,
    ) -> None:
        self.path = Path(db_path)
        self.build_info = dict(build_info or {})
        self.build_commit = self.build_info.get("commit") or None
        self.version = self.build_info.get("version") or None
        #: The process's own identity for this run; a new one means a restart.
        self.instance_id = instance_id or f"pid:{os.getpid()}"
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA busy_timeout=5000")
            for statement in _SCHEMA:
                self._db.execute(statement)
            self._migrate_columns()
            self._db.commit()
        #: Latencies of the minute in progress, route -> durations.
        self._latency: Dict[str, List[float]] = {}
        #: Loop lags of the minute in progress, in milliseconds.
        self._lags: List[float] = []
        #: Requests and errors of the minute in progress.
        self._requests = 0
        self._errors = 0
        #: The last RSS seen while nothing ran: the floor a leak is measured from.
        self._last_idle_rss: Optional[int] = self._load_last_idle()
        self._note_start()

    # -- lifecycle -------------------------------------------------------------

    def close(self) -> None:
        """Close the database; a monitor already closed is a no-op."""
        with self._lock:
            with suppress(sqlite3.Error):
                self._db.close()

    def _migrate_columns(self) -> None:
        """Добавить новые колонки latency в старые perf-таблицы (идемпотентно)."""
        for table in ("perf_samples_1m", "perf_samples_15m"):
            existing = {
                row["name"] for row in self._db.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for column in ("search_p50_ms", "search_p95_ms"):
                if column not in existing:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} REAL")

    def _load_last_idle(self) -> Optional[int]:
        """The last idle RSS of this instance, so a leak is measured across restarts."""
        with self._lock:
            row = self._db.execute(
                "SELECT idle_rss_bytes FROM perf_samples_1m "
                "WHERE idle_rss_bytes IS NOT NULL AND instance_id = ? "
                "ORDER BY ts DESC LIMIT 1",
                (self.instance_id,),
            ).fetchone()
        return None if row is None else row["idle_rss_bytes"]

    def _previous_identity(self) -> Tuple[Optional[str], Optional[str]]:
        """The build and instance of the last sample, else of the last event."""
        with self._lock:
            row = self._db.execute(
                "SELECT build_commit, instance_id FROM perf_samples_1m ORDER BY ts DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                return row["build_commit"], row["instance_id"]
            event = self._db.execute(
                "SELECT build_commit, instance_id FROM perf_events ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if event is None:
            return None, None
        return event["build_commit"], event["instance_id"]

    def _note_start(self) -> None:
        """Mark a new build or a new run, by comparing with what the file holds."""
        previous_build, previous_instance = self._previous_identity()
        if previous_build is None and previous_instance is None:
            return  # the first run: nothing to compare with
        if previous_build and self.build_commit and previous_build != self.build_commit:
            self.record_event(
                "deploy",
                f"Deploy {previous_build[:7]} → {self.build_commit[:7]}",
                f"version {self.version or 'unknown'}",
            )
            return
        if previous_instance and previous_instance != self.instance_id:
            self.record_event(
                "restart",
                "Server restarted",
                f"instance {previous_instance[:12]} → {self.instance_id[:12]}",
                commit=self.build_commit,
            )
            self._increment_restarts(self.build_commit)

    def _increment_restarts(self, build_commit: Optional[str]) -> None:
        if not build_commit:
            return
        with self._lock:
            self._db.execute(
                "UPDATE perf_builds SET restarts = COALESCE(restarts, 0) + 1 WHERE build_commit = ?",
                (build_commit,),
            )
            self._db.commit()

    # -- collection (cheap, in memory) -----------------------------------------

    def record_request(self, method: str, path: str, duration_ms: float, status_code: int) -> None:
        """Note one ``/api/*`` request: O(1), appended to the minute's buffer."""
        route = classify_route(method, path)
        if route is None:
            return
        try:
            duration = max(0.0, float(duration_ms))
        except (TypeError, ValueError):
            return
        failed = int(status_code) >= 400
        with self._lock:
            self._requests += 1
            self._errors += int(failed)
            bucket = self._latency.setdefault(route, [])
            if len(bucket) < BUFFER_LIMIT:
                bucket.append(duration)

    def record_loop_lag(self, lag_ms: float) -> None:
        """Note one event-loop lag reading, in milliseconds."""
        try:
            lag = max(0.0, float(lag_ms))
        except (TypeError, ValueError):
            return
        with self._lock:
            if len(self._lags) < BUFFER_LIMIT:
                self._lags.append(lag)

    # -- events ----------------------------------------------------------------

    def record_event(
        self,
        kind: str,
        title: str,
        detail: str = "",
        ts: Optional[int] = None,
        *,
        commit: Optional[str] = None,
        instance_id: Optional[str] = None,
    ) -> int:
        """Write a marker: a deploy, a restart, a trim, a detected regression."""
        when = int(ts if ts is not None else time.time())
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO perf_events (ts, kind, build_commit, instance_id, title, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    when,
                    str(kind),
                    commit if commit is not None else self.build_commit,
                    instance_id if instance_id is not None else self.instance_id,
                    str(title),
                    str(detail),
                ),
            )
            self._db.commit()
            return int(cursor.lastrowid)

    # -- the minute ------------------------------------------------------------

    def _take_buffers(self) -> Tuple[Dict[str, Dict[str, Optional[float]]], Optional[float], Optional[float], int, int]:
        """Read and reset the minute's buffers, returning the per-route percentiles."""
        with self._lock:
            latencies = self._latency
            lags = self._lags
            requests, errors = self._requests, self._errors
            self._latency, self._lags = {}, []
            self._requests = self._errors = 0
        stats: Dict[str, Dict[str, Optional[float]]] = {}
        for route, values in latencies.items():
            stats[route] = {
                "p50": _round(_percentile(values, 0.50)),
                "p95": _round(_percentile(values, 0.95)),
            }
        lag_p95 = _round(_percentile(lags, 0.95)) if lags else None
        lag_max = _round(max(lags)) if lags else None
        return stats, lag_p95, lag_max, requests, errors

    def _from_runtime(
        self, runtime_status: Optional[Dict[str, Any]], active_turns: int
    ) -> Dict[str, Optional[int]]:
        """The sample's process figures, read tolerantly from the runtime status."""
        runtime = runtime_status or {}
        memory = runtime.get("memory") or {}
        process = runtime.get("process") or {}
        spaces = runtime.get("spaces") or []
        rss = _numeric(memory.get("rss"))
        pss = _numeric(memory.get("pss"))
        heap = memory.get("heap") or {}
        glibc_free = _numeric(heap.get("fordblks"))
        chats_hot = sum(_numeric((space.get("chats") or {}).get("chats_hot")) or 0 for space in spaces)
        chats_known = sum(_numeric((space.get("chats") or {}).get("chats_known")) or 0 for space in spaces)
        sessions = sum(_numeric((space.get("sessions") or {}).get("open")) or 0 for space in spaces)
        spaces_alive = _numeric(process.get("spaces"))
        if spaces_alive is None:
            spaces_alive = len(spaces)
        uptime = _numeric(process.get("started_age_seconds"))
        database_bytes = runtime.get("database_bytes") or {}
        db_total = _numeric(database_bytes.get("total"))
        wal_total = _numeric(database_bytes.get("wal"))
        if db_total is None:
            sizes = [v for v in (runtime.get("databases") or {}).values() if _numeric(v) is not None]
            db_total = sum(_numeric(v) for v in sizes) if sizes else None
        return {
            "rss_bytes": rss,
            "pss_bytes": pss,
            "glibc_free_bytes": glibc_free,
            "active_turns": int(active_turns),
            "spaces_alive": spaces_alive,
            "chats_hot": chats_hot or None,
            "chats_known": chats_known or None,
            "sessions_open": sessions or None,
            "db_total_bytes": db_total,
            "wal_total_bytes": wal_total,
            "uptime_sec": uptime,
        }

    def record_sample(
        self,
        runtime_status: Dict[str, Any],
        active_turns: int = 0,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Write one minute's row, roll it up and prune the ring.

        Merges the latency and loop-lag buffers of the minute with a reading of
        this process's memory and workload, writes ``perf_samples_1m``, keeps
        the current build's aggregate in ``perf_builds`` current, recomputes the
        quarter-hour row the minute belongs to, and deletes what fell out of
        the retention windows.
        """
        when = float(now if now is not None else time.time())
        ts = int(when)
        latencies, lag_p95, lag_max, requests, errors = self._take_buffers()
        values = self._from_runtime(runtime_status, active_turns)
        idle_rss = values["rss_bytes"] if int(active_turns or 0) == 0 else self._last_idle_rss
        if int(active_turns or 0) == 0 and values["rss_bytes"] is not None:
            self._last_idle_rss = values["rss_bytes"]
        row: Dict[str, Any] = {
            "ts": ts,
            "build_commit": self.build_commit,
            "instance_id": self.instance_id,
            "rss_bytes": values["rss_bytes"],
            "pss_bytes": values["pss_bytes"],
            "glibc_free_bytes": values["glibc_free_bytes"],
            "idle_rss_bytes": idle_rss,
            "active_turns": values["active_turns"],
            "spaces_alive": values["spaces_alive"],
            "chats_hot": values["chats_hot"],
            "chats_known": values["chats_known"],
            "sessions_open": values["sessions_open"],
            "db_total_bytes": values["db_total_bytes"],
            "wal_total_bytes": values["wal_total_bytes"],
            "loop_lag_p95_ms": lag_p95,
            "loop_lag_max_ms": lag_max,
            "chat_list_p50_ms": (latencies.get("chat.list") or {}).get("p50"),
            "chat_list_p95_ms": (latencies.get("chat.list") or {}).get("p95"),
            "chat_open_p50_ms": (latencies.get("chat.open") or {}).get("p50"),
            "chat_open_p95_ms": (latencies.get("chat.open") or {}).get("p95"),
            "chat_step_p50_ms": (latencies.get("chat.step") or {}).get("p50"),
            "chat_step_p95_ms": (latencies.get("chat.step") or {}).get("p95"),
            "search_p50_ms": (latencies.get("search") or {}).get("p50"),
            "search_p95_ms": (latencies.get("search") or {}).get("p95"),
            "req_count": requests,
            "error_count": errors,
            "uptime_sec": values["uptime_sec"],
        }
        with self._lock:
            self._db.execute(
                f"INSERT OR REPLACE INTO perf_samples_1m ({', '.join(SAMPLE_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in SAMPLE_COLUMNS)})",
                tuple(row[column] for column in SAMPLE_COLUMNS),
            )
            self._db.commit()
        self._update_build(row)
        self._rollup(ts)
        self._prune(ts)
        return row

    # -- aggregates ------------------------------------------------------------

    def _update_build(self, row: Dict[str, Any]) -> None:
        """Keep ``perf_builds`` current for the build the sample belongs to."""
        commit = row["build_commit"]
        if not commit:
            return
        ts = int(row["ts"])
        with self._lock:
            existing = self._db.execute(
                "SELECT * FROM perf_builds WHERE build_commit = ?", (commit,)
            ).fetchone()
            idle_values = [
                r["idle_rss_bytes"]
                for r in self._db.execute(
                    "SELECT idle_rss_bytes FROM perf_samples_1m "
                    "WHERE build_commit = ? AND idle_rss_bytes IS NOT NULL",
                    (commit,),
                ).fetchall()
            ]
            peak_rss = self._db.execute(
                "SELECT MAX(rss_bytes) AS peak FROM perf_samples_1m WHERE build_commit = ?",
                (commit,),
            ).fetchone()["peak"]
            latency_peak = self._db.execute(
                "SELECT MAX(chat_list_p95_ms) AS l, MAX(chat_open_p95_ms) AS o, "
                "MAX(chat_step_p95_ms) AS s, MAX(loop_lag_p95_ms) AS g "
                "FROM perf_samples_1m WHERE build_commit = ?",
                (commit,),
            ).fetchone()
            idle_p50 = _numeric(_percentile(idle_values, 0.5)) if idle_values else None
            if existing is None:
                self._db.execute(
                    "INSERT INTO perf_builds (build_commit, version, first_seen, last_seen, sample_count, "
                    "idle_samples, uptime_sec, idle_rss_p50, peak_rss, chat_list_p95_ms, chat_open_p95_ms, "
                    "chat_step_p95_ms, loop_lag_p95_ms, restarts) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        commit, self.version, ts, ts, 1, int(idle_p50 is not None),
                        _numeric((row.get("uptime_sec") if "uptime_sec" in row else None)),
                        idle_p50, peak_rss,
                        latency_peak["l"], latency_peak["o"], latency_peak["s"], latency_peak["g"], 0,
                    ),
                )
            else:
                uptime = existing["uptime_sec"]
                if row.get("uptime_sec") is not None:
                    uptime = row["uptime_sec"]
                self._db.execute(
                    "UPDATE perf_builds SET last_seen = ?, sample_count = sample_count + 1, "
                    "idle_samples = idle_samples + ?, uptime_sec = ?, idle_rss_p50 = ?, peak_rss = ?, "
                    "chat_list_p95_ms = ?, chat_open_p95_ms = ?, chat_step_p95_ms = ?, loop_lag_p95_ms = ? "
                    "WHERE build_commit = ?",
                    (
                        max(ts, existing["last_seen"] or ts),
                        int(idle_p50 is not None),
                        uptime,
                        idle_p50, peak_rss,
                        latency_peak["l"], latency_peak["o"], latency_peak["s"], latency_peak["g"],
                        commit,
                    ),
                )
            self._db.commit()

    def _aggregate_bucket(self, bucket_start: int) -> Optional[Dict[str, Any]]:
        """The rolled-up row of ``[bucket_start, bucket_start + 900)`` or None."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM perf_samples_1m WHERE ts >= ? AND ts < ? ORDER BY ts",
                (bucket_start, bucket_start + ROLLUP_BUCKET_SECONDS),
            ).fetchall()
        if not rows:
            return None
        latest = rows[-1]
        aggregated: Dict[str, Any] = {
            "ts": bucket_start,
            "build_commit": latest["build_commit"],
            "instance_id": latest["instance_id"],
        }
        for column in SAMPLE_COLUMNS:
            if column in {"ts", "build_commit", "instance_id"}:
                continue
            numbers = [row[column] for row in rows if row[column] is not None]
            if not numbers:
                aggregated[column] = None
            elif column in _AGG_MAX:
                aggregated[column] = max(numbers)
            elif column in _AGG_SUM:
                aggregated[column] = int(sum(numbers))
            else:
                aggregated[column] = sum(numbers) / len(numbers)
        aggregated["req_count"] = int(aggregated["req_count"] or 0)
        aggregated["error_count"] = int(aggregated["error_count"] or 0)
        return aggregated

    def _write_bucket(self, bucket: Dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                f"INSERT OR REPLACE INTO perf_samples_15m ({', '.join(SAMPLE_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in SAMPLE_COLUMNS)})",
                tuple(bucket.get(column) for column in SAMPLE_COLUMNS),
            )
            self._db.commit()

    def _rollup(self, now_ts: int) -> None:
        """Recompute the quarter-hour rows the current minute belongs to."""
        bucket = (now_ts // ROLLUP_BUCKET_SECONDS) * ROLLUP_BUCKET_SECONDS
        for start in (bucket - ROLLUP_BUCKET_SECONDS, bucket):
            aggregated = self._aggregate_bucket(start)
            if aggregated is not None:
                self._write_bucket(aggregated)

    def rollup(self, now: Optional[float] = None) -> None:
        """Force the rollup (a test hook; :meth:`record_sample` does it each minute)."""
        self._rollup(int(now if now is not None else time.time()))

    def _prune(self, now_ts: int) -> None:
        """Delete what fell out of the retention windows."""
        with self._lock:
            self._db.execute("DELETE FROM perf_samples_1m WHERE ts < ?", (now_ts - MINUTE_RETENTION_SECONDS,))
            self._db.execute("DELETE FROM perf_samples_15m WHERE ts < ?", (now_ts - QUARTER_RETENTION_SECONDS,))
            self._db.commit()

    # -- health ----------------------------------------------------------------

    def _build_rows(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM perf_builds ORDER BY first_seen DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def _instance_idle_points(self, now: float) -> List[Tuple[int, int, Optional[int]]]:
        """``(ts, idle_rss_bytes, chats_hot)`` of this instance's last six hours."""
        since = int(now) - DRIFT_WINDOW_SECONDS
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, idle_rss_bytes, chats_hot FROM perf_samples_1m "
                "WHERE instance_id = ? AND ts >= ? AND idle_rss_bytes IS NOT NULL ORDER BY ts",
                (self.instance_id, since),
            ).fetchall()
        return [(row["ts"], row["idle_rss_bytes"], row["chats_hot"]) for row in rows]

    def evaluate_health(self, now: Optional[float] = None) -> Dict[str, Any]:
        """This build against the previous stable one, and this instance against its drift."""
        when = float(now if now is not None else time.time())
        builds = self._build_rows()
        current = next((b for b in builds if b["build_commit"] == self.build_commit), None)
        baseline = next(
            (
                b for b in builds
                if b["build_commit"] != self.build_commit and (b["sample_count"] or 0) >= BUILD_MIN_SAMPLES
            ),
            None,
        )
        regressions: List[Dict[str, Any]] = []
        if current is not None and baseline is not None and (current["sample_count"] or 0) >= BUILD_MIN_SAMPLES:
            regressions.extend(self._compare_builds(current, baseline))

        slope_mb_h, r2 = self._drift(now=when)
        drift = slope_mb_h >= DRIFT_MIN_MB_PER_HOUR and r2 >= DRIFT_MIN_R2
        if drift:
            regressions.append({
                "kind": "memory_drift",
                "severity": "warn",
                "metric": "idle_rss",
                "title": "Idle RSS is climbing",
                "detail": f"+{slope_mb_h:.1f} MiB/h over the last six hours (R² {r2:.2f})",
                "baseline": None,
                "current": None,
                "delta": None,
                "ratio": None,
            })

        if any(reg["severity"] == "regression" for reg in regressions):
            status = "regression"
        elif regressions:
            status = "warn"
        else:
            status = "ok"

        baseline_commit = baseline["build_commit"] if baseline is not None else None
        if status == "ok":
            headline = "The server is within its usual range."
        elif status == "warn":
            headline = regressions[0]["title"] + "."
        else:
            headline = f"{sum(1 for r in regressions if r['severity'] == 'regression')} regression(s) against the previous build."
        return {
            "status": status,
            "headline": headline,
            "regressions": regressions,
            "memory_slope_mb_h": _round(slope_mb_h, 2),
            "baseline_commit": baseline_commit,
        }

    def _compare_builds(self, current: Dict[str, Any], baseline: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The metrics that got worse from *baseline* to *current*."""
        found: List[Dict[str, Any]] = []

        def note(kind: str, metric: str, title: str, base: Any, cur: Any, reason: str) -> None:
            found.append({
                "kind": kind,
                "severity": "regression",
                "metric": metric,
                "title": title,
                "detail": reason,
                "baseline": base,
                "current": cur,
                "delta": None if base is None or cur is None else cur - base,
                "ratio": None if not base else round(cur / base, 2),
            })

        base_idle, cur_idle = baseline["idle_rss_p50"], current["idle_rss_p50"]
        if base_idle and cur_idle:
            growth = cur_idle - base_idle
            if growth >= REGRESSION_RSS_GROWTH and cur_idle >= base_idle * REGRESSION_RSS_RATIO:
                note(
                    "memory", "idle_rss", "Idle RSS grew between builds",
                    base_idle, cur_idle,
                    f"+{growth / _MIB:.0f} MiB ({cur_idle / base_idle:.2f}×) at rest",
                )
        for column, label in (
            ("chat_list_p95_ms", "Chat list"),
            ("chat_open_p95_ms", "Chat open"),
            ("chat_step_p95_ms", "Chat step"),
        ):
            base, cur = baseline[column], current[column]
            if base is None or cur is None or base <= 0:
                continue
            delta = cur - base
            if delta >= REGRESSION_LATENCY_DELTA_MS and cur >= base * REGRESSION_LATENCY_RATIO:
                note(
                    "latency", column, f"{label} p95 slowed down",
                    base, cur, f"+{delta:.1f} ms ({cur / base:.2f}×)",
                )
        base_lag, cur_lag = baseline["loop_lag_p95_ms"], current["loop_lag_p95_ms"]
        if base_lag and cur_lag and cur_lag >= REGRESSION_LOOP_MS and cur_lag >= base_lag * REGRESSION_LOOP_RATIO:
            note(
                "loop", "loop_lag_p95_ms", "Event loop is lagging",
                base_lag, cur_lag, f"{cur_lag:.1f} ms at p95 vs {base_lag:.1f} ms before",
            )
        return found

    def _drift(self, now: float) -> Tuple[float, float]:
        """``(MiB per hour, R²)`` of this instance's idle RSS; (0, 0) without a fit."""
        points = self._instance_idle_points(now)
        if len(points) < DRIFT_MIN_POINTS:
            return 0.0, 0.0
        # An RSS that grows only because more chats stay hot is not a leak.
        first_hot = _numeric(points[0][2]) or 0
        last_hot = _numeric(points[-1][2]) or 0
        if last_hot > first_hot:
            return 0.0, 0.0
        origin = points[0][0]
        pairs = [(ts - origin, float(rss) / _MIB) for ts, rss, _ in points]
        slope_per_second, r2 = _linear_fit(pairs)
        return slope_per_second * 3600.0, r2

    # -- the page --------------------------------------------------------------

    def _rows(self, table: str, since: int) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM {table} WHERE ts >= ? ORDER BY ts", (since,)
            ).fetchall()
        return [dict(row) for row in rows]

    def _events(self, since: int) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM perf_events WHERE ts >= ? ORDER BY ts", (since,)
            ).fetchall()
        return [dict(row) for row in rows]

    def _fetched_rows(
        self, window: str, runtime_status: Optional[Dict[str, Any]], active_turns: int, now: float
    ) -> List[Dict[str, Any]]:
        seconds = _WINDOWS[window]
        since = int(now) - seconds
        if window in ("1h", "24h"):
            rows = self._rows("perf_samples_1m", since)
        else:
            rows = self._wide_rows(since, now)
        fresh = not rows or (int(now) - int(rows[-1]["ts"])) > 30
        if fresh and runtime_status is not None:
            self.record_sample(runtime_status, active_turns, now=now)
            if window in ("1h", "24h"):
                rows = self._rows("perf_samples_1m", since)
            else:
                rows = self._wide_rows(since, now)
        return rows

    def _wide_rows(self, since: int, now: float) -> List[Dict[str, Any]]:
        """The quarters of a wide window, with the one still filling read from its minutes.

        The rollup of the quarter that holds "now" is partial: it counts only the
        minutes rolled so far, and the minute table is read for the same span
        beside it. Summing both would count that quarter's requests twice and
        draw its minutes as a step back to the quarter's start, so the partial
        rollup is left out and the minutes answer for the last quarter.
        """
        tail_start = (int(now) // ROLLUP_BUCKET_SECONDS) * ROLLUP_BUCKET_SECONDS
        quarter = [row for row in self._rows("perf_samples_15m", since) if int(row["ts"]) < tail_start]
        tail = self._rows("perf_samples_1m", tail_start)
        return quarter + tail

    def query(
        self,
        window: str = "24h",
        runtime_status: Optional[Dict[str, Any]] = None,
        active_turns: int = 0,
    ) -> Dict[str, Any]:
        """The history for the admin page: series, kpis, events, builds and a verdict.

        For a live window, a monitor whose table is empty or whose last reading
        is older than thirty seconds takes a fresh sample first, so the page has
        a point to draw even one second after the server started.
        """
        chosen = window if window in _WINDOWS else "24h"
        now = time.time()
        rows = self._fetched_rows(chosen, runtime_status, active_turns, now)
        since = int(now) - _WINDOWS[chosen]
        builds = self._build_rows()
        health = self.evaluate_health(now=now)
        last = rows[-1] if rows else {}
        return {
            "window": chosen,
            "current_build": self.build_commit,
            "health": health,
            "kpis": _kpis(rows, last, builds),
            "series": _series(rows),
            "events": self._events(since),
            "builds": [_build_view(build) for build in builds],
            "runtime": runtime_status,
        }


#: The windows the page offers, in seconds.
_WINDOWS: Dict[str, int] = {
    "1h": 3600,
    "24h": 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}


def _series(rows: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Each metric as a list of ``{t, v}`` points: what the SVG draws."""
    metrics = {
        "rss_mb": lambda row: _mb(row.get("rss_bytes")),
        "pss_mb": lambda row: _mb(row.get("pss_bytes")),
        "idle_rss_mb": lambda row: _mb(row.get("idle_rss_bytes")),
        "glibc_free_mb": lambda row: _mb(row.get("glibc_free_bytes")),
        "chat_list_p50_ms": lambda row: row.get("chat_list_p50_ms"),
        "chat_list_p95_ms": lambda row: row.get("chat_list_p95_ms"),
        "chat_open_p50_ms": lambda row: row.get("chat_open_p50_ms"),
        "chat_open_p95_ms": lambda row: row.get("chat_open_p95_ms"),
        "chat_step_p50_ms": lambda row: row.get("chat_step_p50_ms"),
        "chat_step_p95_ms": lambda row: row.get("chat_step_p95_ms"),
        "search_p50_ms": lambda row: row.get("search_p50_ms"),
        "search_p95_ms": lambda row: row.get("search_p95_ms"),
        "loop_lag_p95_ms": lambda row: row.get("loop_lag_p95_ms"),
        "loop_lag_max_ms": lambda row: row.get("loop_lag_max_ms"),
        "db_total_mb": lambda row: _mb(row.get("db_total_bytes")),
        "wal_total_mb": lambda row: _mb(row.get("wal_total_bytes")),
        "req_count": lambda row: row.get("req_count"),
        "error_count": lambda row: row.get("error_count"),
        "chats_hot": lambda row: row.get("chats_hot"),
        "active_turns": lambda row: row.get("active_turns"),
    }
    series: Dict[str, List[Dict[str, Any]]] = {}
    for name, read in metrics.items():
        points = []
        for row in rows:
            value = read(row)
            if value is None:
                continue
            points.append({"t": int(row["ts"]), "v": value})
        series[name] = points
    return series


def _mb(value: Any) -> Optional[float]:
    number = _numeric(value)
    return None if number is None else round(number / _MIB, 2)


def _kpis(
    rows: Sequence[Dict[str, Any]], last: Dict[str, Any], builds: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    """The headline numbers of the span: the latest reading, peaks and sums."""
    peak_rss = max((row["rss_bytes"] for row in rows if row.get("rss_bytes") is not None), default=None)
    requests = sum(int(row.get("req_count") or 0) for row in rows)
    errors = sum(int(row.get("error_count") or 0) for row in rows)
    current_build = next(
        (build for build in builds if build.get("build_commit") == last.get("build_commit")),
        builds[0] if builds else {},
    )
    return {
        "rss_mb": _mb(last.get("rss_bytes")),
        "pss_mb": _mb(last.get("pss_bytes")),
        "idle_rss_mb": _mb(last.get("idle_rss_bytes")),
        "peak_rss_mb": _mb(peak_rss),
        "glibc_free_mb": _mb(last.get("glibc_free_bytes")),
        "loop_lag_p95_ms": last.get("loop_lag_p95_ms"),
        "loop_lag_max_ms": last.get("loop_lag_max_ms"),
        "chat_list_p50_ms": last.get("chat_list_p50_ms"),
        "chat_list_p95_ms": last.get("chat_list_p95_ms"),
        "chat_open_p50_ms": last.get("chat_open_p50_ms"),
        "chat_open_p95_ms": last.get("chat_open_p95_ms"),
        "chat_step_p50_ms": last.get("chat_step_p50_ms"),
        "chat_step_p95_ms": last.get("chat_step_p95_ms"),
        "search_p50_ms": last.get("search_p50_ms"),
        "search_p95_ms": last.get("search_p95_ms"),
        "req_count": requests,
        "error_count": errors,
        "error_rate": round(errors / requests, 4) if requests else 0.0,
        "db_total_mb": _mb(last.get("db_total_bytes")),
        "wal_total_mb": _mb(last.get("wal_total_bytes")),
        "active_turns": last.get("active_turns"),
        "chats_hot": last.get("chats_hot"),
        "chats_known": last.get("chats_known"),
        "sessions_open": last.get("sessions_open"),
        "spaces_alive": last.get("spaces_alive"),
        "uptime_sec": current_build.get("uptime_sec"),
        "sample_count": current_build.get("sample_count"),
        "last_sample_ts": last.get("ts"),
    }


def _build_view(build: Dict[str, Any]) -> Dict[str, Any]:
    """One build's aggregate, with the byte columns as MiB for the page."""
    view = dict(build)
    view["idle_rss_mb"] = _mb(build.get("idle_rss_p50"))
    view["peak_rss_mb"] = _mb(build.get("peak_rss"))
    return view
