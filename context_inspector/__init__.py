"""Шим совместимости: пакет ``context_inspector`` физически лежит в ``apps/cli/context_inspector``."""
from __future__ import annotations

from pathlib import Path

_REAL = Path(__file__).resolve().parent.parent / "apps" / "cli" / "context_inspector"
if _REAL.is_dir():
    __path__ = [str(_REAL)]
    _INIT = _REAL / "__init__.py"
    __file__ = str(_INIT)
    exec(compile(_INIT.read_text(encoding="utf-8"), str(_INIT), "exec"), globals())
