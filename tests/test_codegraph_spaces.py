"""The index reaches every space the run reaches (codegraph, core.codeindex).

A chat works in its own workspace and reaches its project's and its user's
spaces (web_chat.space). The index - the tool and the MCP server alike -
covers all of them: one answer, paths the file tools can open.
"""

import os
from pathlib import Path
from types import SimpleNamespace

from core.codeindex import build as build_index
from core.codeindex import mcp as codeindex_mcp
from core.codeindex import query, store
from utils.path_utils import run_roots, server_roots


class _Config:
    def __init__(self, working_directory):
        self._working_directory = str(working_directory)

    def get_working_directory(self):
        return self._working_directory


def _factory(tmp_path, container_id=None, extra_roots=None):
    return SimpleNamespace(
        config=_Config(tmp_path),
        container_id=container_id,
        extra_roots=dict(extra_roots or {}),
    )


def _indexed(root: Path):
    build_index(root)
    return store.open_for(root)


def test_run_roots_are_the_workspace_and_the_spaces_beside_it(tmp_path):
    project, user = tmp_path / "project", tmp_path / "user"
    for space in (project, user):
        space.mkdir()

    roots = run_roots(_factory(tmp_path, extra_roots={"/project": str(project), "/user": str(user)}))

    assert roots == [tmp_path.resolve(), project.resolve(), user.resolve()]


def test_run_roots_skip_a_space_that_is_not_there(tmp_path):
    gone = tmp_path / "gone"

    roots = run_roots(_factory(tmp_path, extra_roots={"/gone": str(gone)}))

    assert roots == [tmp_path.resolve()]


def test_server_roots_are_the_container_paths_inside_a_container(tmp_path):
    """A server in the run's container is mounted at the agent's own paths."""
    factory = _factory(
        tmp_path,
        container_id="c",
        extra_roots={"/project": str(tmp_path / "project"), "/user": str(tmp_path / "user")},
    )

    assert server_roots(factory) == ["/workspace", "/project", "/user"]


def test_server_roots_are_the_host_paths_without_a_container(tmp_path):
    user = tmp_path / "user"
    user.mkdir()

    factory = _factory(tmp_path, extra_roots={"/user": str(user), "/gone": str(tmp_path / "gone")})

    assert server_roots(factory) == [str(tmp_path.resolve()), str(user.resolve())]


def test_all_roots_add_the_runs_other_spaces(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setattr(codeindex_mcp, "_PROJECT", tmp_path)
    monkeypatch.setenv(
        codeindex_mcp.ROOTS_ENV,
        os.pathsep.join([str(other), str(tmp_path / "gone"), str(tmp_path)]),
    )

    assert codeindex_mcp.all_roots() == [tmp_path.resolve(), other.resolve()]


def test_all_roots_without_the_env_is_the_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv(codeindex_mcp.ROOTS_ENV, raising=False)
    monkeypatch.setattr(codeindex_mcp, "_PROJECT", tmp_path)

    assert codeindex_mcp.all_roots() == [tmp_path.resolve()]


def test_answer_paths_carry_the_root_of_their_space(tmp_path, monkeypatch):
    """The workspace's paths stay relative; another space's carry its root, so
    they open in the file tools instead of a workspace path that is not it."""
    workspace, other = tmp_path / "ws", tmp_path / "other"
    for space in (workspace, other):
        space.mkdir()
    (workspace / "app.py").write_text("def plan():\n    return 1\n")
    (other / "web.py").write_text("def page():\n    return 2\n")
    monkeypatch.setattr(codeindex_mcp, "_PROJECT", workspace.resolve())

    with _indexed(workspace) as mine, _indexed(other) as theirs:
        found = codeindex_mcp._adjust(other, query.search(theirs, "page", limit=5))
        assert [item["path"] for item in found] == [f"{other.as_posix()}/web.py"]

        same = codeindex_mcp._adjust(workspace, query.search(mine, "plan", limit=5))
        assert [item["path"] for item in same] == ["app.py"]


def test_a_name_settles_in_the_first_space_that_has_it(tmp_path):
    workspace, other = tmp_path / "ws", tmp_path / "other"
    for space in (workspace, other):
        space.mkdir()
    (workspace / "app.py").write_text("def plan():\n    return 1\n")
    (other / "web.py").write_text("def plan():\n    return 2\n")

    with _indexed(workspace) as mine, _indexed(other) as theirs:
        opened = [(workspace, mine), (other, theirs)]

        answer, candidates = codeindex_mcp._first_root(
            opened, "plan", lambda connection: query.callers(connection, "plan"))
        assert answer is not None and answer["symbol"] == "app.plan"
        assert not candidates

        answer, candidates = codeindex_mcp._first_root(
            opened, "missing", lambda connection: query.callers(connection, "missing"))
        assert answer is None and not candidates


def test_an_ambiguous_name_lists_the_candidates_of_every_space(tmp_path):
    workspace, other = tmp_path / "ws", tmp_path / "other"
    for space in (workspace, other):
        space.mkdir()
    (workspace / "alpha.py").write_text("class Alpha:\n    def plan(self):\n        return 1\n")
    (workspace / "beta.py").write_text("class Beta:\n    def plan(self):\n        return 2\n")

    with _indexed(workspace) as mine, _indexed(other) as theirs:
        opened = [(workspace, mine), (other, theirs)]

        answer, candidates = codeindex_mcp._first_root(
            opened, "plan", lambda connection: query.callers(connection, "plan"))

        assert answer is None
        # both plans of the workspace, named so the caller can ask again
        assert "alpha.Alpha.plan" in candidates and "beta.Beta.plan" in candidates