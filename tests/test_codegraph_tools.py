"""init_codegraph builds the workspace's code index in this process.

There is no external program behind the tool: the answers come from
``core.codeindex``, which GRID builds itself. The tests therefore need a
temporary directory and nothing else - no binary, no monkeypatched child
process, no container.
"""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from core import codeindex
from core.codeindex import query, store
from tools import codegraph_tools

PYTHON = '''\
def open_store(path):
    return Store(path)


class Store:
    def close(self):
        return None
'''

JAVASCRIPT = '''\
export function start(config) {
  return load(config);
}
'''


class _Config:
    def __init__(self, working_directory: Path):
        self._working_directory = str(working_directory)

    def get_working_directory(self) -> str:
        return self._working_directory


def _context(working_directory: Path, container_id=None, extra_roots=None):
    factory = SimpleNamespace(
        config=_Config(working_directory),
        container_id=container_id,
        extra_roots=dict(extra_roots or {}),
    )
    return SimpleNamespace(
        context=SimpleNamespace(factory=factory, container_id=container_id),
        tool_name="init_codegraph",
        tool_call_id="t",
    )


def _invoke(context, directory: str = ".") -> str:
    payload = json.dumps({"directory": directory})
    return asyncio.run(codegraph_tools.init_codegraph.on_invoke_tool(context, payload))


def test_the_index_is_built_and_the_answer_says_what_it_holds(tmp_path):
    (tmp_path / "app.py").write_text(PYTHON)
    (tmp_path / "app.js").write_text(JAVASCRIPT)

    result = _invoke(_context(tmp_path))

    assert result.startswith("✅") and "Local code index" in result and "is ready" in result
    assert "2 files (1 parsed, 1 scanned)" in result
    assert "python 1" in result and "javascript 1" in result
    assert "approximate" in result
    assert (tmp_path / ".grid" / "codeindex.db").is_file()


def test_an_existing_index_is_brought_up_to_date(tmp_path):
    (tmp_path / "app.py").write_text(PYTHON)
    _invoke(_context(tmp_path))
    (tmp_path / "added.py").write_text("def added():\n    return 1\n")

    result = _invoke(_context(tmp_path))

    assert "2 files (2 parsed, 0 scanned)" in result
    with store.open_for(tmp_path) as connection:
        assert query.search(connection, "added", limit=1)


def test_an_explicit_directory_is_used(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text(PYTHON)

    result = _invoke(_context(tmp_path), directory="pkg")

    assert result.startswith("✅") and "1 files (1 parsed, 0 scanned)" in result
    assert (tmp_path / "pkg" / ".grid" / "codeindex.db").is_file()


def test_the_default_indexes_every_space_the_run_reaches(tmp_path):
    """A chat works in its own workspace and reaches its project's and its
    user's spaces: the default indexes all of them, so the agent starts in
    context of the whole filesystem it can see."""
    project, user = tmp_path / "project", tmp_path / "user"
    for space in (project, user):
        space.mkdir()
    (tmp_path / "app.py").write_text(PYTHON)
    (project / "core.py").write_text("def plan():\n    return 1\n")
    (user / "web.py").write_text("def page():\n    return 2\n")

    context = _context(tmp_path, extra_roots={"/project": str(project), "/user": str(user)})

    result = _invoke(context)

    assert result.startswith("✅") and "3 spaces" in result and "3 files" in result
    assert "/project" in result and "/user" in result
    for space in (tmp_path, project, user):
        assert (space / ".grid" / "codeindex.db").is_file()


def test_the_workspace_named_explicitly_still_reaches_every_space(tmp_path):
    """``${working_directory}``` substitutes to the workspace; naming it is the
    default, not a pin to the workspace alone."""
    project, user = tmp_path / "project", tmp_path / "user"
    for space in (project, user):
        space.mkdir()
    (project / "core.py").write_text("def plan():\n    return 1\n")
    (user / "web.py").write_text("def page():\n    return 2\n")

    context = _context(
        tmp_path, container_id="c", extra_roots={"/project": str(project), "/user": str(user)})

    result = _invoke(context, directory="/workspace")

    assert result.startswith("✅") and "3 spaces" in result
    assert (project / ".grid" / "codeindex.db").is_file()
    assert (user / ".grid" / "codeindex.db").is_file()


def test_an_explicit_other_space_is_indexed_alone(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "app.py").write_text(PYTHON)
    (project / "core.py").write_text("def plan():\n    return 1\n")
    context = _context(tmp_path, extra_roots={"/project": str(project)})

    result = _invoke(context, directory="/project")

    assert result.startswith("✅") and "1 files (1 parsed, 0 scanned)" in result
    assert "spaces" not in result
    assert (project / ".grid" / "codeindex.db").is_file()
    # the workspace is not indexed with it
    assert not (tmp_path / ".grid" / "codeindex.db").exists()


def test_an_empty_directory_is_not_reported_as_ready(tmp_path):
    result = _invoke(_context(tmp_path))

    assert not result.startswith("✅") and "ready" not in result
    assert "is empty: 0 files indexed" in result and "grep_tool" in result


def test_an_empty_run_names_the_spaces_it_searched(tmp_path):
    """The empty answer says where it looked, so the agent knows what it does
    not cover instead of guessing."""
    project = tmp_path / "project"
    project.mkdir()
    context = _context(tmp_path, extra_roots={"/project": str(project)})

    result = _invoke(context)

    assert "is empty: 0 files indexed in 2 spaces (., /project)" in result
    assert "grep_tool" in result


def test_a_space_still_being_written_is_named_not_failed(tmp_path, monkeypatch):
    """Another run may still hold an index's write; the answer says so instead
    of calling the space empty or failed."""
    import sqlite3

    from core.codeindex import store as index_store

    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "app.py").write_text(PYTHON)
    real_open = index_store.open_for

    def locked(directory):
        if Path(directory).resolve() == project.resolve():
            raise sqlite3.OperationalError("database is locked")
        return real_open(directory)

    monkeypatch.setattr(index_store, "open_for", locked)
    context = _context(tmp_path, extra_roots={"/project": str(project)})

    result = _invoke(context)

    assert result.startswith("✅") and "1 files (1 parsed, 0 scanned)" in result
    assert "still being written" in result and "/project" in result


def test_a_scan_only_project_carries_the_approximate_mark(tmp_path):
    (tmp_path / "app.js").write_text(JAVASCRIPT)

    result = _invoke(_context(tmp_path))

    assert "(0 parsed, 1 scanned)" in result
    with store.open_for(tmp_path) as connection:
        found = query.search(connection, "start", limit=5)
    # The honest degraded behaviour: a scanner result says so, it never passes
    # for a parsed one.
    assert found and all(item.get("approximate") for item in found)


def test_a_broken_file_is_named_and_the_rest_is_indexed(tmp_path):
    (tmp_path / "bad.py").write_text("def broken(:\n")
    (tmp_path / "good.py").write_text("def fine():\n    return 1\n")

    result = _invoke(_context(tmp_path))

    assert result.startswith("✅")
    assert "Unreadable: 1 file(s)" in result and "bad.py" in result


def test_a_failing_index_is_answered_not_raised(tmp_path, monkeypatch):
    def broken(_project):
        raise RuntimeError("the disk is on fire")

    monkeypatch.setattr(codeindex, "build", broken)

    result = _invoke(_context(tmp_path))

    assert result.startswith("❌ Local code indexing is not available")
    assert "the disk is on fire" in result


def test_a_directory_above_the_workspace_is_refused(tmp_path):
    result = _invoke(_context(tmp_path), directory="../../etc")

    assert result.startswith("❌ Error") and "escapes" in result


def test_operator_startup_has_a_short_budget(tmp_path, monkeypatch):
    def slow(_project):
        time.sleep(0.6)
        raise AssertionError("the budget should have ended the wait first")

    monkeypatch.setattr(codeindex, "build", slow)
    monkeypatch.setattr(codegraph_tools, "CODEGRAPH_STARTUP_TIMEOUT_SECONDS", 0.05)
    context = _context(tmp_path)
    context.operator_configured = True

    result = _invoke(context)

    assert "did not finish within" in result and "explicitly" in result
    assert "grep_tool" in result


def test_the_public_tool_name_and_schema_are_unchanged():
    # Agents' prompts and skills call the tool by this name with this argument.
    assert codegraph_tools.init_codegraph.name == "init_codegraph"
    assert set(codegraph_tools.init_codegraph.params_json_schema["properties"]) == {"directory"}
    assert set(codegraph_tools.CODEGRAPH_TOOLS) == {"init_codegraph"}


def test_nothing_in_the_module_can_spawn_a_program():
    # The external executor is gone for good: no child process, no PATH probe.
    for name in ("subprocess", "shutil", "os"):
        assert not hasattr(codegraph_tools, name), name
