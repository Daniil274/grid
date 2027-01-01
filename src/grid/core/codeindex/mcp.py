"""The index as an MCP server, for a client outside this process.

An agent inside a run does not need this server: its ``codegraph`` tools are
served in this process (``tools.codegraph_tools``), and both ask
``core.codeindex.answers`` for the same answers. This module is the other way to
ask - an MCP client (a CLI, another program, ``mcp_probe.py``) speaks stdio to it
and sees the tool names it always did: ``search``, ``node``, ``callers`` and the
rest, under the server key ``codegraph``.

    python -m core.codeindex.mcp --path .

An old config that declares ``codegraph`` as an MCP server
(``server_command: ["python", "-m", "core.codeindex.mcp", "--path", "."]``) still
loads, but Grid no longer starts it: the key is answered in process by the native
tools, and nothing is spawned inside the agent's container where ``core`` does
not exist (``core.codeindex.native``). Anyone who starts this server by hand
should let ``python`` mean the interpreter Grid runs in: the one on PATH is often
another installation, which cannot import ``core``.

``--path`` names the workspace. A caller that starts this server tells it the
rest of the filesystem it reaches in ``GRID_RUN_ROOTS``: the project's and the
user's spaces beside the workspace, in this server's own coordinates, so one
answer covers every space the agent can see. A server started by hand has only
its ``--path``. Grid itself no longer starts this server for an agent: its
``codegraph`` tools are function tools of the process (``tools.codegraph_tools``),
so what follows describes the server as an external client sees it.

The first question builds each root's index if there is none; every answer
states how exact it is, so a scanner-read file never passes for a parsed one.

A run that works on a device (``execution_target``, core.devices.execution) has
no such spaces: ``GRID_DEVICE_WORKDIR`` names the device's working folder as this
host can reach it - the folder itself when the node is this machine, otherwise
the server's mirror of it (``core.devices.mirror``, written by
``init_codegraph``) - and then the server answers over that folder alone. The
index is the one ``init_codegraph`` wrote, because only a run holds the node's
socket; ``reindex`` rebuilds over it, and ``GRID_DEVICE_DISPLAY_WORKDIR`` is the
device's own path, which is what every answer names. The server's own spaces
never answer for a device.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import answers
from .answers import Scope

#: The workspace this server answers for, set from the command line before serving.
_PROJECT = Path(".").resolve()

#: Every space the run that started this server reaches: its workspace first,
#: then the spaces beside it, in this server's coordinates.
ROOTS_ENV = "GRID_RUN_ROOTS"

#: The working folder of the device a client's run works on, as this host reaches
#: it - the folder itself, or the mirror of it that ``init_codegraph`` wrote. Its
#: presence means: answer over that folder only, and build nothing; an empty value
#: means the device is elsewhere and nothing here can be indexed.
DEVICE_WORKDIR_ENV = "GRID_DEVICE_WORKDIR"

#: The device's own path, as the agent knows it. What this server reads may be a
#: server-side mirror of that folder (core.devices.mirror); answers name the
#: device's path, because that is where the agent's file tools act.
DEVICE_DISPLAY_ENV = "GRID_DEVICE_DISPLAY_WORKDIR"

logger = logging.getLogger(__name__)


def device_workdir() -> Optional[str]:
    """The device's working folder when this server serves a chat on a device;
    None when the chat works here (an empty string: the folder is elsewhere)."""
    return os.environ[DEVICE_WORKDIR_ENV] if DEVICE_WORKDIR_ENV in os.environ else None


def display_workdir() -> Optional[str]:
    """The device's folder as the agent knows it - never the server's mirror of it."""
    shown = (os.environ.get(DEVICE_DISPLAY_ENV) or "").strip()
    return shown or device_workdir() or None


def mirror_meta() -> Dict[str, Any]:
    """What the mirror of the device's folder says about itself; ``{}`` here."""
    workdir = device_workdir()
    if not workdir:
        return {}
    try:
        from core.devices.mirror import read_meta

        return read_meta(workdir)
    except Exception:  # noqa: BLE001 - a mirror note is a convenience
        return {}


def _shown(root: Path) -> str:
    """How an answer names *root*: the device's path for the device's folder."""
    workdir = device_workdir()
    if workdir:
        try:
            if root == Path(workdir).resolve():
                return display_workdir() or root.as_posix()
        except OSError:
            pass
    return root.as_posix()


def _usable(named: List[str]) -> List[Path]:
    """The directories among *named* this process can open, in order, once each."""
    roots: List[Path] = []
    for name in named:
        if not name:
            continue
        try:
            root = Path(name).resolve()
        except OSError:
            continue
        if root.is_dir() and root not in roots:
            roots.append(root)
    return roots


def all_roots() -> List[Path]:
    """The roots this server answers for.

    Here: its workspace first, then the run's other spaces (``GRID_RUN_ROOTS``).
    On a device: the device's working folder and nothing else - the server's own
    spaces hold other code and never answer for a device's.
    """
    workdir = device_workdir()
    if workdir is not None:
        return _usable([workdir])
    return _usable([str(_PROJECT), *os.environ.get(ROOTS_ENV, "").split(os.pathsep)]) or [_PROJECT]


def scope_note() -> str:
    """What a device run is owed: which folder answers, where its sources came from,
    or - when nothing can answer - what to use instead."""
    workdir = device_workdir()
    if workdir is None:
        return ""
    shown = display_workdir() or workdir or "a folder this server cannot read"
    if all_roots():
        note = (
            f"answered over the working folder of the device ({shown}); "
            "the server's own spaces are not indexed for a device"
        )
        meta = mirror_meta()
        if meta.get("synced_at"):
            note += f"; the sources were mirrored from the device at {meta['synced_at']}"
            if meta.get("incomplete"):
                note += " (incomplete: the file limit was reached)"
        return note
    return (
        "an index over a device's files cannot be built here: this run works on a device, "
        f"whose files ({shown}) are not paths of this server - use file_read/grep_tool/glob_tool "
        "on the device, and init_codegraph to mirror and index them"
    )


def _graph() -> answers.Graph:
    """What this server answers over: its workspace and the run's other spaces,
    or the one folder of the device the run works on."""
    roots = all_roots()
    workdir = device_workdir()
    if workdir is not None:
        return answers.Graph(
            roots=roots,
            home=roots[0] if roots else None,
            names={roots[0]: display_workdir() or workdir} if roots else {},
            # Only a run holds the node's socket: the index here is the one it wrote.
            build=False,
            note=scope_note(),
            mirror=mirror_meta(),
        )
    return answers.Graph(roots=roots, home=_PROJECT)


@contextmanager
def _indexes() -> Iterator[Scope]:
    """Open every root's index.

    Here a root without one is built first - the first question pays for it. On a
    device nothing is built: the index is the one ``init_codegraph`` wrote over
    the device's folder, and a folder this host cannot read stays silent rather
    than answering with the server's code.
    """
    with _graph().open() as scope:
        yield scope


def _adjust(root: Path, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Answer items as the agent can use their paths (``answers.Graph.adjust``).

    The workspace's paths stay relative, as they always were; every other
    root's carry the root, so ``/user/grid/tools/...`` opens in the file tools
    instead of a workspace path that is not it. A device's folder is its own
    agent's working folder, so its paths stay relative too.
    """
    return _graph().adjust(root, items)


def _with_note(value: Any, note: str) -> Any:
    """A list answer that carries a note about the roots it could not cover."""
    return answers.with_note(value, note)


def _first_root(opened: List[Tuple[Path, Any]], name: str, ask: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """The first root that settles a name: its answer, with its paths fixed,
    and every root's candidates for a name that stayed ambiguous."""
    return answers.first_root(opened, name, ask, _adjust)


def _unresolved(name: str, candidates: List[str]) -> Dict[str, Any]:
    return answers.unresolved(name, candidates)


def _answer(value: object) -> str:
    return answers.as_json(value)


def index_status() -> Dict[str, Any]:
    """What the index of every space holds (``codegraph_status``'s answer)."""
    with _indexes() as scope:
        return answers.status(scope)


def index_reindex(force: bool = False) -> Dict[str, Any]:
    """Build or update every space's index (``codegraph_reindex``'s answer).

    On a device the sources are the mirror ``init_codegraph`` wrote
    (``core.devices.mirror``): rebuilding over it re-reads exactly the device's
    files, because that copy is what the device's code is here. Fetching the
    device's *latest* files needs the node's socket, which only a run has - so
    this says where the sources came from instead of pretending to re-sync them.
    """
    return _graph().reindex(force)


def build_server(project: Path) -> Any:
    """The ``codegraph`` server of *project*: its nine tools, not yet running.

    Built apart from :func:`serve` so a test can drive the very tools an agent
    calls, in memory, instead of re-implementing what they do.
    """
    from mcp.server.fastmcp import FastMCP

    global _PROJECT
    _PROJECT = project
    server = FastMCP("codegraph")

    @server.tool()
    def search(query: str, limit: int = 20, kind: Optional[str] = None) -> str:
        """Find symbols (classes, functions, methods) by name, in every space this run reaches. Exact matches come first."""
        with _indexes() as scope:
            return _answer(answers.search(scope, query, limit=limit, kind=kind))

    @server.tool()
    def node(name: str, snippet: bool = True) -> str:
        """One symbol in full: where it is, its signature, its callers and callees, its source."""
        with _indexes() as scope:
            return _answer(answers.node(scope, name, snippet=snippet))

    @server.tool()
    def callers(name: str, limit: int = 30) -> str:
        """Who calls this symbol: file and line of every call, from the first space that has it."""
        with _indexes() as scope:
            return _answer(answers.callers(scope, name, limit=limit))

    @server.tool()
    def callees(name: str, limit: int = 30) -> str:
        """What this symbol calls; a call with no known target says so."""
        with _indexes() as scope:
            return _answer(answers.callees(scope, name, limit=limit))

    @server.tool()
    def impact(name: str, depth: int = 2) -> str:
        """What breaks if this symbol changes: callers, then their callers, by distance."""
        with _indexes() as scope:
            return _answer(answers.impact(scope, name, depth=depth))

    @server.tool()
    def context(query: str, limit: int = 8) -> str:
        """The shape of a subsystem, across every space this run reaches: the symbols a phrase names and what they touch."""
        with _indexes() as scope:
            return _answer(answers.context(scope, query, limit=limit))

    @server.tool()
    def files(prefix: str = "", limit: int = 200) -> str:
        """Files in the index of every space, with how many symbols each holds and how it was read."""
        with _indexes() as scope:
            return _answer(answers.files(scope, prefix, limit=limit))

    @server.tool()
    def status() -> str:
        """What the index of every space holds, how exactly it was read, and when it was built."""
        return _answer(index_status())

    @server.tool()
    def reindex(force: bool = False) -> str:
        """Build or update the index of every space; ``force`` re-reads every file."""
        return _answer(index_reindex(force))

    return server


def serve(project: Path) -> None:
    """Run the ``codegraph`` server over *project* until the client stops it."""
    build_server(project).run()


__all__ = [
    "DEVICE_DISPLAY_ENV",
    "DEVICE_WORKDIR_ENV",
    "ROOTS_ENV",
    "Scope",
    "all_roots",
    "build_server",
    "device_workdir",
    "display_workdir",
    "index_reindex",
    "index_status",
    "main",
    "mirror_meta",
    "scope_note",
    "serve",
]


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
