"""workspace_overview on a chat that works on a device: the device's folder, never the server's.

The server's spaces (``/project``, ``/user``) belong to the chat's space here; a
chat pointed at the user's PC must describe that PC's working folder instead, and
say nothing about folders the machine it runs on happens to have.
"""

import json
from types import SimpleNamespace

import pytest

from core.devices import hub as hub_module
from core.devices.hub import DeviceHub
from grid_node.node import LOOK, ToolSpec, text
from tests.test_device_execution_target import (
    Chat,
    DeviceFiles,
    _load,
    on_device,
    stop,
    working,
)

workspace_tools = _load("workspace_tools")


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


class DeviceNoScan(DeviceFolders):
    """A node whose scan fails: only the folder picker answers."""

    def tools(self):
        return [spec for spec in super().tools() if spec.name != "fs_glob"]


@pytest.fixture
def fresh_hub(monkeypatch):
    hub = DeviceHub()
    monkeypatch.setattr(hub_module, "_hub", hub)
    return hub


def _context(factory) -> SimpleNamespace:
    """A tool call as the SDK makes it, with the run's factory beside it."""
    return SimpleNamespace(
        context=SimpleNamespace(factory=factory, container_id=None),
        tool_name="workspace_overview",
        tool_call_id="t",
    )


async def invoke(factory, **arguments) -> str:
    return await workspace_tools.workspace_overview.on_invoke_tool(
        _context(factory), json.dumps(arguments)
    )


async def test_the_device_folder_is_listed_and_the_servers_spaces_are_not(fresh_hub, tmp_path):
    project, user = tmp_path / "project", tmp_path / "user"
    project.mkdir()
    user.mkdir()
    (project / "PROJECT-ONLY.txt").write_text("")
    (user / "USER-ONLY.txt").write_text("")

    driver = DeviceFolders(["src"])
    driver.globs = ["notes.txt", ".gitignore", ".grid/state.json", "src/app.py"]
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        # The chat's space here has /project and /user; the device's folder is not it.
        factory.extra_roots = {"project": str(project), "user": str(user)}
        with working(factory):
            answer = await invoke(factory)
    finally:
        await stop(tasks, end)

    assert answer.splitlines()[0] == (
        "🖥 test machine (Linux/macOS), working folder /home/user/proj"
    )
    assert "/home/user/proj: 4 entries, 2 of them not service entries" in answer
    assert "  src/" in answer and "  notes.txt  (file)" in answer
    assert "  .grid/  [service]" in answer and "  .gitignore  (file)  [service]" in answer
    # Nothing of the server's own spaces: the overview is of the device.
    assert "/project:" not in answer and "/user:" not in answer
    assert str(project) not in answer and str(user) not in answer
    assert "PROJECT-ONLY" not in answer and "USER-ONLY" not in answer
    # The folder picker is asked for the device's folder, inside its working folder.
    picker = driver.arguments("fs_list_dirs")[0]
    assert picker == {"path": ".", "workdir": "/home/user/proj", "allow_external": True}


async def test_a_node_without_a_folder_picker_is_listed_by_its_scan(fresh_hub):
    driver = DeviceFiles()
    driver.globs = ["src/a.py", "README.md"]
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            answer = await invoke(factory)
    finally:
        await stop(tasks, end)

    assert "  src/" in answer and "  README.md  (file)" in answer
    assert "No files matched" not in answer
    # A method the node does not bring is never called: the scan names folders too.
    assert driver.methods() == ["fs_glob"]


async def test_a_subfolder_of_the_device_is_named_in_full(fresh_hub):
    driver = DeviceFiles()
    driver.globs = ["a.py", "deep/b.py"]
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            answer = await invoke(factory, directory="src")
    finally:
        await stop(tasks, end)

    assert "/home/user/proj/src: 2 entries, 2 of them not service entries" in answer
    assert "  deep/" in answer and "  a.py  (file)" in answer
    arguments = driver.arguments("fs_glob")[0]
    assert arguments == {
        "pattern": "*",
        "directory": "src",
        "max_results": workspace_tools.DEVICE_SCAN_LIMIT,
        "workdir": "/home/user/proj",
        "allow_external": True,
    }


async def test_a_windows_device_names_its_folder_with_backslashes(fresh_hub):
    driver, tasks, end = await on_device(
        fresh_hub, workdir="D:\\work\\app", platform="windows-amd64"
    )
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            answer = await invoke(factory, directory="src")
    finally:
        await stop(tasks, end)

    assert answer.splitlines()[0] == (
        "🖥 test machine (Windows), working folder D:\\work\\app"
    )
    assert "D:\\work\\app\\src: 0 entries, 0 of them not service entries - no user files" in answer


async def test_an_offline_device_is_an_error_not_the_servers_disk(fresh_hub, tmp_path):
    (tmp_path / "SERVER-ONLY.txt").write_text("")
    driver, tasks, end = await on_device(fresh_hub)
    try:
        factory = Chat("device:dev-9", workspace=tmp_path)
        with working(factory):
            answer = await invoke(factory)
    finally:
        await stop(tasks, end)

    assert answer.startswith("❌ Overview error: No device dev-9")
    assert "SERVER-ONLY" not in answer
    assert driver.methods() == []


async def test_a_folder_of_service_entries_only_has_no_user_files(fresh_hub):
    driver = DeviceFiles()
    driver.globs = [".gitignore", ".beads/issues.jsonl", ".grid/memory.sqlite"]
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            answer = await invoke(factory)
    finally:
        await stop(tasks, end)

    assert "3 entries, 0 of them not service entries - no user files" in answer
    assert "  .beads/  [service]" in answer and "  .grid/  [service]" in answer


async def test_a_long_listing_is_capped_and_counted(fresh_hub):
    driver = DeviceFiles()
    driver.globs = [f"f{index:03}.txt" for index in range(workspace_tools.MAX_ENTRIES + 5)]
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            answer = await invoke(factory)
    finally:
        await stop(tasks, end)

    assert "... and 5 more" in answer


async def test_a_name_that_looks_like_a_note_is_still_a_file(fresh_hub):
    driver = DeviceFiles()
    driver.globs = ["(draft).md", "...notes.md"]
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            answer = await invoke(factory)
    finally:
        await stop(tasks, end)

    assert "  (draft).md  (file)" in answer
    assert "  ...notes.md  (file)" in answer
    assert "2 entries, 2 of them not service entries" in answer


async def test_a_failed_scan_is_reported_with_the_folders_it_knows(fresh_hub):
    driver = DeviceNoScan(["src"])
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            answer = await invoke(factory)
    finally:
        await stop(tasks, end)

    assert "  src/" in answer
    assert "(files could not be listed:" in answer


async def test_the_cloud_still_lists_the_servers_other_spaces(fresh_hub, tmp_path):
    workspace, project = tmp_path / "chat", tmp_path / "project"
    workspace.mkdir()
    project.mkdir()
    (project / "p.txt").write_text("")

    factory = Chat(workspace=workspace)
    factory.extra_roots = {"project": str(project)}
    with working(factory):
        answer = await invoke(factory)

    assert "/project: 1 entries, 1 of them not service entries" in answer
    assert "  p.txt  (0 B)" in answer
    assert "🖥" not in answer
