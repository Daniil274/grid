"""Пути установки Grid: checkout с ``src/grid`` или установленный wheel.

Пакеты в checkout лежат глубже, чем в wheel (``src/grid/core`` против
``core`` в site-packages, ``apps/web_chat`` против ``web_chat``), поэтому
вычислять корень через фиксированное число ``parents`` нельзя. Модули
спрашивают корень здесь: в checkout это каталог с ``pyproject.toml`` и
``src/grid``, в установленном пакете — каталог, где лежит сам ``core``
(аналог прежнего корня поставки: рядом лежат ``catalog``, ``examples`` и
остальные пакеты).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Union

Anchor = Optional[Union[str, Path]]


def is_checkout_root(candidate: Path) -> bool:
    """Является ли *candidate* корнем checkout с новой раскладкой."""
    try:
        return (candidate / "pyproject.toml").is_file() and (candidate / "src" / "grid").is_dir()
    except OSError:
        return False


def project_root(anchor: Anchor = None) -> Path:
    """Корень checkout или установленного пакета для пути *anchor*."""
    start = Path(anchor if anchor is not None else __file__).resolve()
    if start.is_file():
        start = start.parent
    for candidate in (start, *start.parents):
        if is_checkout_root(candidate):
            return candidate
    # Якорь мог быть вне checkout (например, временный каталог теста): ищем
    # корень по самому модулю, чтобы режим checkout не зависел от якоря.
    here = Path(__file__).resolve()
    for candidate in (here, *here.parents):
        if is_checkout_root(candidate):
            return candidate
    # Wheel: этот модуль установлен как <site-packages>/core/paths.py.
    return here.parents[1]


def library_root(anchor: Anchor = None) -> Path:
    """Каталог, содержащий пакеты ``core``, ``tools``, ``utils``, ``schemas``."""
    root = project_root(anchor)
    checkout_library = root / "src" / "grid"
    return checkout_library if checkout_library.is_dir() else root


def app_path(*parts: str, anchor: Anchor = None) -> Path:
    """Путь приложения в checkout (``apps/...``) или в установленном wheel."""
    root = project_root(anchor)
    if is_checkout_root(root):
        return root.joinpath("apps", *parts)
    # В wheel приложения лежат на верхнем уровне рядом с core.
    return root.joinpath(*parts)


def resolve_tools_directory(
    config_dir: Union[str, Path], tools_directory: Union[str, Path]
) -> Path:
    """Каталог project tools относительно конфига с совместимостью старого пути.

    В checkout реализации инструментов лежат в ``src/grid/tools``, а в wheel —
    в ``tools``. Прежние конфиги указывают ``../../tools/runtime``: в wheel этот
    путь верен сразу, в checkout его хвост ``tools/...`` переводится в
    ``library_root``. Явный существующий путь всегда имеет приоритет.
    """
    base = Path(config_dir).resolve()
    raw = Path(tools_directory)
    candidate = raw if raw.is_absolute() else base / raw
    if candidate.is_dir():
        return candidate.resolve()
    parts = raw.parts
    # Переносим только прежние относительные пути вида ../../tools/...:
    # «./tools» внутри системы пользователя означает её собственный каталог.
    if not raw.is_absolute() and parts and parts[0] == ".." and "tools" in parts:
        mapped = library_root(base).joinpath(*parts[parts.index("tools"):])
        if mapped.is_dir():
            return mapped.resolve()
    return candidate.resolve() if candidate.exists() else candidate
