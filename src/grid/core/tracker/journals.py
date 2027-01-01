"""The SQLite plumbing every one of GRID's project journals repeats.

Two journals live beside a project - the write operations
(:mod:`core.tracker_operations`) and the task bindings
(:mod:`core.tracker_lifecycle`) - and they agree on the parts that make a
"committed" record one that survives a crash. That agreement is written down
here once, instead of line by line in both:

* a journal's directory entry is fsynced when the directory is created, so a
  journal a reader will find after a reboot is one whose directory survived it
  too;
* a connection is opened with SQLite's own busy timeout (two processes writing
  at once wait for each other instead of failing) and ``isolation_level=None``,
  so a transaction is what the caller says it is and never an implicit one;
* rows are read by name (``sqlite3.Row``);
* ``PRAGMA synchronous=FULL`` is what makes "committed" mean "survives a power
  cut"; the rollback journal SQLite uses by default is kept, because switching
  an existing database to WAL needs a lock of its own and races with a second
  process opening it at the same moment;
* a file that exists but cannot be read as a database is a **refusal**, never
  silently an empty journal: losing the record of a write - or of who owns a
  task - is exactly what makes a repeat dangerous.

What is deliberately *not* shared: the schema, the file name, the busy timeout
and the refusal itself. Each journal owns its table and raises its own error
with its own stable code (``tracker_operation_corrupt`` /
``tracker_lifecycle_corrupt``), so a caller can still tell which journal
refused. A module that wants one of these keeps its own ``_connect``,
``_ensure``, ``_fsync_directory``, ``_json`` and ``_loads`` name and signature
and delegates here - callers and tests see no change.

:mod:`core.tracker.store` (the tracker's own database) is **not** built on this
module on purpose: it is a shared many-reader/one-writer file that wants WAL and
foreign keys, a different durability contract from a journal's.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional


def fsync_directory(path: "str | Path") -> None:
    """Make a new directory entry itself durable, where the platform allows it."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:  # pragma: no cover - platform without directory fds
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover - some filesystems refuse
        pass
    finally:
        os.close(fd)


def ensure_directory(base: "str | Path") -> None:
    """Create *base* and make both it and its entry in its parent durable."""
    base = Path(base)
    if base.is_dir():
        return
    base.mkdir(parents=True, exist_ok=True)
    # The directory entry itself must be durable, or a reboot can lose the
    # whole journal of a write whose data already reached the tracker.
    fsync_directory(base.parent)
    fsync_directory(base)


def dumps(value: Any) -> str:
    """One JSON text that is stable across runs (sorted keys, UTF-8 kept)."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def loads(value: Optional[str]) -> Any:
    """The value behind :func:`dumps`; a torn or foreign text reads as None."""
    if value is None:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def open_journal(
    path: "str | Path",
    *,
    create: bool,
    timeout_seconds: float,
    schema: str,
    refuse: Callable[[Path, sqlite3.DatabaseError], BaseException],
) -> Optional[sqlite3.Connection]:
    """The journal at *path*, or None when this project never wrote one.

    ``refuse`` builds the exception a caller sees when the file exists but
    cannot be read (or given its schema) as a database; the connection is
    closed before it is raised, so a refusal never leaks a handle.
    """
    path = Path(path)
    if not create and not path.exists():
        return None
    if create:
        ensure_directory(path.parent)
    connection = sqlite3.connect(
        str(path), timeout=timeout_seconds, isolation_level=None
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute(f"PRAGMA busy_timeout = {int(timeout_seconds * 1000)}")
        connection.execute("PRAGMA synchronous = FULL")
        # Always, without a per-process "already verified" cache: two processes
        # opening the same journal at once would race such a cache, and this
        # script is idempotent (CREATE ... IF NOT EXISTS).
        connection.executescript(schema)
    except sqlite3.DatabaseError as exc:
        connection.close()
        raise refuse(path, exc) from exc
    return connection
