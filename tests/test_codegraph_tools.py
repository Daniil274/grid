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


def _context(working_directory: Path, container_id=None):
    factory = SimpleNamespace(config=_Config(working_directory), container_id=container_id)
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


def test_an_empty_directory_is_not_reported_as_ready(tmp_path):
    result = _invoke(_context(tmp_path))

    assert not result.startswith("✅") and "ready" not in result
    assert "is empty: 0 files indexed" in result and "grep_tool" in result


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
