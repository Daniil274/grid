"""Tasks, their edges and their history - the native tracker's whole meaning.

The shapes returned here are the ones bd answers with, field for field, because
the tools above (:mod:`tools.beads_tools`) check a write by reading it back.
Changing them would be changing the tools' contract, not the backend.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from . import store

#: Dependency types that hold a task back; anything else is a note between tasks.
BLOCKING = ("blocks", "depends_on", "depends-on")
STATUSES = ("open", "in_progress", "blocked", "deferred", "closed")
OPEN_STATUSES = ("open", "in_progress", "blocked", "deferred")

_PREFIX_UNSAFE = re.compile(r"[^a-z0-9]+")


def now() -> str:
    """bd's own timestamp shape, so nothing downstream has to learn a second one."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_prefix(name: str) -> str:
    """A usable id prefix from a directory name: lowercase, no punctuation."""
    prefix = _PREFIX_UNSAFE.sub("-", str(name).strip().lower()).strip("-")
    return (prefix[:20] or "grid")


def _base36(number: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if number == 0:
        return "0"
    out = ""
    while number:
        number, rest = divmod(number, 36)
        out = digits[rest] + out
    return out


class Tracker:
    """One project's tasks. Every write is one transaction; nothing is implied."""

    def __init__(self, directory: str | Path, *, prefix: str = "", actor: str = "unknown") -> None:
        self.directory = Path(directory)
        self.con = store.open_for(self.directory)
        self.actor = actor or "unknown"
        stored = self.meta("prefix")
        if prefix:
            self.prefix = clean_prefix(prefix)
            if stored != self.prefix:
                self.set_meta("prefix", self.prefix)
        else:
            self.prefix = stored or clean_prefix(self.directory.name)

    # ── meta ───────────────────────────────────────────────────────────────
    def meta(self, key: str) -> Optional[str]:
        row = self.con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.con.execute(
            "INSERT INTO meta(key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def disconnect(self) -> None:
        """Release the database handle; the tasks stay where they are."""
        self.con.close()

    # ── helpers ────────────────────────────────────────────────────────────
    def _event(self, issue_id: Optional[str], kind: str, data: Dict[str, Any]) -> None:
        self.con.execute(
            "INSERT INTO events(issue_id, kind, actor, at, data) VALUES (?,?,?,?,?)",
            (issue_id, kind, self.actor, now(), json.dumps(data, ensure_ascii=False)))

    def _next_id(self) -> str:
        row = self.con.execute("SELECT last FROM sequences WHERE prefix=?", (self.prefix,)).fetchone()
        seq = (row["last"] if row else 0) + 1
        self.con.execute(
            "INSERT INTO sequences(prefix, last) VALUES (?,?) "
            "ON CONFLICT(prefix) DO UPDATE SET last=excluded.last", (self.prefix, seq))
        return f"{self.prefix}-{_base36(seq)}"

    def _require(self, issue_id: str) -> sqlite3.Row:
        row = self.con.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
        if row is None:
            raise LookupError(f"no such issue: {issue_id}")
        return row

    def _deps_of(self, issue_id: str) -> List[Dict[str, Any]]:
        """What this task waits for, in bd's shape (``depends_on_id`` and ``id``)."""
        rows = self.con.execute(
            "SELECT i.*, d.dep_type FROM deps d JOIN issues i ON i.id=d.parent_id "
            "WHERE d.child_id=? ORDER BY i.created_at", (issue_id,)).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            item = self._shape(row)
            item["dependency_type"] = row["dep_type"]
            item["type"] = row["dep_type"]
            item["depends_on_id"] = item["id"]
            out.append(item)
        return out

    def _shape(self, row: sqlite3.Row) -> Dict[str, Any]:
        """One task as bd prints it: absent optional fields stay absent."""
        issue: Dict[str, Any] = {
            "id": row["id"],
            "title": row["title"],
            "description": row["description"],
            "status": row["status"],
            "priority": row["priority"],
            "issue_type": row["issue_type"],
            "created_at": row["created_at"],
            "created_by": row["created_by"],
            "updated_at": row["updated_at"],
        }
        for field in ("acceptance_criteria", "notes", "assignee", "external_ref",
                      "close_reason", "closed_at"):
            if row[field] not in (None, ""):
                issue[field] = row[field]
        metadata = json.loads(row["metadata"] or "{}")
        if metadata:
            issue["metadata"] = metadata
        keys = row.keys()
        if "dependency_count" in keys:
            issue["dependency_count"] = row["dependency_count"]
        if "dependent_count" in keys:
            issue["dependent_count"] = row["dependent_count"]
        return issue

    def _fts(self, issue_id: str, title: str, description: str, notes: Optional[str]) -> None:
        self.con.execute("DELETE FROM issues_fts WHERE id=?", (issue_id,))
        self.con.execute(
            "INSERT INTO issues_fts(id, title, description, notes) VALUES (?,?,?,?)",
            (issue_id, title, description, notes or ""))

    # bd never derives a status from edges: a task with an open blocker stays
    # ``open`` and is merely absent from ``ready``. Keeping that rule means a
    # migrated project reads the same before and after, and the UI's own
    # ready/waiting derivation (tools.beads_tools._task) keeps working unchanged.

    def _add_dep(self, child: str, parent: str, dep_type: str = "blocks") -> None:
        if child == parent:
            raise ValueError("a task cannot depend on itself")
        self._require(child)
        self._require(parent)
        self.con.execute(
            "INSERT OR IGNORE INTO deps(child_id, parent_id, dep_type, created_at) "
            "VALUES (?,?,?,?)", (child, parent, dep_type, now()))

    # ── writes ─────────────────────────────────────────────────────────────
    def create(self, title: str, *, priority: int = 2, issue_type: str = "task",
               description: str = "", acceptance: Optional[str] = None,
               assignee: Optional[str] = None, depends_on: Sequence[str] = (),
               external_ref: Optional[str] = None) -> Dict[str, Any]:
        stamp = now()
        self.con.execute("BEGIN IMMEDIATE")
        try:
            issue_id = self._next_id()
            self.con.execute(
                "INSERT INTO issues(id, prefix, seq, title, description, acceptance_criteria, "
                "status, priority, issue_type, assignee, external_ref, created_by, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (issue_id, self.prefix, int(issue_id.rsplit("-", 1)[-1], 36), title,
                 description, acceptance, "open", int(priority), issue_type, assignee,
                 external_ref, self.actor, stamp, stamp))
            for parent in depends_on:
                self._add_dep(issue_id, parent)
            self._fts(issue_id, title, description, None)
            self._event(issue_id, "create", {"title": title, "external_ref": external_ref})
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return self.show(issue_id)

    def update(self, issue_id: str, *, status: Optional[str] = None,
               title: Optional[str] = None, description: Optional[str] = None,
               notes: Optional[str] = None, acceptance: Optional[str] = None,
               priority: Optional[int] = None, issue_type: Optional[str] = None,
               assignee: Optional[str] = None,
               metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if status is not None and status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        changes: Dict[str, Any] = {}
        if status is not None:
            changes["status"] = status
        if title is not None:
            changes["title"] = title
        if description is not None:
            changes["description"] = description
        if notes is not None:
            changes["notes"] = notes
        if acceptance is not None:
            changes["acceptance_criteria"] = acceptance
        if priority is not None:
            changes["priority"] = int(priority)
        if issue_type is not None:
            changes["issue_type"] = issue_type
        if assignee is not None:
            changes["assignee"] = assignee
        stamp = now()
        self.con.execute("BEGIN IMMEDIATE")
        try:
            self._require(issue_id)
            if metadata:
                row = self.con.execute("SELECT metadata FROM issues WHERE id=?",
                                       (issue_id,)).fetchone()
                merged = json.loads(row["metadata"] or "{}")
                merged.update({str(k): v for k, v in metadata.items() if v is not None})
                changes["metadata"] = json.dumps(merged, ensure_ascii=False)
            if changes:
                assignments = ", ".join(f"{field}=?" for field in changes)
                self.con.execute(
                    f"UPDATE issues SET {assignments}, updated_at=? WHERE id=?",
                    (*changes.values(), stamp, issue_id))
            self._event(issue_id, "update", {"fields": sorted(changes)})
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        row = self._require(issue_id)
        self._fts(issue_id, row["title"], row["description"], row["notes"])
        return self.show(issue_id)

    def close(self, issue_id: str, reason: str = "Completed") -> Dict[str, Any]:
        stamp = now()
        self.con.execute("BEGIN IMMEDIATE")
        try:
            self._require(issue_id)
            self.con.execute(
                "UPDATE issues SET status='closed', close_reason=?, closed_at=?, updated_at=? "
                "WHERE id=?", (reason, stamp, stamp, issue_id))
            self._event(issue_id, "close", {"reason": reason})
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return self.show(issue_id)

    def dep(self, action: str, child: str, parent: str) -> Dict[str, Any]:
        if action not in ("add", "remove"):
            raise ValueError("action must be add or remove")
        self.con.execute("BEGIN IMMEDIATE")
        try:
            if action == "add":
                self._add_dep(child, parent)
            else:
                self.con.execute("DELETE FROM deps WHERE child_id=? AND parent_id=?",
                                 (child, parent))
            self._event(child, f"dep_{action}", {"parent": parent})
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return {"child": child, "parent": parent, "action": action}

    def plan(self, nodes: Sequence[Dict[str, Any]], edges: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """A whole graph in one transaction - or nothing at all.

        ``nodes`` carry a ``key`` of the caller's choosing; an edge names either
        such a key (``to_key``) or an existing task (``to_id``). Every endpoint
        is checked before the first row is written, so a broken plan leaves the
        tracker exactly as it was.
        """
        known = {row["id"] for row in self.con.execute("SELECT id FROM issues").fetchall()}
        keys = [str(node.get("key", "")).strip() for node in nodes]
        if not keys or any(not key for key in keys):
            raise ValueError("every task of a plan needs a key")
        if len(set(keys)) != len(keys):
            raise ValueError("plan keys must be unique")
        for edge in edges:
            child = edge.get("from_key") or edge.get("from_id")
            parent = edge.get("to_key") or edge.get("to_id")
            if child not in keys and child not in known:
                raise ValueError(f"edge starts at an unknown task: {child!r}")
            if parent not in keys and parent not in known:
                raise ValueError(f"edge points at an unknown task: {parent!r}")

        stamp = now()
        self.con.execute("BEGIN IMMEDIATE")
        try:
            ids: Dict[str, str] = {}
            for node in nodes:
                key = str(node["key"]).strip()
                issue_id = self._next_id()
                ids[key] = issue_id
                self.con.execute(
                    "INSERT INTO issues(id, prefix, seq, title, description, "
                    "acceptance_criteria, status, priority, issue_type, external_ref, "
                    "created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (issue_id, self.prefix, int(issue_id.rsplit("-", 1)[-1], 36),
                     node.get("title") or key, node.get("description") or "",
                     node.get("acceptance_criteria") or node.get("acceptance"), "open",
                     int(node.get("priority") or 2), "task", node.get("external_ref"),
                     self.actor, stamp, stamp))
                self._fts(issue_id, node.get("title") or key, node.get("description") or "", None)
            for edge in edges:
                child = edge.get("from_key") or edge.get("from_id")
                parent = edge.get("to_key") or edge.get("to_id")
                self._add_dep(ids.get(child, child), ids.get(parent, parent))
            self._event(None, "plan", {"keys": keys})
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return {"ids": ids, "schema_version": 1}

    # ── reads ──────────────────────────────────────────────────────────────
    def ready(self, *, limit: Optional[int] = None, brief: bool = False) -> List[Dict[str, Any]]:
        rows = self.con.execute(
            f"""
            SELECT i.*, (SELECT COUNT(*) FROM deps d WHERE d.child_id=i.id) AS dependency_count,
                   (SELECT COUNT(*) FROM deps d WHERE d.parent_id=i.id) AS dependent_count
            FROM issues i
            WHERE i.status = 'open'
              AND NOT EXISTS (SELECT 1 FROM deps d JOIN issues p ON p.id=d.parent_id
                              WHERE d.child_id=i.id AND d.dep_type IN (?,?,?)
                                AND p.status <> 'closed')
            ORDER BY i.priority, i.created_at
            {"LIMIT ?" if limit else ""}
            """, (BLOCKING + ((limit,) if limit else ()))).fetchall()
        if brief:
            return [{"id": row["id"], "title": row["title"], "status": row["status"],
                     "priority": row["priority"], "issue_type": row["issue_type"]} for row in rows]
        return [self._shape(row) for row in rows]

    def list(self, *, all_: bool = False, status: Optional[str] = None,
             limit: Optional[int] = None, sort: str = "updated",
             reverse: bool = False, external_ref: Optional[str] = None,
             external_contains: Optional[str] = None) -> List[Dict[str, Any]]:
        where: List[str] = []
        args: List[Any] = []
        if not all_:
            where.append("i.status <> 'closed'")
        if status:
            where.append("i.status = ?")
            args.append(status)
        if external_ref:
            where.append("i.external_ref = ?")
            args.append(external_ref)
        if external_contains:
            where.append("i.external_ref LIKE ?")
            args.append(external_contains + "%")
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        order = {"updated": "i.updated_at", "created": "i.created_at",
                 "priority": "i.priority"}.get(sort, "i.updated_at")
        direction = "DESC" if reverse else "ASC"
        rows = self.con.execute(
            f"""SELECT i.*, (SELECT COUNT(*) FROM deps d WHERE d.child_id=i.id) AS dependency_count,
                       (SELECT COUNT(*) FROM deps d WHERE d.parent_id=i.id) AS dependent_count
                FROM issues i {clause} ORDER BY {order} {direction}, i.seq {direction}
                {"LIMIT ?" if limit else ""}""",
            (*args, *((limit,) if limit else ()))).fetchall()
        items = []
        for row in rows:
            item = self._shape(row)
            item["dependencies"] = self._deps_of(row["id"])
            item["dependency_count"] = len(item["dependencies"])
            items.append(item)
        return items

    def show(self, issue_id: str) -> Dict[str, Any]:
        row = self._require(issue_id)
        item = self._shape(row)
        item["dependencies"] = self._deps_of(issue_id)
        item["dependency_count"] = len(item["dependencies"])
        item["dependent_count"] = self.con.execute(
            "SELECT COUNT(*) AS n FROM deps WHERE parent_id=?", (issue_id,)).fetchone()["n"]
        return item

    def search(self, query: str, *, limit: int = 20) -> List[Dict[str, Any]]:
        rows = self.con.execute(
            "SELECT i.* FROM issues_fts f JOIN issues i ON i.id=f.id "
            "WHERE issues_fts MATCH ? ORDER BY rank LIMIT ?", (query, limit)).fetchall()
        return [self._shape(row) for row in rows]

    def counts(self) -> Dict[str, int]:
        return {row["status"]: row["n"] for row in self.con.execute(
            "SELECT status, COUNT(*) AS n FROM issues GROUP BY status")}

    def issue_ids(self) -> Iterable[str]:
        for row in self.con.execute("SELECT id FROM issues ORDER BY seq"):
            yield row["id"]
