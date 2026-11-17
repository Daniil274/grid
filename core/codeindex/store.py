"""Where an index lives: files, symbols and the edges between them.

One SQLite file inside the project (``.grid/codeindex.db``), written in one
transaction per build and read without a server. The schema is deliberately
small: a symbol is a thing with a name and a span, an edge is a name used
somewhere plus the symbol it turned out to mean. An edge whose ``dst`` is NULL
was used but not resolved - it is kept, not guessed away, because "called from
here, target unknown" is a fact and a made-up target is a lie.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

INDEX_DIR = ".grid"
INDEX_NAME = "codeindex.db"
#: Bumped when the schema changes; a different value rebuilds rather than migrates.
SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
    path       TEXT PRIMARY KEY,
    language   TEXT NOT NULL,
    parser     TEXT NOT NULL,           -- ast | regex: how exact the symbols are
    size       INTEGER NOT NULL,
    mtime      REAL NOT NULL,
    digest     TEXT NOT NULL,
    symbols    INTEGER NOT NULL DEFAULT 0,
    edges      INTEGER NOT NULL DEFAULT 0,
    parsed_at  TEXT NOT NULL,
    error      TEXT
);
CREATE TABLE IF NOT EXISTS symbols(
    id         INTEGER PRIMARY KEY,
    path       TEXT NOT NULL,
    qualname   TEXT NOT NULL,           -- module.Class.method
    name       TEXT NOT NULL,
    kind       TEXT NOT NULL,           -- module | class | function | method
    line       INTEGER NOT NULL,
    end_line   INTEGER NOT NULL,
    signature  TEXT,
    doc        TEXT,
    parent     INTEGER REFERENCES symbols(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS symbols_qualname ON symbols(qualname);
CREATE INDEX IF NOT EXISTS symbols_path ON symbols(path);
-- A symbol delete checks its children: without this, every delete scans the table.
CREATE INDEX IF NOT EXISTS symbols_parent ON symbols(parent);
CREATE TABLE IF NOT EXISTS edges(
    id         INTEGER PRIMARY KEY,
    src        INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,           -- as written: round, self.close, store.Path
    dst        INTEGER REFERENCES symbols(id) ON DELETE SET NULL,
    kind       TEXT NOT NULL,           -- calls | imports | inherits
    line       INTEGER
);
CREATE INDEX IF NOT EXISTS edges_src ON edges(src);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS edges_name ON edges(name);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def index_path(project: str | Path) -> Path:
    return Path(project) / INDEX_DIR / INDEX_NAME


def is_indexed(project: str | Path) -> bool:
    path = index_path(project)
    if not path.is_file():
        return False
    try:
        return meta(path).get("schema") == SCHEMA_VERSION
    except sqlite3.DatabaseError:
        return False


def connect(path: str | Path) -> sqlite3.Connection:
    """A connection with the settings a writer and a reader can share."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA)
    return connection


def open_for(project: str | Path) -> sqlite3.Connection:
    """The project's index, created empty when there is none yet."""
    connection = connect(index_path(project))
    connection.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema', ?)", (SCHEMA_VERSION,))
    connection.commit()
    return connection


def meta(path: str | Path) -> Dict[str, str]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT key, value FROM meta").fetchall()
        return {row["key"]: row["value"] for row in rows}
    finally:
        connection.close()


def set_meta(connection: sqlite3.Connection, **values: Any) -> None:
    for key, value in values.items():
        connection.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


def counts(connection: sqlite3.Connection) -> Dict[str, int]:
    """What the index holds, by kind and by how exactly it was read."""
    def one(sql: str, *args: Any) -> int:
        return int(connection.execute(sql, args).fetchone()[0])

    return {
        "files": one("SELECT COUNT(*) FROM files"),
        "symbols": one("SELECT COUNT(*) FROM symbols"),
        "edges": one("SELECT COUNT(*) FROM edges"),
        "resolved": one("SELECT COUNT(*) FROM edges WHERE dst IS NOT NULL"),
        "unresolved": one("SELECT COUNT(*) FROM edges WHERE dst IS NULL"),
        "exact_files": one("SELECT COUNT(*) FROM files WHERE parser = 'ast'"),
        "approximate_files": one("SELECT COUNT(*) FROM files WHERE parser = 'regex'"),
        "errors": one("SELECT COUNT(*) FROM files WHERE error IS NOT NULL"),
    }


def languages(connection: sqlite3.Connection) -> Dict[str, int]:
    rows = connection.execute("SELECT language, COUNT(*) AS n FROM files GROUP BY language ORDER BY n DESC")
    return {row["language"]: int(row["n"]) for row in rows}


def drop_file(connection: sqlite3.Connection, path: str) -> None:
    """Forget everything known about one file: its symbols go, its edges with them.

    Edges from *other* files that pointed at a symbol here lose their target and
    stay as unresolved: the call still exists, only what it meant is gone. That
    is also why the target is cleared explicitly - an index written by an older
    schema has no ``ON DELETE SET NULL`` to do it.
    """
    connection.execute(
        "UPDATE edges SET dst = NULL WHERE dst IN (SELECT id FROM symbols WHERE path = ?)", (path,))
    connection.execute("DELETE FROM symbols WHERE path = ?", (path,))
    connection.execute("DELETE FROM files WHERE path = ?", (path,))


def known_files(connection: sqlite3.Connection) -> Dict[str, sqlite3.Row]:
    return {row["path"]: row for row in connection.execute("SELECT * FROM files")}


def stale_files(connection: sqlite3.Connection, seen: Iterable[str]) -> List[str]:
    """Files in the index that were not seen in the tree any more."""
    seen = set(seen)
    return [path for path in known_files(connection) if path not in seen]


def reachable_impact(connection: sqlite3.Connection, symbol_id: int, depth: int) -> List[Dict[str, Any]]:
    """Who breaks if *symbol_id* changes: callers, then their callers, up to depth."""
    found: Dict[int, Dict[str, Any]] = {}
    frontier = [(symbol_id, 0)]
    visited = {symbol_id}
    while frontier:
        current, distance = frontier.pop(0)
        if distance >= depth:
            continue
        rows = connection.execute(
            """
            SELECT s.*, e.line AS call_line, e.name AS call_name
            FROM edges e JOIN symbols s ON s.id = e.src
            WHERE e.dst = ? AND e.kind IN ('calls', 'inherits', 'imports')
            """,
            (current,),
        ).fetchall()
        for row in rows:
            if row["id"] in visited:
                continue
            visited.add(row["id"])
            found[row["id"]] = {
                "id": row["id"], "qualname": row["qualname"], "name": row["name"],
                "kind": row["kind"], "path": row["path"], "line": row["line"],
                "distance": distance + 1, "call_line": row["call_line"],
            }
            frontier.append((row["id"], distance + 1))
    return sorted(found.values(), key=lambda item: (item["distance"], item["path"], item["line"]))
