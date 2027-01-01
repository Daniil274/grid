"""The tracker in a file a human and git can read, and back again.

The database is the working copy: fast, transactional, concurrent. The JSONL
export is the durable, diffable mirror - what a project commits, reviews and
backs up, and what a bd tracker can be turned into.

Importing a bd export keeps bd's identifiers and timestamps, so every link in
old texts, journals and plans still points at the same task.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from . import store
from .issues import Tracker, now

_FIELDS = ("id", "title", "description", "acceptance_criteria", "notes", "status",
           "priority", "issue_type", "assignee", "external_ref", "close_reason",
           "created_at", "updated_at", "closed_at", "created_by")


def export_jsonl(tracker: Tracker, path: str | Path) -> int:
    """Write every task with its edges; returns how many were written."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = None
    written = 0
    try:
        handle = path.open("w", encoding="utf-8")
        for issue_id in tracker.issue_ids():
            issue = tracker.show(issue_id)
            handle.write(json.dumps(issue, ensure_ascii=False) + "\n")
            written += 1
    finally:
        if handle is not None:
            handle.close()
    return written


def _edge_parent(edge: Dict[str, Any]) -> Optional[str]:
    if not isinstance(edge, dict):
        return None
    return edge.get("depends_on_id") or edge.get("id")


def import_bd(export_file: str | Path, directory: str | Path, *,
              actor: str = "import") -> Dict[str, Any]:
    """Load a ``bd export --json`` file into *directory*'s native tracker."""
    source = Path(export_file)
    tracker = Tracker(directory, actor=actor)
    seen = 0
    imported = 0
    edges = 0
    try:
        tracker.con.execute("BEGIN IMMEDIATE")
        try:
            for line in source.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                if not isinstance(data, dict) or not data.get("id"):
                    continue
                seen += 1
                row = {field: data.get(field) for field in _FIELDS}
                row["title"] = row["title"] or "(untitled)"
                row["description"] = row["description"] or ""
                row["status"] = row["status"] or "open"
                row["priority"] = int(row["priority"] if row["priority"] is not None else 2)
                row["issue_type"] = row["issue_type"] or "task"
                row["created_at"] = row["created_at"] or now()
                row["updated_at"] = row["updated_at"] or row["created_at"]
                row["created_by"] = row["created_by"] or "import"
                metadata = data.get("metadata")
                tracker.con.execute(
                    "INSERT OR REPLACE INTO issues(id, prefix, seq, title, description, "
                    "acceptance_criteria, notes, status, priority, issue_type, assignee, "
                    "external_ref, close_reason, created_by, metadata, created_at, "
                    "updated_at, closed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (row["id"], row["id"].rsplit("-", 1)[0] if "-" in row["id"] else tracker.prefix,
                     0, row["title"], row["description"], row["acceptance_criteria"],
                     row["notes"], row["status"], row["priority"], row["issue_type"],
                     row["assignee"], row["external_ref"], row["close_reason"],
                     row["created_by"], json.dumps(metadata or {}, ensure_ascii=False),
                     row["created_at"], row["updated_at"], row["closed_at"]))
                tracker._fts(row["id"], row["title"], row["description"], row["notes"])
                for edge in data.get("dependencies") or []:
                    parent = _edge_parent(edge)
                    if not parent or parent == row["id"]:
                        continue
                    dep_type = edge.get("dependency_type") or edge.get("type") or "blocks"
                    tracker.con.execute(
                        "INSERT OR IGNORE INTO deps(child_id, parent_id, dep_type, created_at) "
                        "VALUES (?,?,?,?)", (row["id"], parent, dep_type, now()))
                    edges += 1
                imported += 1
            tracker._event(None, "import", {"source": str(source), "tasks": imported})
            tracker.con.execute("COMMIT")
        except Exception:
            tracker.con.execute("ROLLBACK")
            raise
        # A new id must not collide with an imported one.
        for row in tracker.con.execute(
                "SELECT prefix, MAX(seq) AS last FROM issues GROUP BY prefix").fetchall():
            tracker.con.execute(
                "INSERT INTO sequences(prefix, last) VALUES (?,?) "
                "ON CONFLICT(prefix) DO UPDATE SET last=MAX(last, excluded.last)",
                (row["prefix"], row["last"] or 0))
    finally:
        tracker.disconnect()
    return {"seen": seen, "imported": imported, "edges": edges,
            "database": str(store.db_path(directory))}


def verify(export_file: str | Path, directory: str | Path) -> Dict[str, Any]:
    """Compare a bd export with what the native tracker now holds.

    Returns ``{"ok": bool, "problems": [...]}``: counts, ids, edges and statuses
    by name - a mismatch is reported, never smoothed over.
    """
    source = Path(export_file)
    expected: Dict[str, Dict[str, Any]] = {}
    expected_edges = set()
    for line in source.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        data = json.loads(line)
        if not isinstance(data, dict) or not data.get("id"):
            continue
        expected[data["id"]] = data
        for edge in data.get("dependencies") or []:
            parent = _edge_parent(edge)
            if parent:
                expected_edges.add((data["id"], parent))
    problems: List[str] = []
    tracker = Tracker(directory, actor="verify")
    try:
        actual = {row["id"]: row["status"] for row in
                  tracker.con.execute("SELECT id, status FROM issues").fetchall()}
        actual_edges = {(row["child_id"], row["parent_id"]) for row in
                        tracker.con.execute("SELECT child_id, parent_id FROM deps").fetchall()}
    finally:
        tracker.disconnect()
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing:
        problems.append(f"{len(missing)} tasks missing, e.g. {', '.join(missing[:5])}")
    if extra:
        problems.append(f"{len(extra)} unexpected tasks, e.g. {', '.join(extra[:5])}")
    wrong = [tid for tid, data in expected.items()
             if tid in actual and actual[tid] != (data.get("status") or "open")]
    if wrong:
        problems.append(f"{len(wrong)} tasks with another status, e.g. {', '.join(wrong[:5])}")
    missing_edges = sorted(expected_edges - actual_edges)
    if missing_edges:
        problems.append(f"{len(missing_edges)} edges missing, e.g. {missing_edges[:3]}")
    return {"ok": not problems, "expected": len(expected), "actual": len(actual),
            "edges": len(actual_edges), "problems": problems}
