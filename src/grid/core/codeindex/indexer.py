"""Building an index: read the tree, keep what changed, resolve what can be resolved.

A build is incremental by mtime and size, then by digest, so a repeated sync of
an unchanged repository costs a stat per file. Nothing here runs a program or
opens a socket: the index is built in the process of the agent that asked for it,
on any operating system, with only the standard library.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from . import store
from .languages import LANGUAGES, MAX_FILE_BYTES, Parsed, language_of, parse

#: Directories that never hold source worth indexing.
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env",
    ".codegraph", ".grid", ".beads", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "dist", "build", "target", "vendor", "site-packages", ".idea", ".vscode",
    ".tox", ".next", ".cache", "wheels",
}


@dataclass
class Report:
    """What one build did, in the terms a person asks about."""

    project: str
    files_seen: int = 0
    parsed: int = 0
    unchanged: int = 0
    removed: int = 0
    skipped_large: int = 0
    symbols: int = 0
    edges: int = 0
    resolved: int = 0
    unresolved: int = 0
    errors: List[str] = None  # type: ignore[assignment]
    seconds: float = 0.0

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []

    def text(self) -> str:
        parts = [
            f"{self.parsed} parsed, {self.unchanged} unchanged",
            f"{self.symbols} symbols, {self.edges} edges "
            f"({self.resolved} resolved, {self.unresolved} not)",
        ]
        if self.removed:
            parts.append(f"{self.removed} removed")
        if self.skipped_large:
            parts.append(f"{self.skipped_large} too large")
        if self.errors:
            parts.append(f"{len(self.errors)} unreadable")
        return f"{self.project}: " + ", ".join(parts) + f" in {self.seconds:.2f}s"


def iter_source_files(root: Path) -> Iterable[Path]:
    """Every file with a language we can read, in a stable order."""
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = sorted(
            name for name in subdirectories
            if name not in SKIP_DIRS and not name.startswith(".")
        )
        for name in sorted(files):
            path = Path(directory) / name
            if language_of(path) is None:
                continue
            yield path


def _digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _write(connection: sqlite3.Connection, path: str, parsed: Parsed, *,
           language: str, size: int, mtime: float, digest: str) -> None:
    store.drop_file(connection, path)
    connection.execute(
        "INSERT INTO files(path, language, parser, size, mtime, digest, parsed_at, error) "
        "VALUES(?,?,?,?,?,?,?,NULL)",
        (path, language, parsed.parser, size, mtime, digest,
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    ids: Dict[str, int] = {}
    for symbol in parsed.symbols:
        parent = ids.get(symbol.parent or "", None)
        cursor = connection.execute(
            "INSERT INTO symbols(path, qualname, name, kind, line, end_line, signature, doc, parent) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (path, symbol.qualname, symbol.name, symbol.kind, symbol.line, symbol.end_line,
             symbol.signature or None, symbol.doc or None, parent),
        )
        ids[symbol.qualname] = int(cursor.lastrowid)
    for edge in parsed.edges:
        source = ids.get(edge.src)
        if source is None:
            continue
        connection.execute(
            "INSERT INTO edges(src, name, dst, kind, line) VALUES(?,?,NULL,?,?)",
            (source, edge.name, edge.kind, edge.line),
        )


def _resolve(connection: sqlite3.Connection, paths: Optional[Set[str]] = None) -> Tuple[int, int]:
    """Give each written name its symbol where the answer is unambiguous.

    An exact qualified name wins. Then a name unique in the whole index. Then a
    name that matches once inside the file the edge is written in - a local
    ``close`` means the one defined next to it. Anything else stays unresolved
    and is reported as such: a caller list that quietly invented a target would
    be worse than a short one.
    """
    where = "WHERE e.dst IS NULL"
    if paths:
        placeholders = ",".join("?" for _ in paths)
        where += f" AND s.path IN ({placeholders})"
        rows = connection.execute(
            f"SELECT e.id, e.name, s.path, s.qualname FROM edges e JOIN symbols s ON s.id = e.src {where}",
            tuple(paths)).fetchall()
    else:
        rows = connection.execute(
            f"SELECT e.id, e.name, s.path, s.qualname FROM edges e JOIN symbols s ON s.id = e.src {where}").fetchall()
    if not rows:
        return 0, 0

    by_qualname: Dict[str, int] = {}
    by_name: Dict[str, List[Tuple[int, str]]] = {}
    for row in connection.execute("SELECT id, qualname, name, path FROM symbols"):
        by_qualname[row["qualname"]] = row["id"]
        by_name.setdefault(row["name"], []).append((row["id"], row["path"]))

    resolved = 0
    updates: List[Tuple[int, int]] = []
    for row in rows:
        name = row["name"]
        target = by_qualname.get(name)
        if target is None:
            short = name.split(".")[-1]
            # A method written as ``self.close()`` means the one in the same class.
            owner = row["qualname"].rsplit(".", 1)[0]
            target = by_qualname.get(f"{owner}.{short}")
        if target is None:
            candidates = by_name.get(name.split(".")[-1], [])
            if len(candidates) == 1:
                target = candidates[0][0]
            elif len(candidates) > 1:
                local = [identifier for identifier, path in candidates if path == row["path"]]
                if len(local) == 1:
                    target = local[0]
        if target is not None:
            updates.append((target, row["id"]))
    if updates:
        connection.executemany("UPDATE edges SET dst=? WHERE id=?", updates)
        resolved = len(updates)
    return resolved, len(rows) - resolved


def build(project: str | Path, *, force: bool = False,
          only: Optional[Iterable[str]] = None) -> Report:
    """Bring the project's index up to date and say what that cost."""
    root = Path(project).resolve()
    started = time.monotonic()
    report = Report(project=str(root))
    connection = store.open_for(root)
    try:
        known = store.known_files(connection)
        seen: Set[str] = set()
        touched: Set[str] = set()
        wanted = set(only) if only is not None else None
        with connection:
            for path in iter_source_files(root):
                relative = path.relative_to(root).as_posix()
                if wanted is not None and relative not in wanted:
                    continue
                seen.add(relative)
                report.files_seen += 1
                try:
                    stat = path.stat()
                except OSError as exc:
                    report.errors.append(f"{relative}: {exc}")
                    continue
                if stat.st_size > MAX_FILE_BYTES:
                    report.skipped_large += 1
                    continue
                previous = known.get(relative)
                if (not force and previous is not None
                        and int(previous["mtime"]) == int(stat.st_mtime)
                        and int(previous["size"]) == stat.st_size):
                    report.unchanged += 1
                    continue
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    report.errors.append(f"{relative}: {exc}")
                    continue
                digest = _digest(data)
                if (not force and previous is not None and previous["digest"] == digest):
                    connection.execute("UPDATE files SET mtime=? WHERE path=?", (stat.st_mtime, relative))
                    report.unchanged += 1
                    continue
                try:
                    source = data.decode("utf-8", errors="replace")
                    # The relative path names the module: an absolute one would
                    # prefix every qualname with the machine's own directories.
                    parsed = parse(Path(relative), source)
                except (SyntaxError, ValueError) as exc:
                    report.errors.append(f"{relative}: {exc}")
                    continue
                except Exception as exc:  # a reader must never make the build fail
                    report.errors.append(f"{relative}: {type(exc).__name__}: {exc}")
                    continue
                _write(connection, relative, parsed, language=language_of(path) or "",
                       size=stat.st_size, mtime=stat.st_mtime, digest=digest)
                touched.add(relative)
                report.parsed += 1
            for gone in store.stale_files(connection, seen):
                store.drop_file(connection, gone)
                report.removed += 1
            resolved, unresolved = _resolve(connection, touched)
            report.resolved, report.unresolved = resolved, unresolved
            totals = store.counts(connection)
            store.set_meta(connection, schema=store.SCHEMA_VERSION,
                           built_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                           files=totals["files"], symbols=totals["symbols"], edges=totals["edges"])
            report.symbols, report.edges = totals["symbols"], totals["edges"]
            if report.unresolved == 0:
                report.unresolved = totals["unresolved"]
            if report.resolved == 0:
                report.resolved = totals["resolved"]
    finally:
        connection.close()
    report.seconds = time.monotonic() - started
    return report


def languages_present(root: str | Path) -> Dict[str, int]:
    """Which languages the tree holds, so a person sees what an index can cover."""
    found: Dict[str, int] = {}
    for path in iter_source_files(Path(root).resolve()):
        language = language_of(path) or "?"
        found[language] = found.get(language, 0) + 1
    return dict(sorted(found.items(), key=lambda item: -item[1]))


def supported_languages() -> List[str]:
    return sorted(set(LANGUAGES.values()))
