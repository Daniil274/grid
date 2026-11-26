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
    assert set(codegraph_tools.CODEGRAPH_TOOLS) == {
        "init_codegraph",
        "codegraph_search",
        "codegraph_context",
        "codegraph_callers",
        "codegraph_callees",
        "codegraph_impact",
        "codegraph_node",
        "codegraph_files",
        "codegraph_status",
        "codegraph_reindex",
    }


def test_nothing_in_the_module_can_spawn_a_program():
    # The external executor is gone for good: no child process, no PATH probe.
    for name in ("subprocess", "shutil", "os"):
        assert not hasattr(codegraph_tools, name), name


# -- the nine questions, asked in this process --------------------------------------------
CHAIN = '''\
def open_store(path):
    return make(path)


def make(path):
    return helper(path)


def helper(path):
    return path
'''


def _call(context, tool, **arguments):
    """One tool call as the SDK makes it: the JSON answer, decoded."""
    payload = json.dumps(arguments)
    return json.loads(asyncio.run(tool.on_invoke_tool(context, payload)))


def _indexed_workspace(tmp_path: Path):
    (tmp_path / "app.py").write_text(CHAIN)
    context = _context(tmp_path)
    assert _invoke(context).startswith("✅")
    return context


def test_one_key_stands_for_the_nine_questions():
    """A config names the graph by one key - ``codegraph`` - and gets the nine
    tools of this process: the group the module declares."""
    nine = {
        "codegraph_search", "codegraph_context", "codegraph_callers",
        "codegraph_callees", "codegraph_impact", "codegraph_node",
        "codegraph_files", "codegraph_status", "codegraph_reindex",
    }

    assert set(codegraph_tools.TOOL_GROUPS) == {"codegraph"}
    assert set(codegraph_tools.TOOL_GROUPS["codegraph"]) == nine
    # Inside the process, in the run's own workspace, answering for its device too.
    for name in nine:
        assert name in codegraph_tools.TOOL_ISOLATION
        assert codegraph_tools.TOOL_EXECUTES_ON_DEVICE[name] is True
    # Only two of them write the index; the rest read it.
    writes = {name for name, effect in codegraph_tools.TOOL_EFFECTS.items() if effect.kind == "write"}
    assert writes == {"init_codegraph", "codegraph_reindex"}


def test_a_question_answers_from_the_index_of_this_run(tmp_path):
    context = _indexed_workspace(tmp_path)

    found = _call(context, codegraph_tools.codegraph_search, query="make")

    assert [(item["name"], item["qualname"], item["path"]) for item in found] == [
        ("make", "app.make", "app.py")
    ]


def test_a_question_builds_a_missing_index_rather_than_answering_empty(tmp_path):
    """An agent may ask before anything called init_codegraph: the first question
    indexes the space and answers from it, instead of an empty list."""
    (tmp_path / "app.py").write_text(CHAIN)
    context = _context(tmp_path)
    assert not (tmp_path / ".grid" / "codeindex.db").exists()

    found = _call(context, codegraph_tools.codegraph_search, query="helper")

    assert [item["path"] for item in found] == ["app.py"]
    assert (tmp_path / ".grid" / "codeindex.db").is_file()


def test_callers_callees_impact_and_node_answer_the_same_graph(tmp_path):
    context = _indexed_workspace(tmp_path)

    callers = _call(context, codegraph_tools.codegraph_callers, name="helper")
    assert callers["symbol"] == "app.helper"
    assert [(item["qualname"], item["path"]) for item in callers["items"]] == [("app.make", "app.py")]

    callees = _call(context, codegraph_tools.codegraph_callees, name="open_store")
    assert [item["qualname"] for item in callees["items"]] == ["app.make"]
    assert [item["path"] for item in callees["items"]] == ["app.py"]

    impact = _call(context, codegraph_tools.codegraph_impact, name="helper", depth=3)
    assert {item["qualname"] for item in impact["items"]} == {"app.make", "app.open_store"}
    assert {item["path"] for item in impact["items"]} == {"app.py"}

    detailed = _call(context, codegraph_tools.codegraph_node, name="make")
    assert detailed["qualname"] == "app.make"
    assert "def make(path):" in detailed["source"]
    assert [item["qualname"] for item in detailed["callers"]] == ["app.open_store"]
    assert [item["qualname"] for item in detailed["callees"]] == ["app.helper"]


def test_context_files_and_status_describe_what_the_index_covers(tmp_path):
    context = _indexed_workspace(tmp_path)

    shape = _call(context, codegraph_tools.codegraph_context, query="helper")
    assert [item["qualname"] for item in shape["symbols"]] == ["app.helper"]
    assert [tuple(pair) for pair in shape["files"]] == [("app.py", 1)]
    assert shape["symbols"][0]["callers"] == ["app.make"]

    listed = _call(context, codegraph_tools.codegraph_files, prefix="app")
    assert [(item["path"], item["language"], item["parser"]) for item in listed] == [
        ("app.py", "python", "ast")
    ]

    status = _call(context, codegraph_tools.codegraph_status)
    assert [space["root"] for space in status["spaces"]] == ["."]
    assert status["spaces"][0]["files"] == 1
    assert status["spaces"][0]["languages"] == {"python": 1}


def test_a_question_answers_across_every_space_the_run_reaches(tmp_path):
    """A chat works in its own workspace and reaches its project's and its user's
    spaces: one question covers all of them, and an answer names a path the file
    tools can open."""
    workspace, project, user = (tmp_path / name for name in ("chat", "project", "user"))
    for space in (workspace, project, user):
        space.mkdir()
    (workspace / "app.py").write_text(CHAIN)
    (project / "core.py").write_text("def plan():\n    return 1\n")
    (user / "web.py").write_text("def page():\n    return 2\n")
    context = _context(workspace, extra_roots={"/project": str(project), "/user": str(user)})

    found = _call(context, codegraph_tools.codegraph_search, query="plan")
    # The path carries the space as the file tools name it, not a host directory.
    assert [item["path"] for item in found] == ["/project/core.py"]
    found = _call(context, codegraph_tools.codegraph_search, query="make")
    assert [item["path"] for item in found] == ["app.py"]

    status = _call(context, codegraph_tools.codegraph_status)
    assert [space["root"] for space in status["spaces"]] == [".", "/project", "/user"]


def test_an_ambiguous_name_lists_the_candidates_instead_of_guessing(tmp_path):
    (tmp_path / "alpha.py").write_text("class Alpha:\n    def plan(self):\n        return 1\n")
    (tmp_path / "beta.py").write_text("class Beta:\n    def plan(self):\n        return 2\n")
    context = _indexed_workspace(tmp_path)

    answer = _call(context, codegraph_tools.codegraph_callers, name="plan")

    assert answer["items"] == []
    assert "ambiguous" in answer["note"]
    assert {"alpha.Alpha.plan", "beta.Beta.plan"} <= set(answer["candidates"])


def test_a_name_the_index_does_not_hold_is_answered_honestly(tmp_path):
    context = _indexed_workspace(tmp_path)

    callers = _call(context, codegraph_tools.codegraph_callers, name="nowhere")
    assert callers["items"] == [] and "no symbol named 'nowhere'" in callers["note"]

    assert _call(context, codegraph_tools.codegraph_search, query="nowhere") == []


def test_reindex_builds_again_and_reports_every_space(tmp_path):
    context = _indexed_workspace(tmp_path)
    (tmp_path / "added.py").write_text("def added():\n    return 1\n")

    rebuilt = _call(context, codegraph_tools.codegraph_reindex)

    assert [space["root"] for space in rebuilt["spaces"]] == ["."]
    assert rebuilt["spaces"][0]["files_seen"] == 2
    added = _call(context, codegraph_tools.codegraph_search, query="added")
    assert [item["qualname"] for item in added if item["kind"] == "function"] == ["added.added"]


def test_the_native_tools_and_the_mcp_server_give_one_answer(tmp_path, monkeypatch):
    """The nine tools of the run and the server an outside client speaks to ask
    ``core.codeindex.answers``: one graph, one shape, so a config that used the
    old server and one that names the tools cannot disagree."""
    from core.codeindex import mcp as codeindex_mcp

    context = _indexed_workspace(tmp_path)
    native = _call(context, codegraph_tools.codegraph_callers, name="helper")

    monkeypatch.delenv(codeindex_mcp.ROOTS_ENV, raising=False)
    monkeypatch.setattr(codeindex_mcp, "_PROJECT", tmp_path.resolve())
    with codeindex_mcp._graph().open() as scope:
        direct = codeindex_mcp._answer(codeindex_mcp.answers.callers(scope, "helper"))
    direct = json.loads(direct)

    assert direct["symbol"] == native["symbol"]
    assert [(item["qualname"], item["path"]) for item in direct["items"]] == [
        (item["qualname"], item["path"]) for item in native["items"]
    ]
