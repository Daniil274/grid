"""The built-in code index: what it reads, what it refuses to pretend, and how fast.

The point of the index is a machine with nothing installed, so the tests use
only temporary directories and the standard library: no codegraph, no npm, no
network. Python is read exactly; other languages by a scanner, and every answer
from a scanned file says so.
"""

import json
from pathlib import Path

import pytest

from core.codeindex import indexer, query, store
from core.codeindex.languages import parse, parse_python, parse_scanned

PYTHON = '''
import os


class Store:
    """Holds things."""

    def __init__(self, path):
        self.path = path

    def close(self, reason="done"):
        """Close it."""
        return self._commit(reason)

    def _commit(self, reason):
        return os.path.exists(self.path)


def open_store(path):
    store = Store(path)
    return store
'''


def _project(root: Path) -> None:
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "store.py").write_text(PYTHON)
    (root / "app.js").write_text(
        'import { load } from "./pkg/load.js";\n'
        "export async function start(config) {\n"
        "  const data = load(config);\n"
        "  return parseJson(data);\n"
        "}\n"
        "export class Server {\n"
        "  listen(port) { return bind(port); }\n"
        "}\n"
    )
    (root / "main.go").write_text(
        "package main\n\nfunc (s *Service) Start(ctx Context) error {\n\treturn selfupdate.Update(ctx)\n}\n\n"
        "func helper(x int) int { return x + 1 }\n"
    )


@pytest.fixture()
def project(tmp_path):
    _project(tmp_path)
    return tmp_path


def test_python_is_read_exactly(project):
    report = indexer.build(project)
    assert report.files_seen == 4
    with store.open_for(project) as connection:
        symbols = query.search(connection, "close", limit=5)
    close = symbols[0]
    assert close["kind"] == "method"
    assert close["qualname"] == "pkg.store.Store.close"
    assert close["signature"] == "(reason=...)"
    assert "Close it." in close["doc"]
    assert "approximate" not in close


def test_other_languages_are_still_read(project):
    indexer.build(project)
    with store.open_for(project) as connection:
        status = query.status(connection)
        js = query.search(connection, "start", limit=5)
        go = query.search(connection, "Start", limit=5)
    assert status["languages"] == {"python": 2, "javascript": 1, "go": 1}
    assert any(item["qualname"] == "app.start" for item in js)
    assert any("Service.Start" in item["qualname"] for item in go)
    # Scanned files are marked: an answer never passes for a parsed one.
    assert all(item.get("approximate") for item in js)


def test_calls_and_imports_of_every_language(project):
    indexer.build(project)
    with store.open_for(project) as connection:
        callees = query.callees(connection, "app.start")
        names = {item["name"] for item in callees["items"]}
        imports = [item["name"] for item in query.callees(connection, "app")["items"]
                   if item["kind"] == "imports"]
        go = query.callees(connection, "main.Service.Start")
    assert {"load", "parseJson"} <= names
    assert "./pkg/load.js" in imports
    assert any(item["name"] == "Update" for item in go["items"])


def test_an_ambiguous_name_is_answered_not_emptied(project):
    indexer.build(project)
    with store.open_for(project) as connection:
        # ``close`` exists once here; invent a second definition to be sure.
        (project / "other.py").write_text("def close():\n    return 1\n")
        indexer.build(project)
        answer = query.callers(connection, "close")
    assert answer["items"] == []
    assert "ambiguous" in answer["note"]
    assert answer["candidates"]


def test_a_second_build_reads_only_what_changed(project):
    indexer.build(project)
    report = indexer.build(project)
    assert report.parsed == 0
    assert report.unchanged == report.files_seen
    (project / "pkg" / "store.py").write_text(PYTHON + "\n\ndef added():\n    return 2\n")
    report = indexer.build(project)
    assert report.parsed == 1
    with store.open_for(project) as connection:
        assert query.search(connection, "added", limit=1)


def test_unresolved_edges_are_kept_not_guessed(project):
    indexer.build(project)
    with store.open_for(project) as connection:
        status = query.status(connection)
        callees = query.callees(connection, "pkg.store.Store.close")
    assert status["unresolved"] > 0
    # ``_commit`` resolves inside the class; an unknown name stays unresolved.
    resolved = {item["name"]: item["resolved"] for item in callees["items"]}
    assert resolved["_commit"] is True


def test_impact_walks_the_callers(project):
    (project / "pkg" / "use.py").write_text(
        "from pkg.store import open_store\n\n\ndef run():\n    open_store('x')\n")
    indexer.build(project)
    with store.open_for(project) as connection:
        answer = query.impact(connection, "pkg.store.open_store", depth=2)
    reached = {item["qualname"] for item in answer["items"]}
    assert "pkg.use.run" in reached


def test_the_command_line_answers_without_a_server(project, capsys):
    from core.codeindex.__main__ import main

    assert main(["--path", str(project), "build"]) == 0
    capsys.readouterr()
    assert main(["--path", str(project), "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["files"] == 4
    assert main(["--path", str(project), "search", "close", "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found[0]["qualname"] == "pkg.store.Store.close"


def test_a_broken_file_does_not_break_the_build(tmp_path):
    (tmp_path / "bad.py").write_text("def broken(:\n")
    (tmp_path / "good.py").write_text("def fine():\n    return 1\n")
    report = indexer.build(tmp_path)
    assert report.parsed == 1
    assert report.errors and "bad.py" in report.errors[0]
    with store.open_for(tmp_path) as connection:
        assert query.search(connection, "fine", limit=1)


def test_removed_files_leave_the_index(tmp_path):
    (tmp_path / "gone.py").write_text("def bye():\n    return 1\n")
    indexer.build(tmp_path)
    (tmp_path / "gone.py").unlink()
    report = indexer.build(tmp_path)
    assert report.removed == 1
    with store.open_for(tmp_path) as connection:
        assert query.search(connection, "bye", limit=5) == []


def test_a_comment_is_not_code():
    parsed = parse("a/b.js", "// callMeNow()\nfunction real() {\n  /* alsoNot() */\n  done();\n}\n")
    names = {edge.name for edge in parsed.edges}
    assert "callMeNow" not in names
    assert "alsoNot" not in names
    assert "done" in names


def test_python_nesting_carries_its_parents():
    parsed = parse_python("pkg/mod.py", PYTHON)
    qualnames = {symbol.qualname: symbol for symbol in parsed.symbols}
    assert qualnames["pkg.mod.Store.close"].parent == "pkg.mod.Store"
    assert qualnames["pkg.mod.Store"].kind == "class"
    assert qualnames["pkg.mod"].kind == "module"


def test_scanned_languages_declare_themselves():
    parsed = parse_scanned("x.ts", "typescript", "export function a() {\n  return b();\n}\n")
    assert parsed.parser == "regex"
    assert parsed.language == "typescript"
    assert {symbol.name for symbol in parsed.symbols} >= {"a"}
