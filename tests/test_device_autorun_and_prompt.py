"""A chat on a user's device: its prompt, its auto-run folder, its delegate, its tracker.

Four parts of one change are checked here, each against the code that makes it:

* ``core.managers.instructions_builder`` - the deployment's server-space
  sections ("Where you work", the workspace download links) are left out of the
  prompt when the tools act on a device, and the device's own path section says
  which tools stay on the server; in the cloud both sections stay as they were.
* ``core.factory.auto_run`` - ``${working_directory}`` of a file, search or
  shell tool means the device's own folder (``.``), while a server tool - the
  tracker - keeps the server's path.
* ``core.system_access`` - a delegated system call inherits the caller's
  device and folder instead of silently working on the server.
* ``tools.beads_tools.beads_init`` - on a device the tracker answers that it is
  server-hosted, without a server file path the agent cannot reach.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents.tool_context import ToolContext

from core.devices import hub as hub_module
from core.devices.execution import device_id_of
from core.devices.hub import DeviceHub
from core.factory.auto_run import AutoRunTools
from core.factory.execution import (
    EXECUTION_TARGET_KEY,
    EXECUTION_WORKDIR_KEY,
    ExecutionTargets,
)
from core.managers.instructions_builder import InstructionsBuilder
from core.managers.project_tools_loader import ProjectToolsLoader
from core.system_access import SystemAccessBroker
from grid_node.node import Driver, Node
from tests.test_device_hub import connected
from tests.test_device_execution_target import Chat
from tools import beads_tools

CAPTURED = "## Where you work\n\n/workspace is your folder.\n/project and /user are spaces."

#: The coder project's tools declare where each of them acts
#: (``TOOL_EXECUTES_ON_DEVICE``), as a deployment's own tools do.
CODER = Path(__file__).resolve().parents[1] / "examples" / "coder"


class Files(Driver):
    """A node with no tools of its own: the hub only has to know it is there."""

    name = "files"
    capabilities = ["files", "shell"]

    def methods(self):
        return []


def device_node(workdir: str, platform: str = "linux-x86_64"):
    """A node that names the folder it works in, as grid-node does."""

    class NamedNode(Node):
        def __init__(self, **kwargs):
            kwargs.setdefault("platform", platform)
            super().__init__(**kwargs)

        def hello(self):
            return {**super().hello(), "default_workdir": workdir}

    return NamedNode


@pytest.fixture
def fresh_hub(monkeypatch):
    hub = DeviceHub()
    monkeypatch.setattr(hub_module, "_hub", hub)
    return hub


async def on_device(hub, *, workdir="/home/user/proj", platform="linux-x86_64"):
    """(tasks, end) of a device of alice connected to *hub*, working in *workdir*."""
    tasks, end = await connected(hub, Files(), device_id="dev-1", user="alice",
                                node_class=device_node(workdir, platform))
    return tasks, end


async def stop(tasks, end):
    await end.close()
    await asyncio.gather(*tasks, return_exceptions=True)


# -- the prompt ---------------------------------------------------------------------------

def _builder(device=None):
    builder = InstructionsBuilder(config=None, context_manager=None)
    builder.execution_target_info = (lambda: device) if device else (lambda: None)
    return builder


def _sections(marker):
    """The two server-space sections, keyed as web_chat/space.py keys them."""
    from core.config.prompt_sections import PromptSection

    return [
        PromptSection(key="chat_spaces", content=CAPTURED, scope="static"),
        PromptSection(key="workspace_file_links", content=marker, scope="static"),
    ]


DEVICE = {
    "device": "dev-1", "name": "Alice's PC", "platform": "windows",
    "platform_label": "Windows", "workdir": "D:\\work\\app",
}


def test_on_a_device_the_server_space_sections_are_left_out():
    builder = _builder(DEVICE)
    sections = builder._platform_sections_for_this_run(_sections("/api/workspace/files/{id}"))
    assert sections == []

    kept = builder._platform_sections_for_this_run(
        [*_sections("/api/workspace/files/{id}"),
         # A section of the deployment that is true everywhere.
         SimpleNamespace(key="house_rules", content="Be brief.")]
    )
    assert [section.key for section in kept] == ["house_rules"]


def test_the_server_sections_stay_when_the_work_is_here():
    builder = _builder()
    sections = _sections("/api/workspace/files/{id}")
    kept = builder._platform_sections_for_this_run(sections)
    assert [section.key for section in kept] == ["chat_spaces", "workspace_file_links"]
    # A copy, not the deployment's own list: assembling a run never edits it.
    assert kept is not sections


def test_the_prompt_of_a_device_names_the_server_only_tools():
    prompt = _builder(DEVICE).build_path_context()
    assert "directly on the user's device Alice's PC (Windows)" in prompt
    assert "The task tracker (beads_*), long-term memory (memory_*) and the registry " in prompt
    assert "systems_list) work on the server, not on the device" in prompt
    assert "/workspace" not in prompt


def test_the_prompt_here_says_nothing_about_a_device():
    prompt = _builder().build_path_context()
    assert "Path information:" in prompt and "the user's device" not in prompt


# -- auto_run: where ${working_directory} points -------------------------------------------

class Runner(Chat, AutoRunTools):
    """A factory with its auto-run side: the chat's target decides the folder."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # No hardcoded list of device tools: the project's tools say so themselves.
        self.config.project_tools_loader = ProjectToolsLoader(str(CODER), "tools")
        self.config.project_tools_loader.load_project_tools()


def test_auto_run_writes_the_devices_folder_for_device_tools():
    runner = Runner("device:dev-1", "/home/user/proj")
    for tool in ("workspace_overview", "init_codegraph", "file_read", "bash_tool",
                 "file_write", "file_edit", "file_append", "glob_tool", "grep_tool"):
        assert runner._auto_run_working_dir(tool, "/workspace", "ctx-1") == ".", tool


def test_auto_run_names_no_device_tool_itself():
    """The folder comes from the tool's own declaration, not a list in the factory."""
    import core.factory.auto_run as auto_run

    assert not hasattr(auto_run, "_DEVICE_BOUND_TOOLS")
    assert not hasattr(AutoRunTools, "_DEVICE_BOUND_TOOLS")
    # A project tool that declares nothing stays on the server: the loader's
    # declaration is the only thing that moves one to the device.
    runner = Runner("device:dev-1", "/home/user/proj")
    assert runner.config.project_tools_loader.device["workspace_overview"] is True
    assert "beads_init" not in runner.config.project_tools_loader.device


def test_auto_run_keeps_the_servers_folder_for_the_tracker():
    runner = Runner("device:dev-1", "/home/user/proj")
    # The tracker is this process's own SQLite: its files are on the server.
    assert runner._auto_run_working_dir("beads_init", "/workspace", "ctx-1") == "/workspace"
    assert runner._auto_run_working_dir("beads_create", "/workspace", "ctx-1") == "/workspace"


def test_auto_run_here_keeps_the_workspace_for_every_tool():
    runner = Runner()
    for tool in ("workspace_overview", "init_codegraph", "file_read", "bash_tool", "beads_init"):
        assert runner._auto_run_working_dir(tool, "/workspace", "ctx-1") == "/workspace", tool


def test_auto_run_of_a_factory_without_targets_never_fails():
    class Bare(AutoRunTools):
        pass

    # No target_device_id at all: preparation works where it always did.
    assert Bare()._auto_run_working_dir("file_read", "/workspace") == "/workspace"


# -- system_delegate inherits the caller's place ------------------------------------------

def _context(factory, context_id="ctx-1", user="alice"):
    return SimpleNamespace(factory=factory, context_id=context_id, user_id=user)


async def test_a_delegate_inherits_the_callers_device_and_folder(fresh_hub):
    tasks, end = await on_device(fresh_hub, workdir="/home/user/proj")
    try:
        parent_factory = Chat("device:dev-1", "/home/user/proj/src")
        parent = _context(parent_factory)
        child_factory = Chat()          # the target system's own factory: nothing chosen
        child = _context(child_factory, "ctx-child")

        SystemAccessBroker._inherit_execution_target(parent, child_factory, child)

        assert child_factory.execution_target_of("ctx-child") == (
            "device:dev-1", "/home/user/proj/src")
        assert child_factory.target_device_id("ctx-child") == "dev-1"
        # The parent's choice is untouched by the copy.
        assert parent_factory.execution_target_of("ctx-1") == (
            "device:dev-1", "/home/user/proj/src")
    finally:
        await stop(tasks, end)


async def test_a_delegate_here_writes_no_target_of_its_own(fresh_hub):
    tasks, end = await on_device(fresh_hub)
    try:
        parent = _context(Chat())
        child_factory = Chat()
        child = _context(child_factory, "ctx-child")

        SystemAccessBroker._inherit_execution_target(parent, child_factory, child)

        # Nothing was stored for the child: a run that says nothing works here.
        assert child_factory.context_manager.metadata.get("ctx-child") is None
        assert child_factory.execution_target_of("ctx-child") == ("cloud", "")
    finally:
        await stop(tasks, end)


async def test_a_delegate_of_a_device_the_user_lost_is_not_a_failed_call(fresh_hub):
    tasks, end = await on_device(fresh_hub)
    try:
        # The caller's chat still names dev-9; the target factory cannot keep it.
        parent_factory = Chat("cloud")
        parent_factory.context_manager.metadata["ctx-1"] = {
            EXECUTION_TARGET_KEY: "device:dev-9", EXECUTION_WORKDIR_KEY: "/gone",
        }
        child_factory = Chat()
        child = _context(child_factory, "ctx-child")

        SystemAccessBroker._inherit_execution_target(_context(parent_factory), child_factory, child)

        assert device_id_of(parent_factory.execution_target_of("ctx-1")[0]) == "dev-9"
        assert child_factory.execution_target_of("ctx-child") == ("cloud", "")
    finally:
        await stop(tasks, end)


# -- beads_init: the tracker is the server's ----------------------------------------------

def _context_in(directory, factory):
    return ToolContext(
        context=SimpleNamespace(factory=factory, container_id=None),
        tool_name="beads_init", tool_call_id="c1", tool_arguments="{}",
    )


async def _init(monkeypatch, factory, directory, arguments=None):
    answer = await beads_tools.beads_init.on_invoke_tool(
        _context_in(directory, factory), json.dumps(arguments or {"directory": "."})
    )
    return answer


async def test_beads_init_here_names_the_trackers_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    answer = await _init(monkeypatch, None, tmp_path)
    assert "❌" not in answer, answer
    assert "grid tracker, native sqlite" in answer
    assert "server-hosted" not in answer
    # Here the file the agent is told about is one it can reach.
    assert ".grid/tracker" in answer


async def test_beads_init_on_a_device_is_server_hosted_without_a_path(fresh_hub, monkeypatch, tmp_path):
    tasks, end = await on_device(fresh_hub)
    try:
        monkeypatch.chdir(tmp_path)
        answer = await _init(monkeypatch, Chat("device:dev-1", workspace=tmp_path), tmp_path)
        assert "❌" not in answer, answer
        assert answer.splitlines()[0] == "✓ Tracker ready: server-hosted (grid tracker, native sqlite)"
        # No server path a device's agent would look for on its own disk.
        assert "/project/" not in answer and ".grid/tracker" not in answer
        assert str(tmp_path) not in answer
        assert any("tasks:" in line for line in answer.splitlines())
    finally:
        await stop(tasks, end)


async def test_beads_init_on_a_device_that_is_gone_keeps_the_servers_answer(
        fresh_hub, monkeypatch, tmp_path):
    # The chat still names a device nobody serves now: it is not working on one
    # connected here, so the answer is the tracker's real place, not a guess.
    monkeypatch.chdir(tmp_path)
    factory = Chat(workspace=tmp_path)
    factory.context_manager.metadata["ctx-1"] = {
        EXECUTION_TARGET_KEY: "device:dev-9", EXECUTION_WORKDIR_KEY: "/gone",
    }
    answer = await _init(monkeypatch, factory, tmp_path)
    assert "❌" not in answer, answer
    assert "server-hosted" not in answer and ".grid/tracker" in answer
