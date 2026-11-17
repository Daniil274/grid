"""init_codegraph picks the best index this machine can build.

codegraph is the better index where it is installed: it parses many languages
with real grammars. The built-in one is what a user's machine, a phone or a
bare CI runner has. Both answer the same tool, so the chain decides - not the
prompt, and not a silent change of meaning.
"""

import asyncio
import json
import shutil

import pytest

from core import tool_backends
import tools.codegraph_tools as codegraph_tools


@pytest.fixture(autouse=True)
def clean():
    # Only this tool's chain: other suites share the registry in one process.
    tool_backends.reset("init_codegraph")
    codegraph_tools._register_backend(*codegraph_tools._TOOL_BACKENDS)
    yield
    tool_backends.reset("init_codegraph")


def _which(programs):
    """A ``shutil.which`` that knows exactly these programs."""
    def which(name, *args, **kwargs):
        return f"/usr/bin/{name}" if name in programs else None
    return which


def test_codegraph_goes_first_where_it_is_installed(monkeypatch):
    monkeypatch.setattr(shutil, "which", _which({"codegraph"}))
    assert [b.name for b in tool_backends.backends("init_codegraph")] == ["codegraph", "codeindex"]
    assert tool_backends.resolve("init_codegraph").chosen.name == "codegraph"


def test_the_builtin_index_answers_on_a_machine_with_nothing(monkeypatch):
    monkeypatch.setattr(shutil, "which", _which(set()))
    resolution = tool_backends.resolve("init_codegraph")
    assert resolution.chosen is not None
    assert resolution.chosen.kind == "native"
    assert resolution.reasons["codegraph"]


def test_the_tool_requirement_is_met_by_either_executor(monkeypatch):
    from utils.tool_requirements import unmet

    monkeypatch.setattr(shutil, "which", _which(set()))
    assert unmet(codegraph_tools.TOOL_REQUIREMENTS["init_codegraph"]) == []


def test_the_builtin_index_reports_what_it_read(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", _which(set()))
    (tmp_path / "a.py").write_text("def one():\n    return two()\n")
    (tmp_path / "b.js").write_text("function three() {\n  return four();\n}\n")

    class Context:
        context = None

    # The tool resolves its directory inside the agent's workspace, so the
    # workspace is where the project is - as it is in a real run.
    monkeypatch.chdir(tmp_path)
    payload = json.dumps({"directory": "."})
    answer = asyncio.run(codegraph_tools.init_codegraph.on_invoke_tool(Context(), payload))
    assert "Local code index" in answer
    assert "python" in answer and "javascript" in answer
    assert (tmp_path / ".grid" / "codeindex.db").is_file()
