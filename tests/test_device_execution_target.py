"""A chat that works on a device: its tools, its paths, its prompt and its switch.

The base tools keep their names, arguments and answers, and run on the device
the conversation chose (``execution_target`` in its metadata). Paths are judged
by that device's rules - Windows or POSIX - relative to its working folder, and
what leaves the folder is an outside action the user is asked about.
"""

import asyncio
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agents import function_tool

from core.action_policy import ActionGate
from core.action_routing import route_call
from core.devices import execution
from core.devices import hub as hub_module
from core.devices.hub import DeviceError, DeviceHub
from core.factory.auto_run import AutoRunTools
from core.factory.execution import (
    EXECUTION_TARGET_KEY,
    EXECUTION_WORKDIR_KEY,
    EXECUTION_WORKDIRS_KEY,
    ExecutionTargets,
    workdirs_of,
)
from core.managers.instructions_builder import InstructionsBuilder
from core.tool_threads import install as install_tool_threads
from grid_node.node import DO, LOOK, RUN, Driver, Node, ToolSpec, text
from schemas.action_policy import ActionPolicyConfig
from tests.test_device_hub import connected
from utils.path_utils import reset_current_factory, set_current_factory
from utils.tool_effects import read, write
from web_chat.session import ChatSession
from web_chat.space import UserSpace

# The example system's tools are plain functions in their own package: loaded by
# path, as a deployment loads them, so `tools` here stays Grid's own package.
TOOLS_DIR = Path(__file__).resolve().parents[1] / "examples" / "coder" / "tools"


def _load(name: str):
    module_name = f"coder_{name}"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, TOOLS_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


# Tools run in worker threads and reach the device's session on the server's
# loop; the decorator that arranges it must be installed before they are made.
install_tool_threads()
file_tools = _load("file_tools")
search_tools = _load("search_tools")
bash_tool_module = _load("bash_tool")
workspace_tools = _load("workspace_tools")


# -- the device ---------------------------------------------------------------------------
class DeviceFiles(Driver):
    """A node's file system and shell: ``fs_*`` and ``shell_exec`` as grid-node answers."""

    name = "files"
    capabilities = ["files", "shell"]

    def __init__(self) -> None:
        self.calls = []
        self.files = {}
        self.globs = []
        self.greps = []
        self.shell = {}
        self.packages = {}

    def methods(self):
        return [method for method, _arguments in self.calls]

    def arguments(self, method):
        return [arguments for name, arguments in self.calls if name == method]

    def tools(self):
        async def fs_read(arguments):
            self.calls.append(("fs_read", dict(arguments)))
            return [text(self.files.get(arguments.get("filepath"), ""))]

        async def fs_write(arguments):
            self.calls.append(("fs_write", dict(arguments)))
            self.files[arguments["filepath"]] = arguments.get("content", "")
            return [text(f"Wrote {len(arguments.get('content', ''))} bytes to {arguments['filepath']}.")]

        async def fs_append(arguments):
            self.calls.append(("fs_append", dict(arguments)))
            added = arguments.get("content", "")
            self.files[arguments["filepath"]] = self.files.get(arguments["filepath"], "") + added
            return [text(f"Appended {len(added.encode())} bytes to {arguments['filepath']}.")]

        async def fs_edit(arguments):
            self.calls.append(("fs_edit", dict(arguments)))
            return [text(f"Applied 1 hunk(s) to {arguments['filepath']}.")]

        async def fs_glob(arguments):
            self.calls.append(("fs_glob", dict(arguments)))
            if not self.globs:
                return [text(f'No files matched "{arguments["pattern"]}" in {arguments.get("directory", ".")}.')]
            header = f'{len(self.globs)} match(es) for "{arguments["pattern"]}" in {arguments.get("directory", ".")}:'
            return [text(header + "\n" + "\n".join(self.globs))]

        async def fs_grep(arguments):
            self.calls.append(("fs_grep", dict(arguments)))
            if not self.greps:
                return [text(f'No matches for "{arguments["pattern"]}" in {arguments.get("directory", ".")}.')]
            header = f'{len(self.greps)} match(es) for "{arguments["pattern"]}" in {arguments.get("directory", ".")}:'
            return [text(header + "\n" + "\n".join(self.greps))]

        async def shell_exec(arguments):
            self.calls.append(("shell_exec", dict(arguments)))
            code, out, err = self.shell.get(arguments["command"], (0, "done\n", ""))
            return [text(json.dumps({"exit_code": code, "stdout": out, "stderr": err, "timed_out": False}))]

        async def tool_exec(arguments):
            self.calls.append(("tool_exec", dict(arguments)))
            return [text(self.packages.get(arguments["fn"], "ok"))]

        schema = {"type": "object", "properties": {}}
        return [
            ToolSpec("fs_read", "Read a file", schema, fs_read, LOOK),
            ToolSpec("fs_write", "Write a file", schema, fs_write, RUN),
            ToolSpec("fs_append", "Append to a file", schema, fs_append, RUN),
            ToolSpec("fs_edit", "Edit a file", schema, fs_edit, RUN),
            ToolSpec("fs_glob", "Find files", schema, fs_glob, LOOK),
            ToolSpec("fs_grep", "Search files", schema, fs_grep, LOOK),
            ToolSpec("shell_exec", "Run a command", schema, shell_exec, RUN),
            ToolSpec("tool_exec", "Run a package function", schema, tool_exec, DO),
        ]


class DeviceDirs(DeviceFiles):
    """A node whose ``fs_list_dirs`` describes the whole folder, as grid-node does.

    ``tree`` is what the folder holds: ``{name: {"kind": "dir"|"file", "size":
    bytes, "children": n, "unreadable": True}}``. Sizes and counts are real, the
    picker's ``dirs`` keeps visible folders only, and ``entries`` carries every
    item - hidden service folders and files included.
    """

    def __init__(self, tree=None) -> None:
        super().__init__()
        self.tree = dict(tree or {})
        self.entries_truncated = False

    def tools(self):
        async def fs_list_dirs(arguments):
            self.calls.append(("fs_list_dirs", dict(arguments)))
            entries = []
            for name, item in self.tree.items():
                kind = item.get("kind", "dir" if "children" in item else "file")
                entry = {"name": name, "path": name, "kind": kind}
                if kind == "dir":
                    entry["children"] = item.get("children", 0)
                else:
                    entry["size"] = item.get("size", 0)
                if item.get("unreadable"):
                    entry["unreadable"] = True
                entries.append(entry)
            payload = {
                "current": arguments.get("path", "."),
                "parent": "",
                "default_workdir": "",
                "platform": "linux",
                "roots": [],
                "bookmarks": [],
                "dirs": [
                    {"name": name, "path": name}
                    for name, item in self.tree.items()
                    if item.get("kind", "dir" if "children" in item else "file") == "dir"
                    and not name.startswith(".")
                ],
                "entries": entries,
            }
            if self.entries_truncated:
                payload["entries_truncated"] = True
            return [text(json.dumps(payload))]

        schema = {"type": "object", "properties": {}}
        return super().tools() + [
            ToolSpec("fs_list_dirs", "List the folders of the device", schema, fs_list_dirs, LOOK)
        ]


def device_node(workdir: str, platform: str):
    """A node that names the folder it works in and the system it is, as grid-node does."""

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


async def on_device(hub, *, workdir="/home/user/proj", platform="linux-x86_64", driver=None, device_id="dev-1"):
    """(driver, tasks, tunnel) of a device connected to *hub*, working in *workdir*."""
    driver = driver or DeviceFiles()
    tasks, end = await connected(hub, driver, device_id=device_id, user="alice",
                                node_class=device_node(workdir, platform))
    return driver, tasks, end


async def stop(tasks, end):
    await end.close()
    await asyncio.gather(*tasks, return_exceptions=True)


# -- what the tools read ----------------------------------------------------------------
class MemoryStore:
    """The conversation metadata a factory reads, without a store on disk."""

    def __init__(self, conversation="ctx-1"):
        self.metadata = {}
        self.conversation = conversation

    def get_context_metadata(self, context_id):
        return dict(self.metadata.get(context_id, {}))

    def update_context_metadata(self, context_id, updates, **_kwargs):
        self.metadata.setdefault(context_id, {}).update(updates)
        return True

    def get_current_context_id(self):
        return self.conversation


class _Config:
    """The one setting the path policy reads: where this run's files live."""

    def __init__(self, workspace):
        self._workspace = workspace

    def get_working_directory(self):
        return str(self._workspace)


class Chat(ExecutionTargets):
    """A factory as the tools see it: the chat's target and whose devices it may use."""

    def __init__(self, target="cloud", workdir="", user="alice", conversation="ctx-1", workspace=None):
        self.execution_target, self.execution_workdir = target, workdir
        self.config = _Config(workspace or Path.cwd())
        self.execution_user = user
        self._conversation = conversation
        self.context_manager = MemoryStore(conversation)
        self.container_id = None
        if target and target.casefold() != "cloud":
            # A chat that chose a device: the choice lives in its metadata.
            self.context_manager.metadata[conversation] = {
                EXECUTION_TARGET_KEY: target, EXECUTION_WORKDIR_KEY: workdir,
            }

    def get_active_context_id(self):
        return self.context_manager.conversation


@contextmanager
def working(factory):
    """Bind *factory* as the one the tools resolve paths and devices through."""
    set_current_factory(factory)
    try:
        yield factory
    finally:
        reset_current_factory()


async def invoke(tool, **arguments):
    """One tool call as the SDK makes it: the arguments as JSON, the answer as text."""
    return await tool.on_invoke_tool(SimpleNamespace(context=None), json.dumps(arguments))


# -- choosing the target -----------------------------------------------------------------
async def test_a_chat_works_on_its_device_and_the_devices_folder(fresh_hub):
    driver, tasks, end = await on_device(fresh_hub, workdir="/home/user/proj")
    try:
        factory = Chat("device:dev-1")
        target = execution.chosen(factory)
        assert (target.device_id, target.name) == ("dev-1", "test machine")
        assert target.platform == execution.POSIX and target.workdir == "/home/user/proj"
        assert target.user == "alice" and target.holder == "ctx-1"
        # A folder of the chat's own wins over the device's default one.
        chosen_folder = execution.chosen(Chat("device:dev-1", "/home/user/proj/src"))
        assert chosen_folder.workdir == "/home/user/proj/src"
        # A chat that works here names no device at all.
        assert execution.chosen(Chat()) is None
    finally:
        await stop(tasks, end)


async def test_a_device_the_user_does_not_have_is_an_error_never_the_servers_disk(fresh_hub):
    driver, tasks, end = await on_device(fresh_hub)
    try:
        with pytest.raises(DeviceError, match="No device dev-9"):
            execution.chosen(Chat("device:dev-9"))
        # Another user's device is not this chat's either.
        with pytest.raises(DeviceError, match="No device dev-1"):
            execution.chosen(Chat("device:dev-1", user="bob"))
        with working(Chat("device:dev-9")):
            answer = await invoke(file_tools.file_write, filepath="notes.txt", content="x")
        assert answer.startswith("❌ Write error: No device dev-9")
        assert not Path("notes.txt").exists()
        assert driver.methods() == []
    finally:
        await stop(tasks, end)


def test_targets_name_devices_and_the_cloud():
    assert execution.device_id_of("device:dev-1") == "dev-1"
    assert execution.device_id_of("device:../../etc") is None
    assert execution.device_id_of("device:") is None
    assert execution.device_id_of("cloud") is None and execution.device_id_of(None) is None
    assert execution.target_for("dev-1") == "device:dev-1"


# -- the base tools, on the device --------------------------------------------------------
async def test_the_file_tools_run_on_the_device(fresh_hub):
    driver, tasks, end = await on_device(fresh_hub, workdir="D:\\work\\app", platform="windows-amd64")
    try:
        driver.files["src/app.py"] = "line one\nline two\n"
        with working(Chat("device:dev-1")):
            written = await invoke(file_tools.file_write, filepath="src/app.py", content="print(1)\n", overwrite=True)
            read_back = await invoke(file_tools.file_read, filepath="src/app.py")
            appended = await invoke(file_tools.file_append, filepath="src/app.py", content="more\n")
            edited = await invoke(file_tools.file_edit, filepath="src/app.py", patch_content="*** Begin Patch\n")
        # The same answers the tools give here: the device only replaces the disk.
        assert written == "📝 File overwritten: src/app.py (2 lines, 9 bytes)"
        # The write above replaced the file, so the read shows the new content.
        assert read_back.startswith("📄 src/app.py (2 lines):") and "print(1)" in read_back
        assert appended == "✅ Appended to src/app.py: 1 lines, 5 bytes"
        assert edited == "✅ File updated: src/app.py (1 patch hunk(s))"

        assert driver.methods() == ["fs_write", "fs_read", "fs_append", "fs_edit"]
        for arguments in driver.arguments("fs_write"):
            # The device's folder and its freedom of path: the user was already
            # asked about anything outside it by the action policy.
            assert arguments["workdir"] == "D:\\work\\app" and arguments["allow_external"] is True
        assert driver.arguments("fs_write")[0]["filepath"] == "src/app.py"
        assert driver.arguments("fs_write")[0]["content"] == "print(1)\n"
        assert driver.arguments("fs_write")[0]["overwrite"] is True
        assert driver.arguments("fs_append")[0]["content"] == "more\n"
        assert driver.arguments("fs_edit")[0]["patch_content"].startswith("*** Begin Patch")
        assert driver.files["src/app.py"] == "print(1)\nmore\n"
    finally:
        await stop(tasks, end)


async def test_reading_a_part_of_a_file_names_the_lines_it_gives(fresh_hub):
    driver, tasks, end = await on_device(fresh_hub)
    try:
        driver.files["a.txt"] = "one\ntwo\nthree\n"
        with working(Chat("device:dev-1")):
            answer = await invoke(file_tools.file_read, filepath="a.txt", offset=1, limit_lines=2)
        assert answer.startswith("📄 a.txt (lines 2–")
        arguments = driver.arguments("fs_read")[0]
        assert (arguments["offset"], arguments["limit_lines"]) == (1, 2)
    finally:
        await stop(tasks, end)


async def test_glob_and_grep_search_on_the_device(fresh_hub):
    driver, tasks, end = await on_device(fresh_hub)
    try:
        driver.globs = ["src/a.py", "src/b.py"]
        driver.greps = ["src/a.py:3: import os"]
        with working(Chat("device:dev-1")):
            found = await invoke(search_tools.glob_tool, pattern="*.py", directory="src")
            matched = await invoke(search_tools.grep_tool, pattern="import", directory="src")
            # The node has nothing under *.rs, and says so in the tools' words.
            driver.globs = []
            empty = await invoke(search_tools.glob_tool, pattern="*.rs")
        assert found.startswith("🔍 Found 2 results for pattern '*.py':") and "src/a.py" in found
        assert matched.startswith("🔍 Found 1 matches for 'import'") and "import os" in matched
        assert empty == "🔍 Nothing found for pattern '*.rs' in '.'"
        assert driver.arguments("fs_glob")[0] == {
            "pattern": "*.py", "directory": "src", "max_results": 100,
            "workdir": "/home/user/proj", "allow_external": True,
        }
        assert driver.arguments("fs_grep")[0]["pattern"] == "import"
        assert driver.arguments("fs_grep")[0]["case_sensitive"] is False
    finally:
        await stop(tasks, end)


async def test_bash_runs_its_command_on_the_device(fresh_hub):
    driver, tasks, end = await on_device(fresh_hub, workdir="D:\\work\\app", platform="windows-amd64")
    try:
        driver.shell["pytest -q"] = (1, "2 passed\n", "one warning\n")
        driver.shell["timeout 5 sleep 9"] = (0, "", "")
        with working(Chat("device:dev-1")):
            answer = await invoke(bash_tool_module.bash_tool, command="pytest -q", description="run the tests")
        assert "$ pytest -q" in answer and "2 passed" in answer
        assert "stderr:\none warning" in answer and "⚠️ Exit code: 1" in answer
        assert "📋 run the tests" in answer
        arguments = driver.arguments("shell_exec")[0]
        assert arguments["command"] == "pytest -q" and arguments["timeout"] == 60
        assert arguments["working_dir"] == "." and arguments["workdir"] == "D:\\work\\app"
        assert arguments["allow_external"] is True
    finally:
        await stop(tasks, end)


def test_a_timed_out_device_command_says_how_long_was_given():
    answer = bash_tool_module._device_output(
        json.dumps({"timed_out": True}), "sleep 9", "", "", 15
    )
    assert answer == "⏱️ Command timed out on the device after 15 seconds"


# -- tool packages ------------------------------------------------------------------------
FUNCTION_TOOLS = '''
from grid_tool import function_tool


@function_tool(read_only=True)
def count(path: str) -> dict:
    """Count the words of a workspace file.

    Args:
        path: the file, relative to the workspace
    """
    return {"count": len(open(path, encoding="utf-8").read().split())}
'''


@pytest.fixture
def words_package(tmp_path):
    root = tmp_path / "system" / "tools" / "words"
    root.mkdir(parents=True)
    (root / "words.py").write_text(FUNCTION_TOOLS, encoding="utf-8")
    return root


def test_the_archive_a_device_downloads_is_the_one_the_server_serves(words_package):
    import core.tool_packages as packages
    from web_chat import devices_api

    data, digest = packages.package_archive(words_package)
    served, served_digest = devices_api.tool_package_archive(words_package)
    assert digest == served_digest and data == served
    # Once per content: the same tree, the same hash, without packing it again.
    assert packages.archive_digest(words_package) == digest
    assert packages.archive_digest(words_package) == digest
    (words_package / "words.py").write_text(FUNCTION_TOOLS + "\n# changed\n", encoding="utf-8")
    assert packages.archive_digest(words_package) != digest


async def test_a_package_tool_runs_it_on_the_device(fresh_hub, words_package):
    from core.tool_packages import archive_digest, build_package_function_tool

    driver, tasks, end = await on_device(fresh_hub)
    try:
        driver.packages["count"] = '{"count": 3}'
        tool, effect = build_package_function_tool(
            config_dir=words_package.parent.parent, package_rel="tools/words", tool_key="count"
        )
        assert tool is not None and effect.kind == "read"
        factory = Chat("device:dev-1")
        answer = await tool.on_invoke_tool(
            SimpleNamespace(context=SimpleNamespace(factory=factory)), json.dumps({"path": "a.txt"})
        )
        assert answer == '{"count": 3}'
        assert driver.methods() == ["tool_exec"]
        arguments = driver.arguments("tool_exec")[0]
        assert arguments["package"] == "words" and arguments["fn"] == "count"
        assert arguments["hash"] == archive_digest(words_package)
        assert arguments["arguments"] == {"path": "a.txt"}
        assert arguments["workdir"] == "/home/user/proj" and arguments["allow_external"] is True
    finally:
        await stop(tasks, end)


async def test_a_package_tool_of_another_device_is_not_run_on_the_server(fresh_hub, words_package):
    from core.tool_packages import build_package_function_tool

    driver, tasks, end = await on_device(fresh_hub)
    try:
        tool, _effect = build_package_function_tool(
            config_dir=words_package.parent.parent, package_rel="tools/words", tool_key="count"
        )
        answer = await tool.on_invoke_tool(
            SimpleNamespace(context=SimpleNamespace(factory=Chat("device:dev-9"))), json.dumps({"path": "a.txt"})
        )
        assert answer.startswith("❌ Tool error: No device dev-9")
        assert driver.methods() == []
    finally:
        await stop(tasks, end)


# -- paths on the device ------------------------------------------------------------------
def test_windows_paths_are_inside_the_folder_or_outside_it():
    folder = "D:\\work\\app"
    assert execution.locate_within("src\\app.py", folder, execution.WINDOWS) == "src/app.py"
    assert execution.locate_within("src/app.py", folder, execution.WINDOWS) == "src/app.py"
    # Case and separators differ; the folder is the same one.
    assert execution.locate_within("d:\\WORK\\app\\src\\App.py", folder, execution.WINDOWS) == "src/App.py"
    assert execution.locate_within(folder, folder, execution.WINDOWS) == "."
    assert execution.locate_within(".", folder, execution.WINDOWS) == "."
    # Out of the folder, onto another drive, or a drive-relative path: outside.
    assert execution.locate_within("..\\other\\app.py", folder, execution.WINDOWS) is None
    assert execution.locate_within("..\\..\\Windows\\System32\\a.dll", folder, execution.WINDOWS) is None
    assert execution.locate_within("E:\\work\\app\\a.py", folder, execution.WINDOWS) is None
    assert execution.locate_within("C:a.py", folder, execution.WINDOWS) is None
    assert execution.locate_within("D:\\work\\application\\a.py", folder, execution.WINDOWS) is None


def test_posix_paths_are_inside_the_folder_or_outside_it():
    folder = "/home/user/proj"
    assert execution.locate_within("src/app.py", folder, execution.POSIX) == "src/app.py"
    assert execution.locate_within("./src/../src/app.py", folder, execution.POSIX) == "src/app.py"
    assert execution.locate_within("/home/user/proj/src/app.py", folder, execution.POSIX) == "src/app.py"
    assert execution.locate_within(folder, folder, execution.POSIX) == "."
    assert execution.locate_within("../etc/passwd", folder, execution.POSIX) is None
    assert execution.locate_within("/etc/passwd", folder, execution.POSIX) is None
    assert execution.locate_within("/home/user/project2/a.py", folder, execution.POSIX) is None


async def test_the_policy_judges_paths_by_the_devices_folder(fresh_hub, tmp_path):
    driver, tasks, end = await on_device(fresh_hub, workdir="D:\\work\\app", platform="windows-amd64")
    try:
        raw_ctx = SimpleNamespace(factory=Chat("device:dev-1"))
        locate = ActionGate._locator(raw_ctx)
        assert locate("src\\app.py") == "src/app.py"
        assert locate("D:\\work\\app\\src\\app.py") == "src/app.py"
        assert locate("..\\Windows\\a.dll") is None

        policy = ActionPolicyConfig(mode="enforce")
        _name, selected = policy.filter(None)
        inside = route_call(policy, selected, write("filepath"), {"filepath": "src\\app.py"}, (), locate)
        outside = route_call(policy, selected, write("filepath"), {"filepath": "..\\..\\Windows\\a.dll"}, (), locate)
        assert inside.effect == "write"
        assert outside.effect == "external" and "outside the working folder" in outside.reasons
        read_outside = route_call(policy, selected, read("filepath"), {"filepath": "E:\\keys\\id.txt"}, (), locate)
        assert read_outside.effect == "external"

        # Here - on the server - the same argument is judged by the workspace.
        here = ActionGate._locator(SimpleNamespace(factory=Chat(workspace=tmp_path)))
        assert here("src/app.py") == "src/app.py"
        assert here("/etc/passwd") is None
    finally:
        await stop(tasks, end)


# -- the prompt ---------------------------------------------------------------------------
def test_the_prompt_says_where_the_work_happens():
    builder = InstructionsBuilder(config=None, context_manager=None)
    builder.execution_target_info = {
        "device": "dev-1", "name": "Alice's PC", "platform": "windows",
        "platform_label": "Windows", "workdir": "D:\\work\\app",
    }
    prompt = builder.build_path_context()
    assert prompt.startswith("Path information:")
    assert "directly on the user's device Alice's PC (Windows)" in prompt
    assert "Working folder on that device: D:\\work\\app" in prompt
    assert "file_read, file_write, file_edit, file_append, glob_tool, grep_tool and bash_tool run on the device" in prompt
    assert "Windows: paths may use backslashes" in prompt and "PowerShell" in prompt
    assert "path outside the working folder" in prompt
    assert "/workspace" not in prompt


def test_the_prompt_of_a_linux_device_says_so():
    builder = InstructionsBuilder(config=None, context_manager=None)
    builder.execution_target_info = lambda: {
        "device": "dev-1", "name": "Build box", "platform": "posix",
        "platform_label": "Linux/macOS", "workdir": "/home/user/proj",
    }
    prompt = builder.build_path_context()
    assert "Build box (Linux/macOS)" in prompt and "/home/user/proj" in prompt
    assert "Linux or macOS" in prompt and "PowerShell" not in prompt


def test_a_chat_that_works_here_gets_the_servers_paths():
    builder = InstructionsBuilder(config=None, context_manager=None)
    builder.execution_target_info = lambda: None
    prompt = builder.build_path_context()
    assert "Path information:" in prompt and "the user's device" not in prompt


def test_a_prompt_never_fails_a_run_when_the_device_is_gone():
    builder = InstructionsBuilder(config=None, context_manager=None)

    def broken():
        raise RuntimeError("hub is down")

    builder.execution_target_info = broken
    assert "Path information:" in builder.build_path_context()


# -- the factory keeps the choice ---------------------------------------------------------
async def test_the_choice_lives_in_the_conversation_and_no_one_elses(fresh_hub):
    driver, tasks, end = await on_device(fresh_hub)
    try:
        factory = Chat(conversation="ctx-1")
        assert factory.execution_target_of() == ("cloud", "")
        assert factory.target_device_id() is None and factory.execution_device() is None

        assert factory.set_execution_target("device:dev-1")
        assert factory.execution_target_of() == ("device:dev-1", "/home/user/proj")
        # The chat's own metadata carries the folder of *each* target it worked
        # in, so coming back to this node opens it where the user left it.
        assert factory.context_manager.metadata["ctx-1"] == {
            EXECUTION_TARGET_KEY: "device:dev-1",
            EXECUTION_WORKDIR_KEY: "/home/user/proj",
            EXECUTION_WORKDIRS_KEY: {"device:dev-1": "/home/user/proj"},
        }
        assert factory.target_device_id() == "dev-1"
        assert factory.execution_device()["name"] == "test machine"
        assert factory.execution_device()["workdir"] == "/home/user/proj"
        assert factory.execution_value() == {"target": "device:dev-1", "workdir": "/home/user/proj"}

        # Another chat of the same space works where it did: here.
        assert factory.execution_target_of("ctx-2") == ("cloud", "")
        assert factory.set_execution_target("device:dev-9") is False
        assert factory.execution_target_of() == ("device:dev-1", "/home/user/proj")

        assert factory.set_execution_target("cloud")
        assert factory.execution_target_of() == ("cloud", "")
        assert not factory.execution_device()
    finally:
        await stop(tasks, end)


async def test_a_subagent_works_where_its_chat_does(fresh_hub):
    """Orchestrate and parallel run their agents in the chat's own context."""
    driver, tasks, end = await on_device(fresh_hub)
    try:
        factory = Chat("device:dev-1", user="alice", conversation="ctx-1")
        with working(factory):
            # The same factory, the same conversation: what a nested agent's
            # tools read, in its own thread.
            answer = await invoke(file_tools.file_read, filepath="a.txt")
        assert driver.methods() == ["fs_read"]
        assert "a.txt" in answer
    finally:
        await stop(tasks, end)


# -- the chat's switch --------------------------------------------------------------------
def space_with_devices(factory=None):
    space = object.__new__(UserSpace)
    factory = factory or SimpleNamespace(
        set_execution_target=Mock(return_value=True), execution_target_of=lambda *a: ("cloud", ""),
    )
    space.registry = SimpleNamespace(built_factories=lambda: {"coder": factory})
    space._chosen = {}
    space.user_id = "alice"
    stored = {}

    def store_metadata(context_id, updates, **_kwargs):
        stored.setdefault(context_id, {}).update(updates)
        return True

    space.conversations = SimpleNamespace(
        update_context_metadata=store_metadata,
        get_context_metadata=lambda context_id: dict(stored.get(context_id, {})),
    )
    return space, factory, stored


async def test_the_space_offers_the_devices_of_the_user_and_keeps_the_choice(fresh_hub):
    driver, tasks, end = await on_device(fresh_hub)
    try:
        space, factory, stored = space_with_devices()
        choices = space.device_choices()
        assert [(item["device"], item["name"], item["platform"], item["default_workdir"]) for item in choices] == [
            ("dev-1", "test machine", "linux-x86_64", "/home/user/proj")
        ]

        assert space.set_execution_target("ctx-1", "device:dev-1")
        assert stored["ctx-1"] == {
            EXECUTION_TARGET_KEY: "device:dev-1",
            EXECUTION_WORKDIR_KEY: "/home/user/proj",
            EXECUTION_WORKDIRS_KEY: {"device:dev-1": "/home/user/proj"},
        }
        factory.set_execution_target.assert_called_once_with(
            "device:dev-1", "/home/user/proj", context_id="ctx-1", user_id="alice"
        )
        state = space.execution_target("ctx-1")
        assert state["target"] == "device:dev-1" and state["workdir"] == "/home/user/proj"
        assert [item["device"] for item in state["devices"]] == ["dev-1"]

        # A device this user does not have connected now changes nothing.
        assert not space.set_execution_target("ctx-1", "device:dev-9")
        assert not space.set_execution_target("ctx-1", "somewhere else")
        assert space.execution_target("ctx-1")["target"] == "device:dev-1"

        assert space.set_execution_target("ctx-1", "cloud")
        state = space.execution_target("ctx-1")
        assert state["target"] == "cloud" and state["workdir"] == ""
        # The server has no folder of its own, and the node's stays remembered:
        # going back to it opens the folder the user chose, not its default.
        assert state["workdirs"]["device:dev-1"] == "/home/user/proj"
        assert state["devices"] == state["devices"]
    finally:
        await stop(tasks, end)


def test_a_space_without_devices_offers_none(monkeypatch):
    monkeypatch.setattr(hub_module, "_hub", DeviceHub())
    space, _factory, _stored = space_with_devices()
    assert space.device_choices() == []
    assert space.execution_target("ctx-1") == {"target": "cloud", "workdir": "", "workdirs": {}, "devices": []}
    assert not space.set_execution_target("ctx-1", "device:dev-1")


class Socket:
    def __init__(self):
        self.sent = []

    async def send_json(self, event):
        self.sent.append(event)


def session_with(space):
    space.context_manager = lambda: SimpleNamespace(
        ensure_context=lambda context_id: None, revision_trusted_ephemeral=True
    )
    socket = Socket()
    return ChatSession(space, socket, "ctx-1"), socket


async def test_the_socket_moves_the_chat_onto_a_device():
    state = {"target": "device:dev-1", "workdir": "/home/user/proj", "devices": []}
    space = SimpleNamespace(
        set_execution_target=Mock(return_value=True),
        execution_target=Mock(return_value=state),
    )
    session, socket = session_with(space)
    await session._dispatch(
        json.dumps({"action": "execution_target", "target": "device:dev-1", "workdir": "/home/user/proj"})
    )
    space.set_execution_target.assert_called_once_with("ctx-1", "device:dev-1", "/home/user/proj")
    assert socket.sent == [{"type": "execution_target", "ok": True, **state}]


async def test_a_refused_switch_answers_with_the_state_the_chat_is_in():
    state = {"target": "cloud", "workdir": "", "devices": []}
    space = SimpleNamespace(
        set_execution_target=Mock(return_value=False),
        execution_target=Mock(return_value=state),
    )
    session, socket = session_with(space)
    await session._dispatch(json.dumps({"action": "execution_target", "target": "device:dev-9"}))
    # No folder named is None - "keep the one this target was left in" - and
    # never "", which would wipe it and send the node back to its default.
    space.set_execution_target.assert_called_once_with("ctx-1", "device:dev-9", None)
    assert socket.sent == [{"type": "execution_target", "ok": False, **state}]


async def test_the_socket_reports_where_the_chat_works():
    state = {"target": "device:dev-1", "workdir": "/home/user/proj", "devices": []}
    space = SimpleNamespace(set_execution_target=Mock(), execution_target=Mock(return_value=state))
    session, socket = session_with(space)
    await session._dispatch(json.dumps({"action": "execution_target"}))
    space.set_execution_target.assert_not_called()
    assert socket.sent == [{"type": "execution_target", "ok": True, **state}]


# -- the overview of a device folder, as complete as the server's ------------------------
def _overview_context(factory) -> SimpleNamespace:
    """A tool call as the SDK makes it, with the run's factory beside it."""
    return SimpleNamespace(
        context=SimpleNamespace(factory=factory, container_id=None),
        tool_name="workspace_overview",
        tool_call_id="t",
    )


async def overview(factory, **arguments) -> str:
    return await workspace_tools.workspace_overview.on_invoke_tool(
        _overview_context(factory), json.dumps(arguments)
    )


async def test_a_device_folder_is_overviewed_with_sizes_and_item_counts(fresh_hub):
    driver = DeviceDirs({
        "src": {"kind": "dir", "children": 3},
        ".git": {"kind": "dir", "children": 42},
        ".venv": {"kind": "dir", "children": 0},
        "locked": {"kind": "dir", "children": -1, "unreadable": True},
        "notes.txt": {"kind": "file", "size": 1234},
        ".gitignore": {"kind": "file", "size": 12},
    })
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            answer = await overview(factory)
    finally:
        await stop(tasks, end)

    lines = answer.splitlines()
    assert lines[0] == "🖥 test machine (Linux/macOS), working folder /home/user/proj"
    assert lines[1] == "/home/user/proj: 6 entries, 3 of them not service entries"
    # Folders first, then files, each by name - the server's own order - with a
    # size for a file, an item count for a folder and service entries marked.
    assert [line.strip() for line in lines[2:]] == [
        ".git/  (42 items)  [service]",
        ".venv/  (0 items)  [service]",
        "locked/  (unreadable)",
        "src/  (3 items)",
        ".gitignore  (12 B)  [service]",
        "notes.txt  (1.2 KB)",
    ]
    # One call described the folder; a scan for names was not needed.
    assert [arguments["path"] for arguments in driver.arguments("fs_list_dirs")] == ["."]
    assert "fs_glob" not in driver.methods()


async def test_a_device_folder_reads_exactly_as_the_same_server_folder(fresh_hub, tmp_path):
    driver = DeviceDirs({
        "src": {"kind": "dir", "children": 2},
        ".git": {"kind": "dir", "children": 1},
        "notes.txt": {"kind": "file", "size": 2048},
    })
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            device_answer = await overview(factory)
    finally:
        await stop(tasks, end)

    # The same folder here, with the same names, the same counts and the same size.
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("")
    (tmp_path / "src" / "b.py").write_text("")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("")
    (tmp_path / "notes.txt").write_bytes(b"x" * 2048)
    here = Chat(workspace=tmp_path)
    with working(here):
        server_answer = await overview(here)

    device_rows, server_rows = device_answer.splitlines(), server_answer.splitlines()
    assert device_rows[1].split(": ", 1)[1] == server_rows[0].split(": ", 1)[1]
    assert device_rows[2:] == server_rows[1:]
    assert "  notes.txt  (2.0 KB)" in server_answer


async def test_a_node_that_lists_only_some_entries_says_so(fresh_hub):
    driver = DeviceDirs({f"f{index}.txt": {"kind": "file", "size": 1} for index in range(3)})
    driver.entries_truncated = True
    driver, tasks, end = await on_device(fresh_hub, driver=driver)
    try:
        factory = Chat("device:dev-1")
        with working(factory):
            answer = await overview(factory)
    finally:
        await stop(tasks, end)

    assert "3 entries, 3 of them not service entries" in answer
    assert "(the node listed the first entries only)" in answer


# -- auto_run: a tool declares where it works, no list of names --------------------------
class Declared:
    """A project tool loader that declares which of its tools work on a device."""

    def __init__(self, device) -> None:
        self.device = dict(device)

    def has_tool(self, name: str) -> bool:
        return name in self.device


class Runner(Chat, AutoRunTools):
    """A factory with its auto-run side: the tools' own declarations decide."""

    def __init__(self, *args, declares=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._stream_observer = None
        self.config = SimpleNamespace(
            project_tools_loader=Declared(declares or {}),
            get_working_directory=lambda: "/workspace",
        )


def test_a_tool_that_declares_the_device_works_in_the_devices_folder():
    runner = Runner("device:dev-1", "/home/user/proj", declares={"probe_tool": True})
    assert runner._auto_run_working_dir("probe_tool", "/workspace", "ctx-1") == "."
    # A tool that declares nothing keeps the server's folder: its files are here.
    assert runner._auto_run_working_dir("beads_init", "/workspace", "ctx-1") == "/workspace"
    # In the cloud nothing moves, whichever tool runs.
    here = Runner(declares={"probe_tool": True})
    assert here._auto_run_working_dir("probe_tool", "/workspace", "ctx-1") == "/workspace"
    assert here._auto_run_working_dir("beads_init", "/workspace", "ctx-1") == "/workspace"


def test_a_tool_object_may_declare_itself():
    runner = Runner("device:dev-1", "/home/user/proj")
    on_device_tool = SimpleNamespace(name="scratch_tool", executes_on_device=True)
    server_tool = SimpleNamespace(name="scratch_tool", executes_on_device=False)
    assert runner._auto_run_working_dir(
        "scratch_tool", "/workspace", "ctx-1", tool=on_device_tool
    ) == "."
    assert runner._auto_run_working_dir(
        "scratch_tool", "/workspace", "ctx-1", tool=server_tool
    ) == "/workspace"


def test_a_project_module_declares_the_device_for_its_tools(tmp_path):
    from core.managers.project_tools_loader import ProjectToolsLoader
    from tools.function_tools import tool_executes_on_device

    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    (tools_dir / "sample_tools.py").write_text(
        "from agents import function_tool\n"
        "\n"
        "@function_tool\n"
        "def scribble(note: str = '') -> str:\n"
        "    \"\"\"Write a note.\"\"\"\n"
        "    return note\n"
        "\n"
        "TOOL_EXECUTES_ON_DEVICE = {'scribble': True}\n"
    )
    loader = ProjectToolsLoader(str(tmp_path), "tools")
    loader.load_project_tools()
    assert loader.load_errors == {}
    assert loader.device == {"scribble": True}
    assert tool_executes_on_device("scribble", loader) is True
    # A tool of the same loader that declares nothing stays on the server.
    assert tool_executes_on_device("beads_init", loader) is False


@function_tool
def probe_tool(directory: str = ".") -> str:
    """Report the folder it was told to work in."""
    return f"dir={directory}"


async def test_both_kinds_of_preparation_hand_the_same_tool_the_same_folder(fresh_hub):
    spec = {"name": "probe_tool", "parameters": {"directory": "${working_directory}"}}
    run_context = SimpleNamespace(context_id="ctx-1", metadata={}, stream_observer=None)
    driver, tasks, end = await on_device(fresh_hub)
    try:
        on_a_device = Runner("device:dev-1", "/home/user/proj", declares={"probe_tool": True})
        init = await on_a_device._execute_init_tools([dict(spec)], [probe_tool], run_context)
        auto, complete = await on_a_device._execute_auto_run_tools(
            "agent", SimpleNamespace(auto_run_tools=[dict(spec)]), [probe_tool],
            "/workspace", run_context,
        )
    finally:
        await stop(tasks, end)

    assert "dir=." in init and "dir=." in auto and complete
    # The same tool here: init_tools and auto_run_tools both keep the server's folder.
    here = Runner(declares={"probe_tool": True})
    here_init = await here._execute_init_tools([dict(spec)], [probe_tool], run_context)
    here_auto, _ = await here._execute_auto_run_tools(
        "agent", SimpleNamespace(auto_run_tools=[dict(spec)]), [probe_tool],
        "/workspace", run_context,
    )
    assert "dir=/workspace" in here_init and "dir=/workspace" in here_auto


# -- the folder of each target, kept across switches -----------------------------
async def test_every_target_keeps_its_own_folder(fresh_hub):
    """`node -> Cloud -> node` comes back to the folder the user chose.

    The chip used to send an empty folder with the server and with every node,
    so the node's folder was wiped on the way out and the node's own
    ``default_workdir`` was what came back - and a folder chosen on one node
    travelled to the next.
    """
    driver, tasks, end = await on_device(fresh_hub)
    try:
        space, _factory, stored = space_with_devices()
        # A folder the user picked on the node.
        assert space.set_execution_target("ctx-1", "device:dev-1", "/home/user/proj/src")
        assert space.execution_target("ctx-1")["workdir"] == "/home/user/proj/src"

        # To the server: only the target moves, and the node's folder stays put.
        assert space.set_execution_target("ctx-1", "cloud")
        assert stored["ctx-1"][EXECUTION_WORKDIRS_KEY] == {
            "device:dev-1": "/home/user/proj/src",
            "cloud": "",
        }

        # Back on the node, naming no folder: the one it was left in returns,
        # never the folder the node booted in.
        assert space.set_execution_target("ctx-1", "device:dev-1")
        state = space.execution_target("ctx-1")
        assert state["target"] == "device:dev-1" and state["workdir"] == "/home/user/proj/src"

        # An empty folder is the explicit "the device's own", not a lost one.
        assert space.set_execution_target("ctx-1", "device:dev-1", "")
        assert space.execution_target("ctx-1")["workdir"] == "/home/user/proj"
    finally:
        await stop(tasks, end)


def test_an_old_chat_reads_its_single_folder_as_the_first_entry():
    legacy = {EXECUTION_TARGET_KEY: "device:dev-1", EXECUTION_WORKDIR_KEY: "/home/user/proj/src"}
    assert workdirs_of(legacy) == {"device:dev-1": "/home/user/proj/src"}

    # The map wins over the older single value, and junk in it is dropped
    # rather than raised on: metadata is a convenience, never a trap.
    both = {**legacy, EXECUTION_WORKDIRS_KEY: {"device:dev-1": "/work", "cloud": "", "x": 1}}
    assert workdirs_of(both) == {"device:dev-1": "/work", "cloud": ""}

    assert workdirs_of(None) == {}
    assert workdirs_of({}) == {}
    # A folder with no target to belong to is nobody's.
    assert workdirs_of({EXECUTION_WORKDIR_KEY: "/home/user/proj"}) == {}


def test_the_page_and_a_branch_see_the_folder_of_every_target():
    """The chip is painted from the chat's metadata, and a branch copies it."""
    from core.context import ContextManager
    from web_chat import views

    for key in (EXECUTION_TARGET_KEY, EXECUTION_WORKDIR_KEY, EXECUTION_WORKDIRS_KEY):
        # A field outside the page's whitelist never reaches the chip, which
        # then says "Cloud" until the execution endpoint answers.
        assert key in views.CONVERSATION_METADATA_FIELDS
        assert key in ContextManager.BRANCH_INHERITED


async def test_a_switch_that_names_no_folder_asks_to_keep_it():
    """The socket half of the same rule: no folder in the message is None."""
    state = {
        "target": "cloud",
        "workdir": "",
        "workdirs": {"device:dev-1": "/home/user/proj/src"},
        "devices": [],
    }
    space = SimpleNamespace(
        set_execution_target=Mock(return_value=True),
        execution_target=Mock(return_value=state),
    )
    session, socket = session_with(space)
    await session._dispatch(json.dumps({"action": "execution_target", "target": "cloud"}))
    space.set_execution_target.assert_called_once_with("ctx-1", "cloud", None)
    assert socket.sent == [{"type": "execution_target", "ok": True, **state}]
