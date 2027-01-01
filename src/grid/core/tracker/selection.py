"""Where a project's tracker is - and the fact that there is only one kind.

The tracker is built in: ``core.tracker`` answers every command in process,
from one SQLite file per project. There is no second executor to choose
between, so a project cannot change meaning when a program is installed or
missing, and the tools behave the same on every device and OS.

An old project keeps its data: :mod:`core.tracker.export` imports a legacy
JSONL export into the built-in tracker, identifiers and timestamps intact.
"""

from __future__ import annotations

from pathlib import Path

from . import store

#: An empty project is the one place a tracker may start without a migration.
DEFAULT_PREFIX = "grid"


def present(directory: str | Path) -> bool:
    """Whether *directory* already has a tracker with tasks in it."""
    return store.is_native(directory)


def use_native(directory: str | Path) -> bool:
    """Kept for callers that ask; the answer is the platform, not a setting."""
    return True


def workdir(directory: str | Path) -> Path:
    """Where tracker-side helper files (a plan graph, the export) belong."""
    return Path(directory) / store.TRACKER_DIR


def legacy_export(directory: str | Path) -> Path | None:
    """The JSONL file an old tracker left for the importer, when there is one."""
    path = Path(directory) / ".beads" / store.LEGACY_EXPORT
    return path if path.is_file() else None


def problem() -> str | None:
    """Why no tracker can run here at all - kept for the health report."""
    try:
        import sqlite3  # noqa: F401
    except Exception as exc:  # pragma: no cover - sqlite3 ships with Python
        return f"sqlite3 is unavailable: {exc}"
    return None
