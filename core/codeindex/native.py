"""The code graph as tools of this process: their names, and what a config means.

A config has always named the graph by one key - ``codegraph`` - and listed that
key among an agent's tools. The key stays; what it stands for changed: nine
function tools served inside Grid's own process (``tools.codegraph_tools``), not
a program to spawn and not a server to enter.

Two declarations mean those nine tools:

* the group key itself (``tools.codegraph_tools`` declares it in ``TOOL_GROUPS``),
  so a config may name the graph honestly, as the function tools it is;
* an old MCP declaration whose ``server_command`` runs ``core.codeindex.mcp``. It
  still loads - the tools it asked for are the tools it gets - but no server is
  started for it. Inside an agent's container there is no ``core`` module to run
  (``No module named 'core'``, the sandbox image is not this checkout), and on
  the host a second process only re-asks what this one can answer itself.

This module only answers questions about a declaration: it reads no config and
starts nothing.
"""

from __future__ import annotations

from typing import Any, List, Optional, Tuple

#: The nine questions the graph answers, as agents know them.
TOOL_NAMES: Tuple[str, ...] = (
    "codegraph_search",
    "codegraph_context",
    "codegraph_callers",
    "codegraph_callees",
    "codegraph_impact",
    "codegraph_node",
    "codegraph_files",
    "codegraph_status",
    "codegraph_reindex",
)

#: The config key that stands for the whole group.
GROUP_KEY = "codegraph"

#: The modules a server_command can name to be this server.
SERVER_MODULES = ("core.codeindex.mcp", "core/codeindex/mcp.py")


def module_of(server_command: Optional[List[str]]) -> Optional[str]:
    """The module a server command runs (``-m <module>``), or None.

    A command that names the file itself (``python core/codeindex/mcp.py``)
    runs the same server and is recognised as it.
    """
    parts = [str(part) for part in (server_command or [])]
    for index, part in enumerate(parts):
        if part in ("-m", "--module") and index + 1 < len(parts):
            return parts[index + 1].removesuffix(".py").replace("/", ".").replace("\\", ".")
    for part in parts:
        text = part.replace("\\", "/")
        if text.endswith("core/codeindex/mcp.py"):
            return "core.codeindex.mcp"
    return None


def serves_codeindex(tool_config: Any) -> bool:
    """Whether *tool_config* is this server declared the old way - as MCP.

    True for a config that has not been rewritten yet: the factory answers it
    with the tools of this process (``core.factory.tools.ToolAssembly``) and
    ``core.factory.mcp`` starts nothing for it.
    """
    # ``type`` is a plain string in a hand-built config and a ``ToolType`` in the
    # one the loader builds; both mean "mcp".
    kind = getattr(tool_config, "type", "")
    if getattr(kind, "value", kind) != "mcp":
        return False
    return module_of(getattr(tool_config, "server_command", None)) in SERVER_MODULES


__all__ = ["GROUP_KEY", "SERVER_MODULES", "TOOL_NAMES", "module_of", "serves_codeindex"]
