"""The index as an MCP server: the same tool names an agent already knows.

A system that uses ``codegraph`` declares an MCP server in its config; this one
takes its place without touching the prompt: the server key is still
``codegraph``, so models see ``codegraph_search``, ``codegraph_callers`` and the
rest, and the answers come from ``core.codeindex``.

    tools:
      codegraph:
        type: mcp
        server_command: ["python", "-m", "core.codeindex.mcp", "--path", "."]

The first question builds the index if there is none; every answer states how
exact it is, so a scanner-read file never passes for a parsed one.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from .indexer import build as build_index
from . import query as index_query
from . import store

#: The project this server answers for, set from the command line before serving.
_PROJECT = Path(".").resolve()


def _connect():
    project = _PROJECT
    if not store.is_indexed(project):
        build_index(project)
    return store.open_for(project)


def _answer(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def serve(project: Path) -> None:
    from mcp.server.fastmcp import FastMCP

    global _PROJECT
    _PROJECT = project
    server = FastMCP("codegraph")

    @server.tool()
    def search(query: str, limit: int = 20, kind: Optional[str] = None) -> str:
        """Find symbols (classes, functions, methods) by name. Exact matches come first."""
        with _connect() as connection:
            return _answer(index_query.search(connection, query, limit=limit, kind=kind))

    @server.tool()
    def node(name: str, snippet: bool = True) -> str:
        """One symbol in full: where it is, its signature, its callers and callees, its source."""
        with _connect() as connection:
            found = index_query.node(connection, name, root=_PROJECT, snippet=snippet)
        return _answer(found) if found else _answer({"error": f"no symbol named {name!r}"})

    @server.tool()
    def callers(name: str, limit: int = 30) -> str:
        """Who calls this symbol: file and line of every call."""
        with _connect() as connection:
            return _answer(index_query.callers(connection, name, limit=limit))

    @server.tool()
    def callees(name: str, limit: int = 30) -> str:
        """What this symbol calls; a call with no known target says so."""
        with _connect() as connection:
            return _answer(index_query.callees(connection, name, limit=limit))

    @server.tool()
    def impact(name: str, depth: int = 2) -> str:
        """What breaks if this symbol changes: callers, then their callers, by distance."""
        with _connect() as connection:
            return _answer(index_query.impact(connection, name, depth=depth))

    @server.tool()
    def context(query: str, limit: int = 8) -> str:
        """The shape of a subsystem: the symbols a phrase names and what they touch."""
        with _connect() as connection:
            return _answer(index_query.context(connection, query, limit=limit))

    @server.tool()
    def files(prefix: str = "", limit: int = 200) -> str:
        """Files in the index, with how many symbols each holds and how it was read."""
        with _connect() as connection:
            return _answer(index_query.files(connection, prefix, limit=limit))

    @server.tool()
    def status() -> str:
        """What the index holds, how exactly it was read, and when it was built."""
        with _connect() as connection:
            return _answer(index_query.status(connection))

    @server.tool()
    def reindex(force: bool = False) -> str:
        """Build or update the index; ``force`` re-reads every file."""
        report = build_index(_PROJECT, force=force)
        return _answer({key: value for key, value in report.__dict__.items()})

    server.run()


__all__: List[str] = ["serve", "main"]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="core.codeindex as an MCP server")
    parser.add_argument("--path", default=".", help="project to index (default: current directory)")
    args = parser.parse_args(argv)
    serve(Path(args.path).resolve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
