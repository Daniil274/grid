"""Asking the index questions: where a symbol is, who calls it, what breaks.

Every answer says how exact it is. A symbol found in a file the scanner read is
marked ``approximate``; an edge with no target is reported as unresolved rather
than dropped, because "someone calls this, we cannot say who" is the truthful
answer and a made-up one sends a reader down the wrong file.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import store

#: How much source a node answer carries: enough to recognise, not to replace reading.
SNIPPET_LINES = 40


def _row(row: sqlite3.Row, *, approximate: bool = False) -> Dict[str, Any]:
    item = {
        "id": row["id"],
        "name": row["name"],
        "qualname": row["qualname"],
        "kind": row["kind"],
        "path": row["path"],
        "line": row["line"],
        "end_line": row["end_line"],
        "signature": row["signature"] or "",
        "doc": row["doc"] or "",
    }
    if approximate:
        item["approximate"] = True
    return item


def _approximate(connection: sqlite3.Connection, path: str) -> bool:
    row = connection.execute("SELECT parser FROM files WHERE path = ?", (path,)).fetchone()
    return bool(row and row["parser"] == "regex")


def search(connection: sqlite3.Connection, query: str, *, limit: int = 20,
           kind: Optional[str] = None) -> List[Dict[str, Any]]:
    """Symbols by name: exact, then prefix, then anywhere in the qualified name."""
    query = (query or "").strip()
    if not query:
        return []
    pattern = f"%{query}%"
    prefix = f"{query}%"
    sql = """
        SELECT * FROM symbols
        WHERE (name LIKE ? OR qualname LIKE ?) AND (? IS NULL OR kind = ?)
        ORDER BY
            CASE WHEN name = ? THEN 0 WHEN name LIKE ? THEN 1
                 WHEN qualname = ? THEN 2 WHEN qualname LIKE ? THEN 3 ELSE 4 END,
            LENGTH(name), path, line
        LIMIT ?
    """
    rows = connection.execute(sql, (pattern, pattern, kind, kind, query, prefix, query, prefix, limit)).fetchall()
    return [_row(row, approximate=_approximate(connection, row["path"])) for row in rows]


def resolve_symbol(connection: sqlite3.Connection, name: str) -> Optional[sqlite3.Row]:
    """The one symbol a name means here: an exact qualified name, else a unique name."""
    row = connection.execute(
        "SELECT * FROM symbols WHERE qualname = ? ORDER BY kind <> 'module' LIMIT 1", (name,)).fetchone()
    if row is not None:
        return row
    rows = connection.execute("SELECT * FROM symbols WHERE name = ? LIMIT 2", (name,)).fetchall()
    if len(rows) == 1:
        return rows[0]
    rows = connection.execute("SELECT * FROM symbols WHERE qualname LIKE ? LIMIT 2", (f"%.{name}",)).fetchall()
    return rows[0] if len(rows) == 1 else None


def _resolve_many(connection: sqlite3.Connection, name: str):
    """The symbol a name means, or the several it might: an answer, not an empty list.

    ``close`` exists in a dozen classes; returning no callers would read as "nobody
    calls it", which is false. The candidates are named so the caller can ask again.
    """
    row = resolve_symbol(connection, name)
    if row is not None:
        return row, []
    rows = connection.execute("SELECT * FROM symbols WHERE name = ? LIMIT 6", (name,)).fetchall()
    return None, rows


def _unresolved_answer(name: str, others: List[sqlite3.Row]) -> Dict[str, Any]:
    if others:
        return {
            "symbol": name,
            "items": [],
            "note": f"ambiguous: {len(others)} symbols are named {name!r}; ask by a qualified name",
            "candidates": [row["qualname"] for row in others],
        }
    return {"symbol": name, "items": [], "note": f"no symbol named {name!r} in the index"}


def _callers(connection: sqlite3.Connection, symbol_id: int) -> List[Dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT s.*, e.line AS call_line, e.kind AS edge_kind
        FROM edges e JOIN symbols s ON s.id = e.src
        WHERE e.dst = ? ORDER BY s.path, e.line
        """, (symbol_id,)).fetchall()
    return [{**_row(row), "call_line": row["call_line"], "edge": row["edge_kind"]} for row in rows]


def _callees(connection: sqlite3.Connection, symbol_id: int) -> List[Dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT e.name AS edge_name, e.line AS call_line, e.kind AS edge_kind,
               t.*
        FROM edges e LEFT JOIN symbols t ON t.id = e.dst
        WHERE e.src = ? ORDER BY e.line
        """, (symbol_id,)).fetchall()
    found: List[Dict[str, Any]] = []
    for row in rows:
        if row["id"] is None:
            found.append({
                "name": row["edge_name"], "qualname": row["edge_name"], "resolved": False,
                "line": row["call_line"], "kind": row["edge_kind"],
            })
            continue
        found.append({**_row(row), "resolved": True, "line": row["call_line"], "kind": row["edge_kind"]})
    return found


def _snippet(root: Optional[Path], path: str, start: int, end: int) -> str:
    if root is None:
        return ""
    try:
        lines = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    end = min(max(end, start), start + SNIPPET_LINES - 1, len(lines))
    numbered = [f"{number:>5}  {lines[number - 1]}" for number in range(start, end + 1) if number <= len(lines)]
    return "\n".join(numbered)


def node(connection: sqlite3.Connection, name: str, *, root: Optional[Path] = None,
         snippet: bool = True, limit: int = 30) -> Optional[Dict[str, Any]]:
    """One symbol with what it calls and what calls it."""
    row = resolve_symbol(connection, name)
    if row is None:
        return None
    item = _row(row, approximate=_approximate(connection, row["path"]))
    item["callers"] = _callers(connection, row["id"])[:limit]
    item["callees"] = _callees(connection, row["id"])[:limit]
    item["caller_count"] = len(_callers(connection, row["id"]))
    item["callee_count"] = len(_callees(connection, row["id"]))
    if snippet:
        item["source"] = _snippet(root, row["path"], row["line"], row["end_line"])
    return item


def callers(connection: sqlite3.Connection, name: str, *, limit: int = 30) -> Dict[str, Any]:
    """Who calls a symbol, or why the name did not settle to one."""
    row, others = _resolve_many(connection, name)
    if row is None:
        return _unresolved_answer(name, others)
    return {"symbol": row["qualname"], "items": _callers(connection, row["id"])[:limit], "note": ""}


def callees(connection: sqlite3.Connection, name: str, *, limit: int = 30) -> Dict[str, Any]:
    """What a symbol calls; a call with no known target is listed as unresolved."""
    row, others = _resolve_many(connection, name)
    if row is None:
        return _unresolved_answer(name, others)
    return {"symbol": row["qualname"], "items": _callees(connection, row["id"])[:limit], "note": ""}


def impact(connection: sqlite3.Connection, name: str, *, depth: int = 2) -> Dict[str, Any]:
    """Everything that reaches this symbol's callers, up to *depth* steps away."""
    row, others = _resolve_many(connection, name)
    if row is None:
        return _unresolved_answer(name, others)
    return {
        "symbol": row["qualname"],
        "items": store.reachable_impact(connection, row["id"], max(1, min(depth, 5))),
        "note": "",
    }


def context(connection: sqlite3.Connection, query: str, *, limit: int = 8) -> Dict[str, Any]:
    """The shape of a subsystem: the symbols a phrase names, and what they touch.

    A stand-in for "explain how this works" that costs no model call: it lists
    the matches with their callees and the files that import them, so a reader
    (or an agent) can start from evidence instead of a guess.
    """
    terms = [term for term in (query or "").replace("/", " ").replace(".", " ").split() if len(term) > 1]
    seen: Dict[int, Dict[str, Any]] = {}
    for term in terms[:6]:
        for item in search(connection, term, limit=limit):
            seen.setdefault(item["id"], item)
    chosen = list(seen.values())[:limit]
    symbols = []
    for item in chosen:
        detailed = node(connection, item["qualname"], snippet=False, limit=8)
        if detailed is None:
            continue
        symbols.append({
            **{key: detailed[key] for key in ("qualname", "kind", "path", "line", "signature", "doc")},
            "callers": [entry["qualname"] for entry in detailed["callers"]],
            "callees": [entry["qualname"] for entry in detailed["callees"]],
            "approximate": detailed.get("approximate", False),
        })
    files: Dict[str, int] = {}
    for symbol in symbols:
        files[symbol["path"]] = files.get(symbol["path"], 0) + 1
    return {
        "query": query,
        "terms": terms[:6],
        "symbols": symbols,
        "files": sorted(files.items(), key=lambda item: -item[1]),
        "note": "" if symbols else "no symbol matches these terms; try a name from the code",
    }


def files(connection: sqlite3.Connection, prefix: str = "", *, limit: int = 200) -> List[Dict[str, Any]]:
    """Files in the index with how much of each was read."""
    pattern = f"{prefix}%"
    rows = connection.execute(
        """
        SELECT f.path, f.language, f.parser, f.size,
               (SELECT COUNT(*) FROM symbols s WHERE s.path = f.path) AS symbols,
               (SELECT COUNT(*) FROM edges e JOIN symbols s2 ON s2.id = e.src
                 WHERE s2.path = f.path) AS edges
        FROM files f WHERE f.path LIKE ? ORDER BY f.path LIMIT ?
        """, (pattern, limit)).fetchall()
    return [{
        "path": row["path"], "language": row["language"], "parser": row["parser"],
        "size": row["size"], "symbols": row["symbols"], "edges": row["edges"],
    } for row in rows]


def _unresolved_with_definition(connection: sqlite3.Connection) -> int:
    """Unresolved edges whose name this project actually defines.

    Counting that in SQL means comparing every edge with every symbol; the same
    question in Python is two queries and a set.
    """
    names = {row["name"] for row in connection.execute("SELECT DISTINCT name FROM symbols")}
    total = 0
    for row in connection.execute(
            "SELECT name, COUNT(*) AS n FROM edges WHERE dst IS NULL GROUP BY name"):
        if row["name"] in names or row["name"].split(".")[-1] in names:
            total += int(row["n"])
    return total


def status(connection: sqlite3.Connection) -> Dict[str, Any]:
    """What the index holds, how exactly it was read, and when it was built."""
    counts = store.counts(connection)
    meta = {row["key"]: row["value"] for row in connection.execute("SELECT key, value FROM meta")}
    # An unresolved edge to ``len`` or ``print`` is not a failure: the index holds
    # no definition of a builtin. So resolution is measured against the edges
    # whose name this project actually defines - the ones a resolver could settle.
    resolvable = counts["resolved"] + _unresolved_with_definition(connection)
    return {
        **counts,
        "languages": store.languages(connection),
        "built_at": meta.get("built_at", ""),
        "resolution": round(counts["resolved"] / (resolvable or 1), 3),
        "resolvable_edges": resolvable,
        "exact_share": round(counts["exact_files"] / (counts["files"] or 1), 3),
    }
