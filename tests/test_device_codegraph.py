"""CodeGraph on a chat that works on a device: the device's code, never the server's.

``init_codegraph`` and the ``codeindex`` MCP server index code. On a device the
code is the device's, so the server's spaces (the workspace, ``/project``,
``/user``) must never be indexed, reported or answered for. A device's folder is
reached two ways: when it is a path of this very host (a node on this machine)
and the node lists the same folders there, it is indexed in place; any other
device - another machine, a phone, a browser - is **mirrored** first
(``core.devices.mirror``: ``fs_list_dirs``/``fs_glob`` + ``fs_read`` into
``~/.grid/device-codeindex``) and its copy is indexed, so the nine ``codegraph``
tools answer real symbols, callers and code of the device. Only a node that
cannot hand its files over at all gets "no code index was built".
"""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.codeindex import mcp as codeindex_mcp
from core.devices import hub as hub_module
from core.devices.hub import DeviceHub
from core.devices.mirror import mirror_path, read_meta
from grid_node.node import Driver
from grid_node.node import LOOK, ToolSpec, text
from tests.test_device_execution_target import (
    Chat,
    DeviceDirs,
    DeviceFiles,
    on_device,
    stop,
    working,
)
from tools import codegraph_tools

PYTHON = '''\
def open_store(path):
    return Store(path)


class Store:
    def close(self):
        return None
'''

#: A device project with a call chain across two files: app.py calls make, which
#: calls lib.helper, so callers/callees/impact have a real graph to answer from.
APP = '''\
from lib import helper


def open_store(path):
    return make(path)


def make(path):
    return helper(path)
'''
LIB = '''\
def helper(path):
    return path
'''

REMOTE = "/home/user/remote_proj"


# -- the device ---------------------------------------------------------------------------
class DeviceFolders(DeviceFiles):
    """A node that brings the folder picker (``fs_list_dirs``), as grid-node does."""

    def __init__(self, folders=None) -> None:
        super().__init__()
        self.folders = list(folders or [])

    def tools(self):
        async def fs_list_dirs(arguments):
            self.calls.append(("fs_list_dirs", dict(arguments)))
            payload = {
                "current": arguments.get("path", "."),
                "parent": "",
                "default_workdir": "",
                "platform": "linux",
                "roots": [],
                "bookmarks": [],
                "dirs": [{"name": name, "path": name} for name in self.folders],
            }
            return [text(json.dumps(payload))]

        schema = {"type": "object", "properties": {}}
        return super().tools() + [
            ToolSpec("fs_list_dirs", "List the folders of the device", schema, fs_list_dirs, LOOK)
        ]


class Blind(Driver):
    """A node with no file methods at all: nothing here can be read, mirrored or indexed."""

    name = "blind"
    capabilities: list = []


@pytest.fixture
def fresh_hub(monkeypatch):
    hub = DeviceHub()
    monkeypatch.setattr(hub_module, "_hub", hub)
    return hub


@pytest.fixture(autouse=True)
def mirrors_here(tmp_path, monkeypatch):
    """No test writes into the real ``~/.grid``: each one mirrors beside itself."""
    monkeypatch.setenv("GRID_DEVICE_MIRROR_ROOT", str(tmp_path / "mirrors"))
    return tmp_path / "mirrors"


def _context(factory) -> SimpleNamespace:
    """A tool call as the SDK makes it, with the run's factory beside it."""
    return SimpleNamespace(
        context=SimpleNamespace(factory=factory, container_id=None),
        tool_name="init_codegraph",
        tool_call_id="t",
    )


async def init(factory, directory=None) -> str:
    arguments = {} if directory is None else {"directory": directory}
    return await codegraph_tools.init_codegraph.on_invoke_tool(
        _context(factory), json.dumps(arguments)
    )


def server_spaces(tmp_path, target="device:dev-1", workdir=""):
    """A chat's own workspace and the project and user spaces it reaches."""
    workspace, project, user = tmp_path / "chat", tmp_path / "project", tmp_path / "user"
    for space in (workspace, project, user):
        space.mkdir()
    (project / "PROJECT-ONLY.py").write_text(PYTHON)
    (user / "USER-ONLY.py").write_text(PYTHON)
    factory = Chat(target, workdir=workdir, workspace=workspace)
    factory.extra_roots = {"project": str(project), "user": str(user)}
    return factory, workspace, project, user


# -- a remote device is mirrored, then indexed --------------------------------------------
def device_project(driver, files=None, globs=None):
    """The files a node hands out, both ways it can name them."""
    driver.files.update(dict(files or {"app.py": APP, "lib.py": LIB}))
    driver.globs = list(globs if globs is not None else ["app.py", "lib.py"])
    return driver


async def test_a_remote_device_is_mirrored_and_its_code_indexed(fresh_hub, tmp_path):
    """The usual case: the device's folder is on another machine, so its sources
    are brought over and indexed - never a server space, and never "no index"."""
    factory, workspace, project, user = server_spaces(tmp_path)
    driver, tasks, end = await on_device(fresh_hub, workdir=REMOTE)
    device_project(driver)
    try:
        with working(factory):
            answer = await init(factory)
    finally:
        await stop(tasks, end)

    assert answer.startswith(
        f"✅ Local code index of the working folder of device test machine ({REMOTE}) is ready"
    )
    assert "2 files (2 parsed, 0 scanned)" in answer
    assert "Sources were mirrored from device test machine" in answer
    # The mirror is the index's home, and it holds the device's own relative paths.
    mirror = mirror_path("alice", "dev-1", REMOTE)
    assert (mirror / ".grid" / "codeindex.db").is_file()
    assert (mirror / "app.py").read_text() == APP
    assert (mirror / "lib.py").read_text() == LIB
    assert read_meta(mirror)["workdir"] == REMOTE
    # Both ways of asking: a glob found the files, a read brought them over.
    assert "fs_glob" in driver.methods() and "fs_read" in driver.methods()
    assert driver.arguments("fs_read")[0]["filepath"] in ("app.py", "lib.py")
    # Nothing of the server's own spaces is indexed or named.
    assert str(project) not in answer and str(user) not in answer
    assert "PROJECT-ONLY" not in answer and "USER-ONLY" not in answer
    for space in (workspace, project, user):
        assert not (space / ".grid" / "codeindex.db").exists()
    assert not (workspace / ".grid").exists()


async def test_a_device_without_a_reading_tool_gets_no_index_at_all(fresh_hub, tmp_path):
    """A node that cannot hand its files over is the only "no index here": it says
    so, and points at what does work on the device."""
    factory, workspace, project, user = server_spaces(tmp_path)
    driver, tasks, end = await on_device(fresh_hub, workdir=REMOTE, driver=Blind())
    try:
        with working(factory):
            answer = await init(factory)
    finally:
        await stop(tasks, end)

    assert answer.startswith("ℹ No code index was built")
    assert "device test machine" in answer and REMOTE in answer
    assert "offers no fs_read" in answer
    assert "file_read" in answer and "init_codegraph" in answer
    assert not (mirror_path("alice", "dev-1", REMOTE) / ".grid" / "codeindex.db").exists()
    for space in (workspace, project, user):
        assert not (space / ".grid" / "codeindex.db").exists()


async def test_a_device_folder_this_host_reads_is_indexed_alone(fresh_hub, tmp_path):
    """When the device's folder is a path of this very host and the node sees the
    same folders there, the index covers that folder and nothing else."""
    device = tmp_path / "dev"
    (device / "lib").mkdir(parents=True)
    (device / "app.py").write_text(PYTHON)
    (device / "lib" / "util.py").write_text("def util():\n    return 1\n")
    factory, workspace, project, user = server_spaces(tmp_path, workdir=str(device))

    driver = DeviceFolders(["lib"])
    driver, tasks, end = await on_device(fresh_hub, workdir=str(device), driver=driver)
    try:
        with working(factory):
            answer = await init(factory)
    finally:
        await stop(tasks, end)

    assert answer.startswith("✅")
    assert f"working folder of device test machine ({device})" in answer
    assert "2 files (2 parsed, 0 scanned)" in answer
    # One space only: the server's project and user are not part of it.
    assert "spaces" not in answer
    assert "/project" not in answer and "/user" not in answer
    assert str(project) not in answer and str(user) not in answer
    assert (device / ".grid" / "codeindex.db").is_file()
    for space in (workspace, project, user):
        assert not (space / ".grid" / "codeindex.db").exists()
    # The node was asked about its own folder, inside its working folder.
    assert driver.methods() == ["fs_list_dirs"]
    assert driver.arguments("fs_list_dirs")[0] == {
        "path": ".",
        "workdir": str(device),
        "allow_external": True,
    }


async def test_a_path_that_holds_other_folders_on_the_device_is_mirrored_not_indexed(
    fresh_hub, tmp_path
):
    """A server path may read like the device's and hold another project: while
    the node's listing disagrees, nothing is indexed over that path - the
    device's own files are mirrored instead."""
    device = tmp_path / "dev"
    (device / "server-code").mkdir(parents=True)
    (device / "server-code" / "app.py").write_text(PYTHON)
    factory, workspace, project, user = server_spaces(tmp_path, workdir=str(device))

    driver = DeviceFolders(["something-else"])
    device_project(driver)
    driver, tasks, end = await on_device(fresh_hub, workdir=str(device), driver=driver)
    try:
        with working(factory):
            answer = await init(factory)
    finally:
        await stop(tasks, end)

    assert answer.startswith("✅")
    assert f"working folder of device test machine ({device})" in answer
    assert "2 files (2 parsed, 0 scanned)" in answer
    assert "Sources were mirrored from device test machine" in answer
    # The server's folder of the same name held another project: it stays untouched.
    assert not (device / ".grid" / "codeindex.db").exists()
    mirror = mirror_path("alice", "dev-1", str(device))
    assert (mirror / ".grid" / "codeindex.db").is_file()
    assert (mirror / "app.py").read_text() == APP
    assert not (mirror / "server-code").exists()
    for space in (workspace, project, user):
        assert not (space / ".grid" / "codeindex.db").exists()


async def test_an_offline_device_is_an_error_not_the_servers_code(fresh_hub, tmp_path):
    """A chat pointed at a device that is not connected fails; it never falls
    back to indexing the server's spaces."""
    factory, workspace, project, user = server_spaces(tmp_path, target="device:dev-9")
    driver, tasks, end = await on_device(fresh_hub)
    try:
        with working(factory):
            answer = await init(factory)
    finally:
        await stop(tasks, end)

    assert answer.startswith("❌ CodeGraph: ")
    assert "No device dev-9" in answer
    assert "PROJECT-ONLY" not in answer and "USER-ONLY" not in answer
    for space in (workspace, project, user):
        assert not (space / ".grid" / "codeindex.db").exists()


# -- what `directory` means on a device ---------------------------------------------------
async def test_the_servers_working_directory_means_the_devices_folder(fresh_hub, tmp_path):
    """auto_run passes ``${working_directory}`` - the server's path. On a device it
    means where that device's tools start, not a server directory of that name."""
    device = tmp_path / "dev"
    device.mkdir()
    (device / "app.py").write_text(PYTHON)
    factory, workspace, project, user = server_spaces(tmp_path, workdir=str(device))

    driver = DeviceFolders([])
    driver, tasks, end = await on_device(fresh_hub, workdir=str(device), driver=driver)
    try:
        with working(factory):
            answer = await init(factory, directory=str(workspace))
    finally:
        await stop(tasks, end)

    assert answer.startswith("✅")
    assert "working folder of device test machine" in answer
    assert "1 files (1 parsed, 0 scanned)" in answer
    assert (device / ".grid" / "codeindex.db").is_file()
    assert not (workspace / ".grid" / "codeindex.db").exists()


@pytest.mark.parametrize("directory", ["../outside", "/etc", "/workspace"])
async def test_a_path_outside_the_devices_folder_is_refused(fresh_hub, tmp_path, directory):
    """Nothing above the device's working folder is ever opened, whatever the
    argument says - and the refusal is not an invitation to index the server."""
    device = tmp_path / "dev"
    device.mkdir()
    (device / "app.py").write_text(PYTHON)
    factory, workspace, project, user = server_spaces(tmp_path, workdir=str(device))

    driver = DeviceFolders([])
    driver, tasks, end = await on_device(fresh_hub, workdir=str(device), driver=driver)
    try:
        with working(factory):
            answer = await init(factory, directory=directory)
    finally:
        await stop(tasks, end)

    assert answer.startswith("ℹ No code index was built")
    assert "outside the device's working folder" in answer
    assert not (device / ".grid" / "codeindex.db").exists()
    for space in (workspace, project, user):
        assert not (space / ".grid" / "codeindex.db").exists()


# -- the MCP server of a device -----------------------------------------------------------
class _FakeServer:
    """An MCP server that starts and stops, without a child process."""

    def __init__(self) -> None:
        self.cleaned = False

    async def connect(self) -> None:
        return None

    async def cleanup(self) -> None:
        self.cleaned = True


def _mcp_servers(tmp_path, monkeypatch, seen):
    from core.factory import mcp as mcp_module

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
    monkeypatch.setattr(
        mcp_module, "ResilientMCPServerStdio", lambda **kwargs: seen.append(kwargs["params"]) or _FakeServer()
    )
    return mcp_module.McpServers(
        config, context_manager=None, container_id=None, container_workdir="/workspace"
    )


def test_a_config_that_declares_codegraph_as_mcp_starts_no_server(tmp_path, monkeypatch):
    """An old declaration of the code graph - ``codegraph`` with the MCP
    server_command - is answered by the nine tools of this process: nothing is
    spawned, not on the host and not inside the agent's container, where a child
    would die with ``No module named 'core'`` before answering a thing."""
    spawned = []
    servers = _mcp_servers(tmp_path, monkeypatch, spawned)
    workspace = tmp_path / "chat"
    workspace.mkdir()
    servers.roots_factory = Chat("device:dev-1", workdir=REMOTE, workspace=workspace)

    assert asyncio.run(servers.for_tools(["codegraph"])) == []
    assert asyncio.run(servers.get("codegraph")) is None
    assert spawned == [] and len(servers) == 0


# -- the index server answers for one folder, or for none --------------------------------
def test_the_index_server_answers_only_over_the_devices_folder(tmp_path, monkeypatch):
    """With a device's folder this server answers over it alone - the run's other
    roots and its own workspace stay silent."""
    server_workspace, other, device = (tmp_path / name for name in ("chat", "project", "dev"))
    for folder in (server_workspace, other, device):
        folder.mkdir()
    monkeypatch.setattr(codeindex_mcp, "_PROJECT", server_workspace)
    monkeypatch.setenv(codeindex_mcp.ROOTS_ENV, os.pathsep.join([str(other), str(server_workspace)]))
    monkeypatch.setenv(codeindex_mcp.DEVICE_WORKDIR_ENV, str(device))

    assert codeindex_mcp.device_workdir() == str(device)
    assert codeindex_mcp.all_roots() == [device.resolve()]
    note = codeindex_mcp.scope_note()
    assert "working folder of the device" in note
    assert str(device) in note
    assert "/project" not in note


def test_a_device_folder_this_host_cannot_read_answers_nothing(tmp_path, monkeypatch):
    """An empty value is "the device is elsewhere": no root at all, and an answer
    that says an index cannot be built here - never the server's code."""
    server_workspace = tmp_path / "chat"
    server_workspace.mkdir()
    monkeypatch.setattr(codeindex_mcp, "_PROJECT", server_workspace)
    monkeypatch.setenv(codeindex_mcp.ROOTS_ENV, str(server_workspace))
    monkeypatch.setenv(codeindex_mcp.DEVICE_WORKDIR_ENV, "")

    assert codeindex_mcp.all_roots() == []
    note = codeindex_mcp.scope_note()
    assert "cannot be built here" in note
    assert "file_read/grep_tool/glob_tool" in note


def test_the_index_server_never_builds_an_index_for_a_device(tmp_path, monkeypatch):
    """The index beside a device's folder is the one ``init_codegraph`` wrote: a
    question must not start a build over a folder nobody proved is the device's."""
    server_workspace, device = tmp_path / "chat", tmp_path / "dev"
    (device / "src").mkdir(parents=True)
    server_workspace.mkdir()
    (device / "src" / "app.py").write_text(PYTHON)
    monkeypatch.setattr(codeindex_mcp, "_PROJECT", server_workspace)
    monkeypatch.setenv(codeindex_mcp.ROOTS_ENV, str(server_workspace))
    monkeypatch.setenv(codeindex_mcp.DEVICE_WORKDIR_ENV, str(device))

    with codeindex_mcp._indexes() as scope:
        assert scope.opened == []
        assert scope.missing == [device.resolve()]
        note = scope.note()
    assert "not indexed yet" in note and "init_codegraph" in note
    assert not (device / ".grid" / "codeindex.db").exists()


# -- the nine codegraph tools over a mirrored device -------------------------------------
async def indexed_device(fresh_hub, tmp_path, monkeypatch, files=None):
    """A chat on a remote device, indexed: (mirror, node, chat, stop)."""
    factory, workspace, project, user = server_spaces(tmp_path)
    driver, tasks, end = await on_device(fresh_hub, workdir=REMOTE)
    device_project(driver, files=files)
    try:
        with working(factory):
            answer = await init(factory)
        assert answer.startswith("✅"), answer

        mirror = mirror_path("alice", "dev-1", REMOTE)
        # What core.factory.mcp tells the child of a chat on this device.
        monkeypatch.setattr(codeindex_mcp, "_PROJECT", workspace.resolve())
        monkeypatch.delenv(codeindex_mcp.ROOTS_ENV, raising=False)
        monkeypatch.setenv(codeindex_mcp.DEVICE_WORKDIR_ENV, str(mirror))
        monkeypatch.setenv(codeindex_mcp.DEVICE_DISPLAY_ENV, REMOTE)
    except BaseException:
        await stop(tasks, end)
        raise
    # The node stays connected: the caller may mirror again through it.
    return mirror, driver, workspace, tasks, end


async def codegraph_tool(client, tool, **arguments):
    """One ``codegraph_*`` call as an agent makes it: the JSON answer, decoded."""
    result = await client.call_tool(tool, arguments)
    return json.loads(result.content[0].text)


async def test_the_nine_codegraph_tools_answer_for_a_remote_device(fresh_hub, tmp_path, monkeypatch):
    """Every codegraph tool of the index server answers from the device's code:
    its symbols, its calls, its source - in the device's own relative paths."""
    from mcp.shared.memory import create_connected_server_and_client_session

    mirror, _driver, workspace, tasks, end = await indexed_device(fresh_hub, tmp_path, monkeypatch)
    server = codeindex_mcp.build_server(workspace.resolve())

    async with create_connected_server_and_client_session(server) as client:
        listed = {tool.name for tool in (await client.list_tools()).tools}
        assert {
            "search", "context", "callers", "callees", "impact",
            "node", "files", "status", "reindex",
        } <= listed

        found = await codegraph_tool(client, "search", query="open_store")
        assert [(item["name"], item["path"]) for item in found["items"]] == [("open_store", "app.py")]
        assert REMOTE in found["note"] and str(mirror) not in found["note"]

        shape = await codegraph_tool(client, "context", query="helper")
        assert "lib.py" in {symbol["path"] for symbol in shape["symbols"]}
        assert ("lib.py", 1) in [tuple(pair) for pair in shape["files"]]

        callers = await codegraph_tool(client, "callers", name="helper")
        assert callers["symbol"].endswith("helper")
        # ``make`` calls the device's helper; app.py's import of it is an edge too.
        calling = [item for item in callers["items"] if item["edge"] == "calls"]
        assert [item["path"] for item in calling] == ["app.py"]
        assert [item["qualname"] for item in calling] == ["app.make"]
        assert {item["qualname"] for item in callers["items"]} == {"app", "app.make"}

        callees = await codegraph_tool(client, "callees", name="open_store")
        assert [item["qualname"] for item in callees["items"]] == ["app.make"]
        assert [item["path"] for item in callees["items"]] == ["app.py"]

        impact = await codegraph_tool(client, "impact", name="helper", depth=3)
        reached = {item["qualname"] for item in impact["items"]}
        assert {"app.make", "app.open_store"} <= reached
        assert {item["path"] for item in impact["items"]} == {"app.py"}

        detailed = await codegraph_tool(client, "node", name="make")
        assert detailed["path"] == "app.py"
        assert "def make(path):" in detailed["source"]
        assert [item["qualname"] for item in detailed["callers"]] == ["app.open_store"]
        assert [item["qualname"] for item in detailed["callees"]] == ["lib.helper"]
        assert str(mirror) not in json.dumps(detailed)

        listed_files = await codegraph_tool(client, "files")
        assert [item["path"] for item in listed_files["items"]] == ["app.py", "lib.py"]
        assert all(item["symbols"] for item in listed_files["items"])

        status = await codegraph_tool(client, "status")
        assert [space["root"] for space in status["spaces"]] == [REMOTE]
        assert status["spaces"][0]["files"] == 2
        assert "mirrored from the device at" in status["note"]
        assert str(mirror) not in json.dumps(status)
        # The server's own spaces are not part of the answer, by name or by root.
        assert str(workspace) not in json.dumps(status)

        rebuilt = await codegraph_tool(client, "reindex")
        assert [space["root"] for space in rebuilt["spaces"]] == [REMOTE]
        assert rebuilt["spaces"][0]["files_seen"] == 2
        assert rebuilt["mirror"]["synced_at"]
        assert "call init_codegraph in the run" in rebuilt["note"]

    # A reindex over the mirror is a real build: it kept the device's symbols.
    assert (mirror / ".grid" / "codeindex.db").is_file()
    with codeindex_mcp._indexes() as scope:
        assert [root for root, _connection in scope.opened] == [mirror.resolve()]
    await stop(tasks, end)


async def test_a_changed_file_is_read_again_and_a_vanished_one_leaves_the_index(
    fresh_hub, tmp_path, monkeypatch
):
    """A second init_codegraph brings over only what changed, drops what the
    device no longer has, and the index answers the device's current code."""
    from mcp.shared.memory import create_connected_server_and_client_session

    from core.devices import mirror as mirror_module

    mirror, driver, workspace, tasks, end = await indexed_device(fresh_hub, tmp_path, monkeypatch)
    assert (mirror / "lib.py").read_text() == LIB

    # Nothing changed on the device: not one file is rewritten.
    driver.calls.clear()
    from core.devices import execution

    target = execution.chosen(Chat("device:dev-1"))
    report = await mirror_module.mirror_device_folder(target)
    assert (report.files, report.written, report.unchanged, report.removed) == (2, 0, 2, 0)

    # app.py changes and lib.py disappears on the device.
    driver.files["app.py"] = APP.replace("return helper(path)", "return helper(path) + 1")
    driver.globs = ["app.py"]
    from core.devices import execution

    target = execution.chosen(Chat("device:dev-1"))
    report = await mirror_module.mirror_device_folder(target)
    assert (report.files, report.written, report.removed) == (1, 1, 1)
    assert "+ 1" in (mirror / "app.py").read_text()
    assert not (mirror / "lib.py").exists()
    # The index over the changed mirror holds the changed code, and only it.
    from core.codeindex import build as build_index

    build_index(mirror)
    server = codeindex_mcp.build_server(workspace.resolve())
    async with create_connected_server_and_client_session(server) as client:
        listed_files = await codegraph_tool(client, "files")
        assert [item["path"] for item in listed_files["items"]] == ["app.py"]
        assert isinstance(await codegraph_tool(client, "search", query="helper"), dict)
    await stop(tasks, end)


# -- the cloud is unchanged ---------------------------------------------------------------
async def test_the_cloud_still_indexes_every_space_the_run_reaches(tmp_path):
    factory, workspace, project, user = server_spaces(tmp_path, target="cloud")
    (workspace / "app.py").write_text(PYTHON)

    answer = await init(factory)

    assert answer.startswith("✅")
    assert "3 spaces" in answer and "3 files" in answer
    assert "/project" in answer and "/user" in answer
    for space in (workspace, project, user):
        assert (space / ".grid" / "codeindex.db").is_file()


def test_the_index_server_of_the_cloud_answers_for_every_space(tmp_path, monkeypatch):
    server_workspace, project = tmp_path / "chat", tmp_path / "project"
    for folder in (server_workspace, project):
        folder.mkdir()
    monkeypatch.delenv(codeindex_mcp.DEVICE_WORKDIR_ENV, raising=False)
    monkeypatch.setattr(codeindex_mcp, "_PROJECT", server_workspace)
    monkeypatch.setenv(codeindex_mcp.ROOTS_ENV, os.pathsep.join([str(project), str(server_workspace)]))

    assert codeindex_mcp.device_workdir() is None
    assert codeindex_mcp.all_roots() == [server_workspace.resolve(), project.resolve()]
    assert codeindex_mcp.scope_note() == ""


# -- the nine tools of a run, on a device: the same graph, in this process ----------------
async def _answer(context, tool, **arguments):
    """One codegraph tool of the run, as an agent calls it: the JSON answer, decoded."""
    return json.loads(await tool.on_invoke_tool(context, json.dumps(arguments)))


async def test_the_native_tools_answer_for_a_mirrored_device(fresh_hub, tmp_path):
    """Every codegraph tool of the run answers from the device's code: its symbols,
    its calls, its source - in the device's own relative paths, never the mirror's."""
    factory, workspace, project, user = server_spaces(tmp_path)
    driver, tasks, end = await on_device(fresh_hub, workdir=REMOTE)
    device_project(driver)
    mirror = mirror_path("alice", "dev-1", REMOTE)
    try:
        with working(factory):
            assert (await init(factory)).startswith("✅")
            context = _context(factory)

            found = await _answer(context, codegraph_tools.codegraph_search, query="open_store")
            assert [(item["name"], item["path"]) for item in found["items"]] == [("open_store", "app.py")]
            assert REMOTE in found["note"] and mirror.as_posix() not in json.dumps(found)

            callers = await _answer(context, codegraph_tools.codegraph_callers, name="helper")
            assert [item["qualname"] for item in callers["items"] if item["edge"] == "calls"] == ["app.make"]
            assert {item["path"] for item in callers["items"]} == {"app.py"}

            detailed = await _answer(context, codegraph_tools.codegraph_node, name="make")
            assert detailed["path"] == "app.py" and "def make(path):" in detailed["source"]
            assert [item["qualname"] for item in detailed["callers"]] == ["app.open_store"]
            assert mirror.as_posix() not in json.dumps(detailed)

            listed = await _answer(context, codegraph_tools.codegraph_files)
            assert [item["path"] for item in listed["items"]] == ["app.py", "lib.py"]

            status = await _answer(context, codegraph_tools.codegraph_status)
            assert [space["root"] for space in status["spaces"]] == [REMOTE]
            assert status["spaces"][0]["files"] == 2
            # Not one path of the server's own spaces, by name or by root.
            assert str(workspace) not in json.dumps(status) and str(project) not in json.dumps(status)
    finally:
        await stop(tasks, end)

    # Nothing of the server's own spaces was indexed for the questions.
    for space in (workspace, project, user):
        assert not (space / ".grid" / "codeindex.db").exists()


async def test_reindex_of_a_device_rebuilds_over_the_mirror(fresh_hub, tmp_path):
    """``codegraph_reindex`` rebuilds over the copy init_codegraph wrote - never
    over a device folder this host only guessed - and says where the code came from."""
    factory, _workspace, _project, _user = server_spaces(tmp_path)
    driver, tasks, end = await on_device(fresh_hub, workdir=REMOTE)
    device_project(driver)
    mirror = mirror_path("alice", "dev-1", REMOTE)
    try:
        with working(factory):
            assert (await init(factory)).startswith("✅")
            (mirror / "extra.py").write_text("def extra():\n    return 1\n")

            rebuilt = await _answer(_context(factory), codegraph_tools.codegraph_reindex)

            assert [space["root"] for space in rebuilt["spaces"]] == [REMOTE]
            assert rebuilt["spaces"][0]["files_seen"] == 3
            assert rebuilt["mirror"]["synced_at"]
            assert "call init_codegraph in the run" in rebuilt["note"]
    finally:
        await stop(tasks, end)
    assert (mirror / ".grid" / "codeindex.db").is_file()


async def test_a_question_on_an_unindexed_device_asks_for_init_codegraph(fresh_hub, tmp_path):
    """A device's folder is never indexed by a question: only init_codegraph holds
    the node's socket to mirror it. Until then the answer says so - in the same
    JSON every other answer has - and the server's spaces stay out of it."""
    factory, workspace, project, user = server_spaces(tmp_path)
    driver, tasks, end = await on_device(fresh_hub, workdir=REMOTE)
    device_project(driver)
    mirror = mirror_path("alice", "dev-1", REMOTE)
    try:
        with working(factory):
            context = _context(factory)

            answer = await _answer(context, codegraph_tools.codegraph_search, query="open_store")
            status = await _answer(context, codegraph_tools.codegraph_status)
    finally:
        await stop(tasks, end)

    assert answer["items"] == []
    assert "No code index of the working folder of device test machine" in answer["note"]
    assert "call init_codegraph first" in answer["note"]
    assert status["spaces"] == [] and "call init_codegraph first" in status["note"]
    # Nothing asked the device for files, and nothing was built anywhere.
    assert driver.calls == []
    assert not (mirror / ".grid" / "codeindex.db").exists()
    for space in (workspace, project, user):
        assert not (space / ".grid" / "codeindex.db").exists()


async def test_a_question_on_an_offline_device_names_the_device(fresh_hub, tmp_path):
    """A chat pointed at a device that is not connected is told about its device,
    never answered from the server's own code."""
    factory, workspace, project, user = server_spaces(tmp_path, target="device:dev-9")
    driver, tasks, end = await on_device(fresh_hub)
    try:
        with working(factory):
            answer = await _answer(_context(factory), codegraph_tools.codegraph_search, query="open_store")
    finally:
        await stop(tasks, end)

    assert answer["items"] == []
    assert "No device dev-9" in answer["note"]
    assert "PROJECT-ONLY" not in json.dumps(answer)
    for space in (workspace, project, user):
        assert not (space / ".grid" / "codeindex.db").exists()
