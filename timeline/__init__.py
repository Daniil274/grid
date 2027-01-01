"""Шим совместимости: пакет ``timeline`` физически лежит в ``apps/cli/timeline``."""
from __future__ import annotations

from pathlib import Path

_REAL = Path(__file__).resolve().parent.parent / "apps" / "cli" / "timeline"
if _REAL.is_dir():
    __path__ = [str(_REAL)]
    _INIT = _REAL / "__init__.py"
    __file__ = str(_INIT)
    exec(compile(_INIT.read_text(encoding="utf-8"), str(_INIT), "exec"), globals())
