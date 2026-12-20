"""The nine questions the code graph answers, with no server around them.

``core.codeindex.mcp`` serves them over MCP to a client outside this process;
the tools of a run (``tools.codegraph_tools``) serve the same answers to an
agent inside it. Both ask here, so one question has one answer however it
arrives, and the two ways of asking cannot drift apart.

A caller says what may answer and how:

* :attr:`Graph.roots` - the spaces a run reaches, or the one folder of a device;
* :attr:`Graph.home` - where the agent's own file tools start: paths in that
  root stay relative, every other root's carry the root, so an answer opens
  where the agent's tools act;
* :attr:`Graph.names` - how a root is named in an answer (a device's folder is
  named as the device knows it, never as this server's copy of it);
* :attr:`Graph.build` - whether a missing index may be built here, or only read:
  a device's folder is indexed by ``init_codegraph``, which alone holds the
  node's socket, so a question never starts one over a path it only guessed;
* :attr:`Graph.note` and :attr:`Graph.mirror` - what the caller knows about the
  sources (a device's copy has a time and a file count), which an answer says.

Nothing here reads the environment, a factory or a config: the caller has
already decided what answers, and this module only asks the index.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from . import query as index_query
from . import shared, store

logger = logging.getLogger(__name__)

#: What a missing index means in an answer, when the caller may not build one.
_UNBUILDABLE = "a device's index is written by init_codegraph"


@dataclass
class Graph:
    """What one set of answers may read: the roots, their names, their indexes."""

    #: Every root this graph answers over, in the order a name is settled in.
    roots: List[Path]
    #: Where the agent's own tools start; None when no root is the agent's own.
    home: Optional[Path] = None
    #: How an answer names a root; a root that is absent is named by its own path.
    names: Mapping[Path, str] = field(default_factory=dict)
    #: Whether a root without an index is indexed here, or only read.
    build: bool = True
    #: What this answer could not cover, known to the caller (a device's scope).
    note: str = ""
    #: What the sources of this graph are, when they are a copy: ``synced_at``,
    #: ``files``, ``incomplete`` (``core.devices.mirror``).
    mirror: Mapping[str, Any] = field(default_factory=dict)

    def shown(self, root: Path) -> str:
        """How an answer names *root*."""
        return self.names.get(root) or root.as_posix()

    def adjust(self, root: Path, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Answer items as the agent can open their paths.

        In the agent's own root they stay relative, as they always were; every
        other root's carry the root, so ``/project/grid/tools/x.py`` opens in
        the file tools instead of a workspace path that is not it.
        """
        if self.home is not None and root == self.home:
            return items
        prefix = root.as_posix()
        for item in items:
            if item.get("path"):
                item["path"] = f"{prefix}/{item['path']}"
        return items

    @contextmanager
    def open(self) -> Iterator["Scope"]:
        """Open every root's index; a root without one is built first where allowed."""
        scope = Scope(self)
        try:
            for root in self.roots:
                try:
                    if not store.is_indexed(root):
                        if not self.build:
                            scope.missing.append(root)
                            continue
                        # The build running here for this index, if any: a
                        # question asked while an auto-run prepares the same
                        # space waits for that build instead of writing a
                        # second one.
                        shared.result(shared.start(root))
                    scope.opened.append((root, store.open_for(root)))
                except Exception as exc:  # noqa: BLE001 - one busy root must not fail the answer
                    scope.busy.append(root)
                    logger.warning("The code index of %s is busy: %s", root, exc)
            yield scope
        finally:
            for _root, connection in scope.opened:
                connection.close()

    def reindex(self, force: bool = False) -> Dict[str, Any]:
        """Build or update every root's index: ``codegraph_reindex``'s answer.

        A root this caller may not index (a device's folder) is skipped unless
        ``init_codegraph`` already wrote an index there: rebuilding over that is
        a real build of the same sources, but starting one over a path this
        host only guessed would answer for the wrong code.
        """
        spaces: List[Dict[str, Any]] = []
        busy: List[str] = []
        skipped: List[str] = []
        for root in self.roots:
            if not self.build and not store.is_indexed(root):
                skipped.append(self.shown(root))
                continue
            try:
                report, _status = shared.result(shared.start(root, force=force))
            except Exception as exc:  # noqa: BLE001 - one busy root must not fail the answer
                busy.append(self.shown(root))
                logger.warning("Reindexing %s failed: %s", root, exc)
                continue
            if report is None:
                # Another process holds the index's write lock: its build is
                # not this process's to join, and this answer says so.
                busy.append(self.shown(root))
                continue
            spaces.append({"root": self.shown(root), **dict(report.__dict__)})
        answer: Dict[str, Any] = {"spaces": spaces}
        if busy:
            answer["busy"] = busy
        if skipped:
            answer["skipped"] = skipped
        note = ""
        if self.mirror.get("synced_at"):
            answer["mirror"] = {
                "synced_at": self.mirror.get("synced_at"),
                "files": self.mirror.get("files"),
                "incomplete": bool(self.mirror.get("incomplete")),
            }
            note = (
                "the index was rebuilt from the sources mirrored at "
                f"{self.mirror.get('synced_at')}; call init_codegraph in the run to fetch "
                "the device's latest files"
            )
        if self.note:
            note = f"{self.note}; {note}" if note else self.note
        if note:
            answer["note"] = note
        return answer


@dataclass
class Scope:
    """The indexes one answer reads, and the roots it could not read."""

    graph: Graph
    #: (root, connection) of every index this answer reads.
    opened: List[Tuple[Path, Any]] = field(default_factory=list)
    #: Another run is still writing these; the answer says so instead of "empty".
    busy: List[Path] = field(default_factory=list)
    #: No index here, and this caller never builds one (a device's folder).
    missing: List[Path] = field(default_factory=list)

    def shown(self, root: Path) -> str:
        return self.graph.shown(root)

    def adjust(self, root: Path, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return self.graph.adjust(root, items)

    def note(self, note: str = "") -> str:
        """*note*, plus what this answer could not cover."""
        if self.busy:
            extra = "still indexing: " + ", ".join(self.shown(root) for root in self.busy)
            note = f"{note}; {extra}" if note else extra
        if self.missing:
            where = ", ".join(self.shown(root) for root in self.missing)
            extra = f"not indexed yet: {where} - {_UNBUILDABLE if not self.graph.build else 'call init_codegraph'}"
            note = f"{note}; {extra}" if note else extra
        if self.graph.note:
            note = f"{note}; {self.graph.note}" if note else self.graph.note
        return note

    def json(self, value: Any) -> str:
        """One answer as an agent (or an MCP client) reads it."""
        return as_json(value)


def as_json(value: Any) -> str:
    """One answer, as both askers receive it: the same text either way."""
    return json.dumps(value, ensure_ascii=False, indent=2)


def with_note(value: Any, note: str) -> Any:
    """A list answer that carries a note about the roots it could not cover."""
    if not note:
        return value
    if isinstance(value, dict):
        answer = dict(value)
        answer.setdefault("note", note)
        return answer
    return {"items": value, "note": note}


def unresolved(name: str, candidates: List[str]) -> Dict[str, Any]:
    """The answer to a name that did not settle to one symbol."""
    if candidates:
        return {
            "symbol": name,
            "items": [],
            "note": f"ambiguous: {len(candidates)} symbols are named {name!r}; ask by a qualified name",
            "candidates": candidates,
        }
    return {"symbol": name, "items": [], "note": f"no symbol named {name!r} in the index", "candidates": []}


def first_root(
    opened: List[Tuple[Path, Any]], name: str, ask: Any, adjust: Any
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """The first root that settles a name: its answer, with its paths fixed,
    and every root's candidates for a name that stayed ambiguous."""
    answer: Optional[Dict[str, Any]] = None
    candidates: List[str] = []
    for root, connection in opened:
        row, others = index_query._resolve_many(connection, name)
        if row is not None:
            answer = ask(connection)
            adjust(root, answer["items"])
            break
        candidates.extend(other["qualname"] for other in others)
    return answer, list(dict.fromkeys(candidates))


# -- the questions -------------------------------------------------------------------------
def search(scope: Scope, query: str, limit: int = 20, kind: Optional[str] = None) -> Any:
    """Symbols (classes, functions, methods) by name, across every root."""
    found: List[Dict[str, Any]] = []
    for root, connection in scope.opened:
        found.extend(scope.adjust(root, index_query.search(connection, query, limit=limit, kind=kind)))
    return with_note(found, scope.note())


def node(scope: Scope, name: str, snippet: bool = True) -> Dict[str, Any]:
    """One symbol in full: where it is, its calls both ways, its source."""
    found: Optional[Dict[str, Any]] = None
    also: List[str] = []
    for root, connection in scope.opened:
        detailed = index_query.node(connection, name, root=root, snippet=snippet, limit=30)
        if detailed is None:
            continue
        if found is None:
            found = scope.adjust(root, [detailed])[0]
        elif detailed["qualname"] == found["qualname"]:
            also.append(scope.shown(root))
    note = scope.note()
    if found is None:
        return with_note({"error": f"no symbol named {name!r}"}, note)
    if also:
        found["also_indexed"] = also
    if note:
        found["note"] = note
    return found


def callers(scope: Scope, name: str, limit: int = 30) -> Dict[str, Any]:
    """Who calls a symbol, from the first root that has it."""
    answer, candidates = first_root(
        scope.opened, name, lambda connection: index_query.callers(connection, name, limit=limit), scope.adjust)
    if answer is None:
        return with_note(unresolved(name, candidates), scope.note())
    answer["note"] = scope.note(answer.get("note", ""))
    return answer


def callees(scope: Scope, name: str, limit: int = 30) -> Dict[str, Any]:
    """What a symbol calls; a call with no known target is listed as unresolved."""
    answer, candidates = first_root(
        scope.opened, name, lambda connection: index_query.callees(connection, name, limit=limit), scope.adjust)
    if answer is None:
        return with_note(unresolved(name, candidates), scope.note())
    answer["note"] = scope.note(answer.get("note", ""))
    return answer


def impact(scope: Scope, name: str, depth: int = 2) -> Dict[str, Any]:
    """Everything that reaches this symbol's callers, up to *depth* steps away."""
    answer, candidates = first_root(
        scope.opened, name, lambda connection: index_query.impact(connection, name, depth=depth), scope.adjust)
    if answer is None:
        return with_note(unresolved(name, candidates), scope.note())
    answer["note"] = scope.note(answer.get("note", ""))
    return answer


def context(scope: Scope, query: str, limit: int = 8) -> Dict[str, Any]:
    """The shape of a subsystem: the symbols a phrase names and what they touch."""
    symbols: List[Dict[str, Any]] = []
    terms: List[str] = []
    for root, connection in scope.opened:
        shape = index_query.context(connection, query, limit=limit)
        terms = terms or shape.get("terms", [])
        symbols.extend(scope.adjust(root, shape["symbols"]))
    note = scope.note()
    files: Dict[str, int] = {}
    for symbol in symbols:
        files[symbol["path"]] = files.get(symbol["path"], 0) + 1
    if not symbols:
        note = note + "; " if note else ""
        note += "no symbol matches these terms; try a name from the code"
    return {
        "query": query,
        "terms": terms,
        "symbols": symbols,
        "files": sorted(files.items(), key=lambda item: -item[1]),
        "note": note,
    }


def files(scope: Scope, prefix: str = "", limit: int = 200) -> Any:
    """Files in the index with how much of each was read."""
    listed: List[Dict[str, Any]] = []
    for root, connection in scope.opened:
        listed.extend(scope.adjust(root, index_query.files(connection, prefix, limit=limit)))
    return with_note(listed[:limit], scope.note())


def status(scope: Scope) -> Dict[str, Any]:
    """What the index of every root holds, how exactly it was read, and when."""
    answer: Dict[str, Any] = {
        "spaces": [
            {"root": scope.shown(root), **index_query.status(connection)}
            for root, connection in scope.opened
        ]
    }
    if scope.busy:
        answer["busy"] = [scope.shown(root) for root in scope.busy]
    if scope.missing:
        answer["not_indexed"] = [scope.shown(root) for root in scope.missing]
    note = scope.note()
    if note:
        answer["note"] = note
    return answer


__all__ = [
    "Graph",
    "Scope",
    "as_json",
    "callees",
    "callers",
    "context",
    "files",
    "first_root",
    "impact",
    "node",
    "search",
    "status",
    "unresolved",
    "with_note",
]
