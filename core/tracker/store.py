"""Where a project's tracker lives, and what its file looks like.

One SQLite file per project, kept out of ``.beads`` (which belongs to bd) and out
of the way of git checkpoints: ``.grid/tracker/tracker.sqlite3``.

SQLite in WAL mode gives what bd's embedded Dolt cannot: many readers and one
writer from *several processes* on one host, and the same behaviour on Linux,
macOS, Windows and Android. That is why the native backend needs no lock gate,
no version agreement and no container: the database serialises itself.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

#: Directory of a project's tracker, relative to the project.
TRACKER_DIR = Path(".grid") / "tracker"
DB_NAME = "tracker.sqlite3"
#: A human-readable mirror: the source of truth for git, diff and review.
EXPORT_NAME = "issues.jsonl"

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS issues (
    id                  TEXT PRIMARY KEY,
    prefix              TEXT NOT NULL,
    seq                 INTEGER NOT NULL,
    title               TEXT NOT NULL,
    description         TEXT NOT NULL DEFAULT '',
    acceptance_criteria TEXT,
    notes               TEXT,
    status              TEXT NOT NULL,
    priority            INTEGER NOT NULL DEFAULT 2,
    issue_type          TEXT NOT NULL DEFAULT 'task',
    assignee            TEXT,
    external_ref        TEXT,
    close_reason        TEXT,
    created_by          TEXT NOT NULL DEFAULT 'unknown',
    metadata            TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    closed_at           TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS issues_external_ref
    ON issues(external_ref) WHERE external_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS issues_status ON issues(status, priority, created_at);
CREATE INDEX IF NOT EXISTS issues_updated ON issues(updated_at);

CREATE TABLE IF NOT EXISTS sequences (prefix TEXT PRIMARY KEY, last INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS deps (
    child_id   TEXT NOT NULL,
    parent_id  TEXT NOT NULL,
    dep_type   TEXT NOT NULL DEFAULT 'blocks',
    created_at TEXT NOT NULL,
    PRIMARY KEY (child_id, parent_id, dep_type)
);
CREATE INDEX IF NOT EXISTS deps_parent ON deps(parent_id);

CREATE TABLE IF NOT EXISTS events (
    seq      INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id TEXT,
    kind     TEXT NOT NULL,
    actor    TEXT,
    at       TEXT NOT NULL,
    data     TEXT NOT NULL DEFAULT '{}'
);

CREATE VIRTUAL TABLE IF NOT EXISTS issues_fts
    USING fts5(id, title, description, notes, tokenize='unicode61');
"""


def db_path(directory: str | Path) -> Path:
    """The tracker file of *directory* (not created by asking)."""
    return Path(directory) / TRACKER_DIR / DB_NAME


def export_path(directory: str | Path) -> Path:
    return Path(directory) / TRACKER_DIR / EXPORT_NAME


def is_native(directory: str | Path) -> bool:
    """Whether *directory* already keeps its tasks in the native tracker."""
    return db_path(directory).is_file()


def connect(path: str | Path) -> sqlite3.Connection:
    """An open tracker: schema in place, WAL on, foreign keys on.

    ``timeout`` is SQLite's own busy timeout, so two processes writing at once
    wait for each other instead of failing; ``synchronous=FULL`` is what makes
    "committed" mean "survives a power cut".
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA)
    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    return connection


def open_for(directory: str | Path) -> sqlite3.Connection:
    return connect(db_path(directory))
