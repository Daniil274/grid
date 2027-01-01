"""Шим совместимости: пакет ``tools`` физически лежит в ``src/grid/tools``.

Второй элемент ``__path__`` оставляет в checkout обёртки
``tools/release_check.py`` и ``tools/portability_check.py``; в wheel их нет.
"""
from __future__ import annotations

from pathlib import Path

_SHIM = Path(__file__).resolve().parent
_REAL = _SHIM.parent / "src" / "grid" / "tools"
if _REAL.is_dir():
    __path__ = [str(_REAL), str(_SHIM)]
    _INIT = _REAL / "__init__.py"
    __file__ = str(_INIT)
    exec(compile(_INIT.read_text(encoding="utf-8"), str(_INIT), "exec"), globals())
