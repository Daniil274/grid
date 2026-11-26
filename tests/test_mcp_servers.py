"""MCP servers outlive the task that asked for them (core.factory.mcp)."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from core.factory.mcp import McpServers

ECHO_SERVER = """
from mcp.server.fastmcp import FastMCP

server = FastMCP("echo")


@server.tool()
def echo(text: str) -> str:
    return text


server.run()
"""


def _servers(tmp_path):
    script = tmp_path / "echo_server.py"
    script.write_text(ECHO_SERVER, encoding="utf-8")
    tool = SimpleNamespace(
        type="mcp", server_command=[sys.executable, str(script)], env_vars={}, add_working_directory=False
    )
    config = SimpleNamespace(
        get_tool=lambda name: tool,
        get_working_directory=lambda: str(tmp_path),
        config=SimpleNamespace(settings=SimpleNamespace(max_tool_output_tokens=None)),
    )
    return McpServers(config, context_manager=None, container_id=None, container_workdir="/workspace")


def test_a_bare_python_in_a_config_means_grids_own_interpreter():
    """`python` on PATH is often another installation, and it has no `core` module."""
    from core.factory.mcp import host_interpreter

    for name in ("python", "python3", "python3.12", "Python", "python.exe"):
        assert host_interpreter(name) == sys.executable, name
    # An absolute path is the operator's decision; anything else is not ours.
    assert host_interpreter("/usr/bin/python") is None
    assert host_interpreter("/root/grid/.venv/bin/python3") is None
    assert host_interpreter("npx") is None


@pytest.mark.asyncio
async def test_the_code_graph_declared_as_mcp_is_no_server_to_start(tmp_path, monkeypatch):
    """An old config asks for the graph as ``python -m core.codeindex.mcp``. A child
    started in the agent's container has no ``core`` module (``No module named
    'core'``), and on the host it would only re-ask what this process answers: no
    server is started for it, its nine tools are the run's own function tools
    (tests/test_codegraph_native.py, tools/codegraph_tools.py)."""
    from core.factory import mcp as mcp_module

    spawned = []
    monkeypatch.setattr(
        mcp_module, "ResilientMCPServerStdio", lambda **kwargs: spawned.append(kwargs["params"])
    )
    tool = SimpleNamespace(
        type="mcp",
        server_command=["python", "-m", "core.codeindex.mcp", "--path", "."],
        env_vars={},
        add_working_directory=False,
    )
    config = SimpleNamespace(
        get_tool=lambda name: tool,
        get_working_directory=lambda: str(tmp_path),
        config=SimpleNamespace(settings=SimpleNamespace(max_tool_output_tokens=None)),
    )
    servers = McpServers(config, context_manager=None, container_id=None, container_workdir="/workspace")

    assert await servers.for_tools(["codegraph"]) == []
    assert await servers.get("codegraph") is None
    assert spawned == [] and len(servers) == 0


@pytest.mark.asyncio
async def test_server_started_in_a_finished_task_still_answers(tmp_path):
    # A web request prepares the agent and ends; the turn runs in another task.
    servers = _servers(tmp_path)
    server = await asyncio.create_task(servers.get("echo"))
    try:
        tools = await asyncio.create_task(server.list_tools())
        assert [tool.name for tool in tools] == ["echo"]
        assert await servers.get("echo") is server
    finally:
        await servers.close()
    assert len(servers) == 0


@pytest.mark.asyncio
async def test_stopped_server_is_started_again(tmp_path):
    servers = _servers(tmp_path)
    first = await servers.get("echo")
    task, stop = servers._owners["echo"]
    stop.set()
    await task
    try:
        second = await servers.get("echo")
        assert second is not first
        assert [tool.name for tool in await second.list_tools()] == ["echo"]
    finally:
        await servers.close()


class _FakeServer:
    """An MCP server whose connect is the test's to finish or cancel."""

    def __init__(self, name="fake", *, connect=None):
        self.name = name
        self._connect = connect
        self.connects = 0
        self.cleaned = False

    async def connect(self):
        self.connects += 1
        if self._connect is not None:
            await self._connect()

    async def cleanup(self):
        self.cleaned = True


def _servers_with(tmp_path, server, monkeypatch):
    from core.factory import mcp as mcp_module

    monkeypatch.setattr(mcp_module, "ResilientMCPServerStdio", lambda **kwargs: server)
    return _servers(tmp_path)


@pytest.mark.asyncio
async def test_a_connect_cancelled_under_its_caller_does_not_cancel_the_caller(tmp_path, monkeypatch):
    """A server that cannot connect is an unavailable tool, never the caller's Stop.

    ``own()`` ends with a CancelledError, which cancels the ``connected`` future
    the caller is shielded behind: the cancellation then arrives in the caller's
    task although nobody cancelled it. Passed on, it ended a whole turn - and
    the turn's record could only call that the user's Stop (core.factory.mcp).
    """

    async def cancelled():
        raise asyncio.CancelledError()

    servers = _servers_with(tmp_path, _FakeServer(connect=cancelled), monkeypatch)
    from core.factory.mcp import MCPStartError

    call = asyncio.ensure_future(servers.get("fake"))
    with pytest.raises(MCPStartError) as refused:
        await call

    assert call.cancelled() is False
    assert "cancelled while starting" in str(refused.value)
    assert len(servers) == 0


@pytest.mark.asyncio
async def test_a_batch_of_agents_starts_one_server_once(tmp_path, monkeypatch):
    """Three agents asking at once share one connect (core.factory.mcp)."""
    started, release = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        await release.wait()

    server = _FakeServer(connect=slow)
    servers = _servers_with(tmp_path, server, monkeypatch)

    first = asyncio.ensure_future(servers.get("fake"))
    await asyncio.wait_for(started.wait(), 5)
    others = [asyncio.ensure_future(servers.get("fake")) for _ in range(2)]
    await asyncio.sleep(0)
    release.set()

    got = [await asyncio.wait_for(call, 5) for call in [first, *others]]
    try:
        assert got == [server, server, server]
        assert server.connects == 1
    finally:
        await servers.close()


@pytest.mark.asyncio
async def test_cancelled_request_cleans_owner_before_waiter_starts(tmp_path, monkeypatch):
    starting, cleaning, release = (asyncio.Event() for _ in range(3))

    async def connect():
        starting.set()
        await asyncio.Event().wait()

    async def cleanup():
        cleaning.set()
        await release.wait()

    first = _FakeServer(connect=connect)
    first.cleanup = cleanup
    second = _FakeServer()
    servers = _servers_with(tmp_path, first, monkeypatch)
    from core.factory import mcp as mcp_module

    instances = iter((first, second))
    monkeypatch.setattr(mcp_module, "ResilientMCPServerStdio", lambda **kwargs: next(instances))
    caller = asyncio.create_task(servers.get("fake"))
    await asyncio.wait_for(starting.wait(), 5)
    caller.cancel()
    waiter = asyncio.create_task(servers.get("fake"))
    try:
        await asyncio.wait_for(cleaning.wait(), 5)
        assert not caller.done()
        assert second.connects == 0
    finally:
        release.set()
        await asyncio.gather(caller, waiter, return_exceptions=True)
        await servers.close()
    assert caller.cancelled()
    assert waiter.result() is second
