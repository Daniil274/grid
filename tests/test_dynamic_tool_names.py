"""Tool names a model writes for a dynamic agent: config keys or MCP tool names."""

from types import SimpleNamespace

import pytest

from core.factory.tools import ToolAssembly
from utils.exceptions import ConfigError


class _Config:
    def __init__(self, tools):
        self.config = SimpleNamespace(tools=tools)

    def get_tool(self, key):
        if key not in self.config.tools:
            raise ConfigError(f"Tool '{key}' not found")
        return self.config.tools[key]


class _Assembly(ToolAssembly):
    def __init__(self, tools, resolvable):
        self.config = _Config(tools)
        self._resolvable = resolvable

    def _resolve_function_tools(self, keys):
        return [SimpleNamespace(name=key) for key in keys if key in self._resolvable]


@pytest.mark.asyncio
async def test_mcp_tool_names_attach_their_server_and_unknown_names_are_reported():
    assembly = _Assembly(
        {
            "file_read": SimpleNamespace(type="function"),
            "bash_tool": SimpleNamespace(type="function"),
            "git_server": SimpleNamespace(type="mcp"),
        },
        resolvable={"file_read"},
    )

    tools, servers, missing = await assembly._resolve_tools_for_names(
        ["file_read", "git_server_log", "bash_tool", "grepp"]
    )

    assert [tool.name for tool in tools] == ["file_read"]
    assert servers == ["git_server"]
    # bash_tool is configured but withheld here; grepp does not exist.
    assert missing == ["grepp", "bash_tool"]


@pytest.mark.asyncio
async def test_a_code_graph_name_is_a_tool_of_this_process_not_a_server():
    """The code graph is nine function tools, not a server: a model naming one of
    them asks for a tool of this process, and a name the graph does not have is
    reported missing instead of starting a server for it (core.codeindex.native)."""
    assembly = _Assembly(
        {"codegraph": SimpleNamespace(type="mcp"), "file_read": SimpleNamespace(type="function")},
        resolvable={"file_read", "codegraph_search"},
    )

    tools, servers, missing = await assembly._resolve_tools_for_names(
        ["codegraph_search", "codegraph_explore", "file_read"]
    )

    assert [tool.name for tool in tools] == ["codegraph_search", "file_read"]
    assert servers == []
    assert missing == ["codegraph_explore"]


def test_longest_server_key_wins():
    assembly = _Assembly(
        {
            "code": SimpleNamespace(type="mcp"),
            "code_graph": SimpleNamespace(type="mcp"),
        },
        resolvable=set(),
    )
    assert assembly._mcp_server_for_tool_name("code_graph_explore") == "code_graph"
    assert assembly._mcp_server_for_tool_name("code_search") == "code"
    assert assembly._mcp_server_for_tool_name("explore") is None
