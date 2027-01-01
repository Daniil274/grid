"""Шим совместимости: пакет ``grid_control`` физически лежит в ``apps/cli/grid_control``."""
from __future__ import annotations

from pathlib import Path

_REAL = Path(__file__).resolve().parent.parent / "apps" / "cli" / "grid_control"
if _REAL.is_dir():
    __path__ = [str(_REAL)]
    _INIT = _REAL / "__init__.py"
    __file__ = str(_INIT)
    exec(compile(_INIT.read_text(encoding="utf-8"), str(_INIT), "exec"), globals())
