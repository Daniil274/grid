#!/usr/bin/env python3
"""Совместимая точка входа: реализация лежит в ``scripts/release_check.py``.

Файл сохранён, чтобы прежние команды и тесты ``python tools/release_check.py``
продолжали работать. В wheel обёртка не поставляется (см. pyproject.toml).
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.release_check import Report, main, validate  # noqa: E402

__all__ = ["Report", "main", "validate"]

if __name__ == "__main__":
    sys.exit(main())
