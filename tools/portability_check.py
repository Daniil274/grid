"""Совместимая точка входа: реализация лежит в ``scripts/portability_check.py``.

Файл сохранён, чтобы прежние команды, документация и тесты
``python tools/portability_check.py`` и ``from tools.portability_check``
продолжали работать. В wheel обёртка не поставляется (см. pyproject.toml).
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.portability_check import EXTERNAL, main  # noqa: E402

__all__ = ["EXTERNAL", "main"]

if __name__ == "__main__":
    sys.exit(main())
