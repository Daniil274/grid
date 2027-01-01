"""
Runtime-инструменты агентов Grid (поставляются в wheel).

Служебные проверки и релизные скрипты сопровождения лежат в ``scripts/`` и в
wheel не входят. Две тонкие обёртки ``tools/release_check.py`` и
``tools/portability_check.py`` оставлены только ради прежних точек входа.

Public API: get_tools_by_names, get_all_tools, AVAILABLE_TOOLS.
Individual tool functions are loaded lazily — only when requested by name.
"""

# Before any tool module binds function_tool: plain-function tools then run in
# a worker thread, not on the server's event loop (core.tool_threads).
from core import tool_threads

tool_threads.install()

from .function_tools import (  # noqa: E402 - after install()
    AVAILABLE_TOOLS,
    get_all_tools,
    get_tools_by_names,
    group_of_tool,
    resolve_tool,
    tool_effect,
    tool_group,
    tool_isolation,
)

__all__ = [
    "get_tools_by_names",
    "resolve_tool",
    "tool_effect",
    "tool_group",
    "tool_isolation",
    "group_of_tool",
    "get_all_tools",
    "AVAILABLE_TOOLS",
]
