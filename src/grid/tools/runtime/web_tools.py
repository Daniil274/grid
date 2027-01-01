"""Веб-инструменты для загрузчика проектных инструментов.

Каноническая реализация лежит в :mod:`core.integrations.web_tools`; этот
модуль нужен, чтобы каталог ``tools/runtime`` можно было указать как
``tools_directory`` в конфиге системы и получить там же ``web_search`` и
``web_fetch``.
"""

from core.integrations import web_tools as _impl
from core.integrations.web_tools import (
    TOOL_BACKENDS,
    TOOL_EFFECTS,
    TOOL_ISOLATION,
    TOOL_REQUIREMENTS,
    web_fetch,
    web_search,
)


def __getattr__(name: str):
    return getattr(_impl, name)


__all__ = [
    "web_fetch",
    "web_search",
    "TOOL_BACKENDS",
    "TOOL_EFFECTS",
    "TOOL_ISOLATION",
    "TOOL_REQUIREMENTS",
]
