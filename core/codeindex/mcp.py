"""The index as an MCP server: the same tool names an agent already knows.

A system that uses ``codegraph`` declares an MCP server in its config; this one
takes its place without touching the prompt: the server key is still
``codegraph``, so models see ``codegraph_search``, ``codegraph_callers`` and
the rest, and the answers come from ``core.codeindex``.

    tools:
      codegraph:
        type: mcp
        server_command: ["python", "-m", "core.codeindex.mcp", "--path", "."]

The config names no ``add_working_directory``: ``--path`` is the only path this
server takes, and the working-directory argument that flag appends made it exit
at once with ``unrecognized arguments``. ``python`` here means the interpreter
Grid runs in (core.factory.mcp), not whatever answers to that name on PATH.

``--path`` names the workspace. The run that starts this server tells it the
rest of the filesystem it reaches in ``GRID_RUN_ROOTS`` (core.factory.mcp): the
project's and the user's spaces beside the workspace, in this server's own
coordinates, so one answer covers every space the agent can see. A server
started by hand has only its ``--path``.

The first question builds each root's index if there is none; every answer
states how exact it is, so a scanner-read file never passes for a parsed one.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import query as index_query
from . import store
from .indexer import build as build_index

#: The workspace this server answers for, set from the command line before serving.
_PROJECT = Path(".").resolve()

#: Every space the run that started this server reaches (core.factory.mcp):
#: its workspace first, then the spaces beside it, in this server's coordinates.
ROOTS_ENV = "GRID_RUN_ROOTS"

logger = logging.getLogger(__name__)


def all_roots() -> List[Path]:
    """The roots this server answers for: its workspace first, then the run's
    other spaces (``GRID_RUN_ROOTS``), each only while it is a directory this
    process can open."""
    roots: List[Path] = []
    for named in [str(_PROJECT), *os.environ.get(ROOTS_ENV, "").split(os.pathsep)]:
        if not named:
            continue
        try:
            root = Path(named).resolve()
        except OSError:
            continue
        if root.is_dir() and root not in roots:
            roots.append(root)
    return roots or [_PROJECT]


@contextmanager
def _indexes() -> Iterator[Tuple[List[Tuple[Path, Any]], List[Path]]]:
    """Open every root's index, building the ones that do not exist yet.

    A root another run is still writing is skipped and reported, never answered
    as if it were empty: "nobody calls this" would be a lie.
    """
    opened: List[Tuple[Path, Any]] = []
    busy: List[Path] = []
    try:
        for root in all_roots():
            try:
                if not store.is_indexed(root):
                    build_index(root)
                opened.append((root, store.open_for(root)))
            except Exception as exc:  # noqa: BLE001 - one busy root must not fail the answer
                busy.append(root)
                logger.warning("The code index of %s is busy: %s", root, exc)
        yield opened, busy
    finally:
        for _root, connection in opened:
            connection.close()


def _adjust(root: Path, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Answer items as the agent can use their paths.

    The workspace's paths stay relative, as they always were; every other
    root's carry the root, so ``/user/grid/tools/...`` opens in the file tools
    instead of a workspace path that is not it.
    """
    if root == _PROJECT:
        return items
    for item in items:
        if item.get("path"):
            item["path"] = f"{root.as_posix()}/{item['path']}"
    return items


def _busy_note(busy: List[Path], note: str = "") -> str:
    """A note about the roots that could not be asked, appended to a truth."""
    if not busy:
        return note
    extra = "still indexing: " + ", ".join(root.as_posix() for root in busy)
    return f"{note}; {extra}" if note else extra


def _first_root(opened: List[Tuple[Path, Any]], name: str, ask: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """The first root that settles a name: its answer, with its paths fixed,
    and every root's candidates for a name that stayed ambiguous."""
    answer: Optional[Dict[str, Any]] = None
    candidates: List[str] = []
    for root, connection in opened:
        row, others = index_query._resolve_many(connection, name)
        if row is not None:
            answer = ask(connection)
            _adjust(root, answer["items"])
            break
        candidates.extend(other["qualname"] for other in others)
    return answer, list(dict.fromkeys(candidates))


def _unresolved(name: str, candidates: List[str]) -> Dict[str, Any]:
    if candidates:
        return {
            "symbol": name,
            "items": [],
            "note": f"ambiguous: {len(candidates)} symbols are named {name!r}; ask by a qualified name",
            "candidates": candidates,
        }
    return {"symbol": name, "items": [], "note": f"no symbol named {name!r} in the index", "candidates": []}


def _answer(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def serve(project: Path) -> None:
    from mcp.server.fastmcp import FastMCP

    global _PROJECT
    _PROJECT = project
    server = FastMCP("codegraph")

    @server.tool()
    def search(query: str, limit: int = 20, kind: Optional[str] = None) -> str:
        """Find symbols (classes, functions, methods) by name, in every space this run reaches. Exact matches come first."""
        with _indexes() as (opened, busy):
            found: List[Dict[str, Any]] = []
            for root, connection in opened:
                found.extend(_adjust(root, index_query.search(connection, query, limit=limit, kind=kind)))
        return _answer(found)

    @server.tool()
    def node(name: str, snippet: bool = True) -> str:
        """One symbol in full: where it is, its signature, its callers and callees, its source."""
        with _indexes() as (opened, busy):
            found: Optional[Dict[str, Any]] = None
            also: List[str] = []
            for root, connection in opened:
                detailed = index_query.node(connection, name, root=root, snippet=snippet, limit=30)
                if detailed is None:
                    continue
                if found is None:
                    found = _adjust(root, [detailed])[0]
                elif detailed["qualname"] == found["qualname"]:
                    also.append(root.as_posix())
            if found is None:
                return _answer({"error": f"no symbol named {name!r}"})
            if also:
                found["also_indexed"] = also
            if busy:
                found["note"] = _busy_note(busy)
        return _answer(found)

    @server.tool()
    def callers(name: str, limit: int = 30) -> str:
        """Who calls this symbol: file and line of every call, from the first space that has it."""
        with _indexes() as (opened, busy):
            answer, candidates = _first_root(
                opened, name, lambda connection: index_query.callers(connection, name, limit=limit))
            if answer is None:
                return _answer(_unresolved(name, candidates))
            answer["note"] = _busy_note(busy, answer.get("note", ""))
        return _answer(answer)

    @server.tool()
    def callees(name: str, limit: int = 30) -> str:
        """What this symbol calls; a call with no known target says so."""
        with _indexes() as (opened, busy):
            answer, candidates = _first_root(
                opened, name, lambda connection: index_query.callees(connection, name, limit=limit))
            if answer is None:
                return _answer(_unresolved(name, candidates))
            answer["note"] = _busy_note(busy, answer.get("note", ""))
        return _answer(answer)

    @server.tool()
    def impact(name: str, depth: int = 2) -> str:
        """What breaks if this symbol changes: callers, then their callers, by distance."""
        with _indexes() as (opened, busy):
            answer, candidates = _first_root(
                opened, name, lambda connection: index_query.impact(connection, name, depth=depth))
            if answer is None:
                return _answer(_unresolved(name, candidates))
            answer["note"] = _busy_note(busy, answer.get("note", ""))
        return _answer(answer)

    @server.tool()
    def context(query: str, limit: int = 8) -> str:
        """The shape of a subsystem, across every space this run reaches: the symbols a phrase names and what they touch."""
        symbols: List[Dict[str, Any]] = []
        terms: List[str] = []
        with _indexes() as (opened, busy):
            for root, connection in opened:
                shape = index_query.context(connection, query, limit=limit)
                terms = terms or shape.get("terms", [])
                symbols.extend(_adjust(root, shape["symbols"]))
        files: Dict[str, int] = {}
        for symbol in symbols:
            files[symbol["path"]] = files.get(symbol["path"], 0) + 1
        note = "" if symbols else "no symbol matches these terms; try a name from the code"
        return _answer({
            "query": query,
            "terms": terms,
            "symbols": symbols,
            "files": sorted(files.items(), key=lambda item: -item[1]),
            "note": _busy_note(busy, note),
        })

    @server.tool()
    def files(prefix: str = "", limit: int = 200) -> str:
        """Files in the index of every space, with how many symbols each holds and how it was read."""
        with _indexes() as (opened, busy):
            listed: List[Dict[str, Any]] = []
            for root, connection in opened:
                listed.extend(_adjust(root, index_query.files(connection, prefix, limit=limit)))
        return _answer(listed[:limit])

    @server.tool()
    def status() -> str:
        """What the index of every space holds, how exactly it was read, and when it was built."""
        with _indexes() as (opened, busy):
            answer: Dict[str, Any] = {
                "spaces": [
                    {"root": root.as_posix(), **index_query.status(connection)}
                    for root, connection in opened
                ]
            }
            if busy:
                answer["busy"] = [root.as_posix() for root in busy]
        return _answer(answer)

    @server.tool()
    def reindex(force: bool = False) -> str:
        """Build or update the index of every space; ``force`` re-reads every file."""
        spaces: List[Dict[str, Any]] = []
        busy: List[str] = []
        for root in all_roots():
            try:
                report = build_index(root, force=force)
            except Exception as exc:  # noqa: BLE001 - one busy root must not fail the answer
                busy.append(root.as_posix())
                logger.warning("Reindexing %s failed: %s", root, exc)
                continue
            spaces.append({"root": root.as_posix(), **dict(report.__dict__)})
        answer: Dict[str, Any] = {"spaces": spaces}
        if busy:
            answer["busy"] = busy
        return _answer(answer)

    server.run()


__all__ = ["ROOTS_ENV", "all_roots", "serve", "main"]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="core.codeindex as an MCP server")
    parser.add_argument(
        "--path", default=".",
        help="workspace to index (default: current directory); GRID_RUN_ROOTS adds the run's other spaces")
    args = parser.parse_args(argv)
    serve(Path(args.path).resolve())
    return 0


if __name__ == "__main__":
    sys.exit(main())