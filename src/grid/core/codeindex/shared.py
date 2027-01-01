"""One build of one index at a time, whoever in this process asks for it.

An index is a file of a space, and a space is reached by more than one caller:
an auto-run prepares the index before the model is first asked while a person's
session calls ``init_codegraph`` for the same folder, a second chat starts its
own preparation a moment later, and the first question of a run builds an index
that was never built. Each of them used to start its own build of the same
SQLite file - the same files read and written twice, and a writer waiting for
the other's lock.

So a build lives here, keyed by the index file itself (the root resolved, its
``.grid/codeindex.db``), and a caller either starts it or joins the one already
running. Joining includes the set of spaces a caller named: two calls that
overlap in one space share that space's build and build only the rest. A caller
that stops waiting - its budget ended - does not stop the build: it is a plain
worker thread, and the next call reads what it wrote.

Across processes there is nothing to join. Another server's or a CLI run's build
of the same index is visible only as SQLite's write lock on that file, so this
module can say that the lock was held at the moment it looked (a non-blocking
probe, then no longer than SQLite's own timeout on the index) and wait for it,
but it cannot
take that build over, break its lock or read half of it. A probe is a look at
one instant, not proof of who holds the lock or that a build is running; every
message here keeps that distinction, and "waiting for the lock" is not
"building".

``stage`` is what a caller is told a build is doing - waiting for a free worker,
reading the sources, reading the status, and (only when a caller is about to
report that it waited too long) that the index's write lock is held - so a
timeout says where the time went instead of only that it ended. It is a last
observation, not a promise: the lock probe looks at one instant and a lock it
sees can belong to another process, to another connection here, or be gone the
moment after, so it is named as what was seen, never as proof of a build.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from . import query, store

logger = logging.getLogger(__name__)

#: What a build is doing, as a caller is told it.
QUEUED = "waiting for a free build thread in this process"
BUSY = "waiting for the index's write lock, which another writer held"
READING = "reading source files and writing the index"
STATUS = "reading the index status"


def _workers() -> int:
    try:
        return max(1, int(os.environ.get("GRID_CODEINDEX_WORKERS", 2)))
    except ValueError:
        return 2


_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()
_jobs_lock = threading.Lock()
_jobs: Dict[str, "Build"] = {}


def _pool() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            # Builds of different indexes may run at once; one index never twice.
            # A pool of its own keeps a long build out of the server's default
            # executor and out of the slots every tool of a user shares.
            _executor = ThreadPoolExecutor(
                max_workers=_workers(), thread_name_prefix="grid-codeindex"
            )
        return _executor


class Build:
    """One build of one index, shared by every caller in this process.

    ``stage`` is what the worker last reported. It is written by the worker
    thread and read by callers; a string assignment is atomic, and a caller
    only uses it for a message, so no lock is worth the contention.
    """

    def __init__(self, root: Path, force: bool = False) -> None:
        self.root = root
        self.force = force
        self.key = str(store.index_path(root))
        self.started = time.monotonic()
        self.stage = QUEUED
        #: The worker's future; the placeholder is replaced in :func:`start`,
        #: before the build is published to any other caller.
        self.future: Future = Future()

    @property
    def seconds(self) -> float:
        return time.monotonic() - self.started

    def describe(self) -> str:
        """The stage, and how long this build has been running."""
        return f"{self.stage} ({self.seconds:.1f} s)"


def start(root: str | Path, *, force: bool = False) -> Build:
    """The build of *root*'s index: the one already running here, or a new one.

    Keyed by the index file, so callers that name the same space differently -
    a relative path, a symlink, a run whose roots list it among others - share
    one build.
    """
    root = Path(root).resolve()
    key = str(store.index_path(root))
    while True:
        with _jobs_lock:
            job = _jobs.get(key)
            if job is None or job.future.done():
                job = Build(root, force=force)
                job.future = _pool().submit(_run, job)
                _jobs[key] = job
                break
            if job.force or not force:
                return job
            running = job
        # A forced rebuild asked while a lighter build of the same index runs:
        # wait for that one to finish, then run the forced one - two writers on
        # one index would only take turns failing on SQLite's lock.
        try:
            running.future.result()
        except Exception:  # noqa: BLE001 - its failure is for its own callers
            pass
    # Registered outside the lock on purpose. A build can finish between the
    # submit above and this line; ``add_done_callback`` on a finished future
    # then runs the callback right here, in this thread, and ``_forget`` takes
    # the very same non-reentrant ``_jobs_lock`` - under it, that is a deadlock
    # of this caller. Publishing first and registering here keeps the lock
    # free, and ``_forget``'s identity check keeps an already replaced job from
    # removing the one that replaced it.
    job.future.add_done_callback(lambda _done, key=key, job=job: _forget(key, job))
    return job


def _forget(key: str, job: Build) -> None:
    with _jobs_lock:
        if _jobs.get(key) is job:
            _jobs.pop(key, None)


def in_flight() -> Tuple[Tuple[str, str], ...]:
    """(index file, stage) of every build running in this process right now."""
    with _jobs_lock:
        return tuple((key, job.stage) for key, job in _jobs.items())


def write_locked(root: Path) -> bool:
    """Whether another connection holds this index's write lock right now.

    A non-blocking probe (``timeout=0``): it neither creates the index nor
    writes to it, and it names the one thing another process can be seen doing
    here. It is a look at this instant, never a promise for the build that
    follows.
    """
    path = store.index_path(root)
    if not path.is_file():
        return False
    try:
        connection = sqlite3.connect(
            f"{path.as_uri()}?mode=rw", uri=True, timeout=0, isolation_level=None
        )
    except sqlite3.Error:
        return False
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError as exc:
        text = str(exc).lower()
        return "lock" in text or "busy" in text
    finally:
        connection.close()


def _run(job: Build) -> Tuple[Any, Any]:
    """Build one index and read what it holds; ``(None, None)`` when another
    writer holds the index's write lock - SQLite refusing at once or its own
    timeout running out, either way a lock this process cannot join."""
    # Imported here, not when this module is imported: the build a caller sees
    # is the one ``core.codeindex.build`` names now.
    from . import build as build_index

    # The stage follows what the build itself does. The write lock is not
    # probed here: a look at this instant cannot stand for the whole build, and
    # a lock held by another connection here (``open_for`` writes its row)
    # would label a build that then runs against a free index.
    job.stage = READING
    try:
        report = build_index(job.root, force=True) if job.force else build_index(job.root)
        job.stage = STATUS
        with store.open_for(job.root) as connection:
            status = query.status(connection)
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc).lower():
            raise
        job.stage = BUSY
        # Another connection or process holds this index's write lock, or its
        # lock outlived it: SQLite either refused outright or waited out its
        # own timeout. That build is not this process's to join - nothing here
        # breaks the other writer's lock; a later call reads the index.
        logger.warning(
            "CodeGraph: the index of %s is locked by another writer: %s", job.root, exc
        )
        return None, None
    return report, status


def result(job: Build, timeout: Optional[float] = None) -> Tuple[Any, Any]:
    """The build's ``(report, status)``, joining it; ``TimeoutError`` when the
    wait ends first - the build itself keeps running."""
    return job.future.result(timeout)


async def result_within(job: Build, timeout: float) -> Tuple[Any, Any]:
    """Await the shared build for *timeout* seconds; a timeout leaves it running.

    The build lives in a worker thread and outlives every caller, so the wait
    is a plain poll of its future: no asyncio wait is attached to it, and a
    caller that stops waiting (or a loop that closes under it) can reach
    neither the build nor its other callers.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while not job.future.done():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        await asyncio.sleep(min(0.02, remaining))
    return job.future.result()
