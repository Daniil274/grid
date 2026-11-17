"""Which tracker executor a project uses - and never a silent switch of data.

The rule is deliberately conservative: a project that already has a bd tracker
keeps using it until it is migrated on purpose. The native tracker serves the
projects that ask for it, so enabling it cannot change what an existing project
means.

``GRID_TRACKER_BACKEND``:

* ``bd`` (default) - unchanged behaviour: every command goes to bd;
* ``native``      - every command goes to the SQLite tracker;
* ``auto``        - native where the native tracker already is (or where no
                    tracker exists yet), bd where ``.beads`` is.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import store

BACKEND_ENV = "GRID_TRACKER_BACKEND"
MODES = ("bd", "native", "auto")
#: An empty project is the one place ``auto`` may start a native tracker.
DEFAULT_MODE = "bd"


def mode() -> str:
    """The configured mode; an unknown value falls back to the default."""
    value = (os.environ.get(BACKEND_ENV) or DEFAULT_MODE).strip().lower()
    return value if value in MODES else DEFAULT_MODE


def present(directory: str | Path) -> bool:
    """Whether *directory* has a tracker of either kind."""
    path = Path(directory)
    return store.is_native(path) or (path / ".beads").is_dir()


def has_bd(directory: str | Path) -> bool:
    return (Path(directory) / ".beads").is_dir()


def use_native(directory: str | Path) -> bool:
    """Whether this project's commands go to the native tracker."""
    current = mode()
    if current == "native":
        return True
    if current == "bd":
        return False
    path = Path(directory)
    if store.is_native(path):
        return True
    # A bd project stays bd until someone migrates it; a bare directory starts native.
    return not has_bd(path)


def workdir(directory: str | Path) -> Path:
    """Where tracker-side helper files (a plan graph, the export) belong."""
    path = Path(directory)
    if store.is_native(path) or not has_bd(path):
        return path / store.TRACKER_DIR
    return path / ".beads"


def problem() -> str | None:
    """Why no tracker can run here at all - kept for the health report."""
    try:
        import sqlite3  # noqa: F401
    except Exception as exc:  # pragma: no cover - sqlite3 ships with Python
        return f"sqlite3 is unavailable: {exc}"
    return None
