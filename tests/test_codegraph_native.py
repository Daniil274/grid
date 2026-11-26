"""The code graph a config names: ``codegraph``, and what that key means now.

A config has always named the graph by one key and listed it among an agent's
tools. The key stays; what it stands for changed - nine function tools served in
Grid's own process (``tools.codegraph_tools``) instead of a server to spawn. This
is about the declaration, not the answers: which key means the nine, which old
config still loads, and that no process is started for either.
"""

from types import SimpleNamespace

import pytest

from core.codeindex import native
from core.factory.mcp import McpServers
from core.factory.tools import ToolAssembly
from tools import codegraph_tools
from utils.exceptions import ConfigError

#: The declaration every config written before the change has: the index as an
#: MCP server that runs ``python -m core.codeindex.mcp`` inside the container.
OLD_MCP = SimpleNamespace(
    type="mcp",
    server_command=["python", "-m", "core.codeindex.mcp", "--path", "."],
    env_vars={},
    add_working_directory=False,
)


class _Config:
    def __init__(self, tools):
        self.config = SimpleNamespace(tools=tools)
        self.project_tools_loader = None

    def get_tool(self, key):
        if key not in self.config.tools:
            raise ConfigError(f"Tool '{key}' not found")
        return self.config.tools[key]

    def get_working_directory(self):
        return str(self._working_directory)

    def is_mcp_enabled(self):
        return False


class _Assembly(ToolAssembly):
    """The factory's tool assembly over a config, with nothing else of a run."""

    def __init__(self, tools, working_directory="."):
        self.config = _Config(tools)
        self.config._working_directory = working_directory
        self.confine_tools = False
        self.container_id = "container-1"
        self._container_workdir = "/workspace"

    def _wrap_tool_with_output_limit(self, tool, tool_key, effect=None):
        return tool


MACRO = SimpleNamespace(type="mcp", server_command=["npx", "some-mcp-server"], env_vars={})


# -- what a declaration means --------------------------------------------------------------
def test_an_old_mcp_declaration_runs_the_index_and_is_recognised():
    assert native.module_of(["python", "-m", "core.codeindex.mcp", "--path", "."]) == "core.codeindex.mcp"
    assert native.module_of(["py", "core/codeindex/mcp.py", "--path", "."]) == "core.codeindex.mcp"
    assert native.serves_codeindex(OLD_MCP)
    # Another server is another server: the key says nothing about it.
    assert not native.serves_codeindex(MACRO)
    assert not native.serves_codeindex(SimpleNamespace(type="function", server_command=None))
    assert native.module_of(["npx", "some-mcp-server"]) is None


def test_the_group_key_stands_for_the_nine_questions():
    assembly = _Assembly({"codegraph": SimpleNamespace(type="function")})

    assert assembly._native_group("codegraph") == native.TOOL_NAMES
    assert assembly._served_in_process("codegraph")
    assert assembly._mcp_server_names(["codegraph"]) == []


def test_an_old_mcp_declaration_is_answered_by_the_same_nine():
    assembly = _Assembly({"codegraph": OLD_MCP})

    assert assembly._native_group("codegraph", OLD_MCP) == native.TOOL_NAMES
    assert assembly._served_in_process("codegraph", OLD_MCP)
    assert assembly._mcp_server_names(["codegraph"]) == []
    # A model names the tools it sees: they are no server's tools, so no server starts.
    assert assembly._mcp_server_for_tool_name("codegraph_search") is None


# -- what an agent gets --------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_dynamic_agent_naming_the_group_gets_the_nine_function_tools():
    assembly = _Assembly({"codegraph": OLD_MCP})

    tools, servers, missing = await assembly._resolve_tools_for_names(["codegraph"])

    assert [tool.name for tool in tools] == list(native.TOOL_NAMES)
    assert servers == [] and missing == []


@pytest.mark.asyncio
async def test_a_dynamic_agent_naming_one_question_gets_that_function_tool():
    assembly = _Assembly({"codegraph": OLD_MCP})

    tools, servers, missing = await assembly._resolve_tools_for_names(
        ["codegraph_search", "codegraph_reindex"]
    )

    assert [tool.name for tool in tools] == ["codegraph_search", "codegraph_reindex"]
    assert servers == [] and missing == []


@pytest.mark.asyncio
async def test_a_name_the_graph_does_not_have_is_missing_not_a_server():
    """``codegraph_explore`` was a tool of the old server, not of the graph: the
    agent is told it will not have it, instead of a server starting for its name."""
    assembly = _Assembly({"codegraph": OLD_MCP})

    tools, servers, missing = await assembly._resolve_tools_for_names(["codegraph_explore"])

    assert tools == [] and servers == [] and missing == ["codegraph_explore"]


def test_the_configs_own_path_gives_the_nine_from_the_key():
    """A static list of an agent goes through the same door: a config that names
    ``codegraph`` - as a function group or as the old MCP declaration - resolves
    to the nine tools of this process, and the key itself is no tool."""
    for declared in (SimpleNamespace(type="function"), OLD_MCP):
        assembly = _Assembly({"codegraph": declared})

        tools = assembly._resolve_function_tools(["codegraph"])

        assert [tool.name for tool in tools] == list(native.TOOL_NAMES)


# -- nothing is started --------------------------------------------------------------------
def _mcp_config(tmp_path, tool):
    return SimpleNamespace(
        get_tool=lambda name: tool,
        get_working_directory=lambda: str(tmp_path),
        config=SimpleNamespace(settings=SimpleNamespace(max_tool_output_tokens=None)),
    )


@pytest.mark.asyncio
async def test_the_graph_starts_no_server_even_in_a_container(tmp_path, monkeypatch):
    """Inside an agent's container a child dies with ``No module named 'core'``:
    the nine tools are the process's own, so nothing is spawned there - and no
    ``docker exec`` is built for a name that is no server."""
    from core.factory import mcp as mcp_module

    spawned = []
    monkeypatch.setattr(
        mcp_module, "ResilientMCPServerStdio", lambda **kwargs: spawned.append(kwargs["params"])
    )
    servers = McpServers(
        _mcp_config(tmp_path, OLD_MCP), None, container_id="container-1", container_workdir="/workspace"
    )

    assert await servers.for_tools(["codegraph"]) == []
    assert await servers.get("codegraph") is None
    assert spawned == [] and len(servers) == 0


@pytest.mark.asyncio
async def test_the_nine_tools_are_the_modules_own_objects():
    """The key resolves to the very tools the module defines - one implementation,
    not a copy another code path could drift from."""
    assembly = _Assembly({"codegraph": OLD_MCP})

    tools, _servers, _missing = await assembly._resolve_tools_for_names(["codegraph"])

    for tool in tools:
        # A copy per agent (its output limit is its own), the tool's work is not.
        assert tool.name in codegraph_tools.CODEGRAPH_TOOLS
        assert tool.on_invoke_tool is codegraph_tools.CODEGRAPH_TOOLS[tool.name].on_invoke_tool
