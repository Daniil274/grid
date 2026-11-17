"""Fill a tool's need from the best executor this machine has.

A tool is a contract - a name, a schema, a meaning. How it is carried out is a
*backend*: an implementation with its own price and its own reasons to be
unavailable. This package keeps the two apart, so a tool stops depending on one
external program or service being installed:

* ``native``   - in this process: SQLite, tree-sitter, dulwich, PyAV;
* ``platform`` - an adapter of the operating system: UIA, AX, AT-SPI, sandbox;
* ``external`` - a program or service that may be there: bd, codegraph, SearXNG,
  git, ffmpeg, Docker;
* ``remote``   - a device or the server, reached over its own channel.

A tool module declares its backends next to itself and registers them once::

    from core.tool_backends import Backend, register

    _NATIVE = Backend(tool="beads_create", name="sqlite", kind="native",
                      probe=_sqlite_problem, call=commands.execute)
    _BD = Backend(tool="beads_create", name="bd", kind="external",
                  probe=_bd_problem, call=commands.bd_execute)
    register(_NATIVE, _BD)

Then it runs with :func:`call`, which walks the resolved chain and moves on only
when a backend says it cannot do the work (:class:`BackendUnavailable`); every
other error belongs to the caller, and a write is never silently retried by a
second backend.

The order is: an explicit choice (``GRID_TOOL_BACKEND=beads_create:sqlite``),
then native, platform, external, remote, then the lower ``cost``. Probes are
cheap and offline by contract (``shutil.which``, ``find_spec``, a file check):
they must not reach the network or block - that is what makes a startup health
report possible.
"""

from .contract import Backend, Resolution
from .errors import BackendUnavailable, NoBackend
from .registry import (
    backends,
    call,
    describe,
    preferred,
    register,
    reset,
    resolve,
)

__all__ = [
    "Backend",
    "BackendUnavailable",
    "NoBackend",
    "Resolution",
    "backends",
    "call",
    "describe",
    "preferred",
    "register",
    "reset",
    "resolve",
]
