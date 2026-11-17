"""The native tracker: the same meaning as bd, without bd.

The contract these tests hold to is not "it looks similar": it is what the
tools and the UI above read - statuses, ``ready`` membership, edges, the shapes
of answers, and the promise that a plan is all or nothing.
"""

import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest
from agents.tool_context import ToolContext

from core.tracker import commands, export, selection, store
from core.tracker.issues import Tracker
from tools import beads_tools
from tools.beads_tools import PlanTask, plan


def context_in():
    return ToolContext(
        context=SimpleNamespace(factory=None, container_id=None),
        tool_name="beads_create", tool_call_id="c1", tool_arguments="{}",
    )


def native(tmp_path, **kwargs):
    return Tracker(tmp_path, actor=kwargs.pop("actor", "grid:test"), **kwargs)


def run(tmp_path, *argv, actor="grid:test"):
    return commands.execute(list(argv), tmp_path, actor=actor)


@pytest.fixture
def project(tmp_path):
    result = run(tmp_path, "init", "--prefix", "demo")
    assert result.success
    return tmp_path


def titles(tracker):
    return [row["title"] for row in tracker.ready()]


# ── meaning ───────────────────────────────────────────────────────────────
def test_a_new_task_is_open_and_ready(project):
    tracker = native(project)
    issue = tracker.create("write the plan")
    assert issue["status"] == "open"
    assert titles(tracker) == ["write the plan"]
    tracker.disconnect()


def test_an_edge_holds_a_task_back_without_renaming_its_status(project):
    """bd never derives a status from edges; neither does this."""
    tracker = native(project)
    parent = tracker.create("first")
    child = tracker.create("second", depends_on=[parent["id"]])
    assert child["status"] == "open"
    assert titles(tracker) == ["first"]
    assert [dep["id"] for dep in tracker.show(child["id"])["dependencies"]] == [parent["id"]]
    tracker.disconnect()


def test_closing_a_blocker_makes_the_child_ready_again(project):
    tracker = native(project)
    parent = tracker.create("first")
    child = tracker.create("second", depends_on=[parent["id"]])
    tracker.close(parent["id"], "done")
    assert titles(tracker) == ["second"]
    assert tracker.show(child["id"])["status"] == "open"
    tracker.disconnect()


def test_a_claimed_task_is_not_ready(project):
    tracker = native(project)
    issue = tracker.create("taken")
    tracker.update(issue["id"], status="in_progress", assignee="grid:test")
    assert titles(tracker) == []
    tracker.disconnect()


def test_the_reply_carries_the_fields_the_tools_read_back(project):
    tracker = native(project)
    issue = tracker.create("with everything", priority=1, issue_type="bug",
                           description="details", acceptance="green tests",
                           assignee="grid:alice", external_ref="grid-op:abc")
    for field in ("id", "title", "description", "status", "priority", "issue_type",
                  "created_at", "updated_at", "acceptance_criteria", "assignee",
                  "external_ref"):
        assert field in issue, field
    assert issue["priority"] == 1
    assert issue["external_ref"] == "grid-op:abc"
    tracker.disconnect()


def test_an_external_reference_is_kept_unique(project):
    tracker = native(project)
    tracker.create("one", external_ref="grid-op:x")
    with pytest.raises(Exception):
        tracker.create("two", external_ref="grid-op:x")
    tracker.disconnect()


# ── the plan ──────────────────────────────────────────────────────────────
def test_a_plan_is_one_transaction(project):
    tracker = native(project)
    planned = tracker.plan(
        [{"key": "a", "title": "A"}, {"key": "b", "title": "B"}],
        [{"from_key": "b", "to_key": "a"}],
    )
    assert set(planned["ids"]) == {"a", "b"}
    assert titles(tracker) == ["A"]
    tracker.disconnect()


def test_a_plan_with_an_unknown_endpoint_creates_nothing(project):
    tracker = native(project)
    before = tracker.counts()
    with pytest.raises(ValueError, match="unknown"):
        tracker.plan([{"key": "a", "title": "A"}], [{"from_key": "a", "to_key": "ghost"}])
    assert tracker.counts() == before
    tracker.disconnect()


def test_a_plan_may_depend_on_an_existing_task(project):
    tracker = native(project)
    existing = tracker.create("already here")
    planned = tracker.plan([{"key": "a", "title": "A"}],
                           [{"from_key": "a", "to_id": existing["id"]}])
    assert titles(tracker) == ["already here"]
    tracker.close(existing["id"])
    assert planned["ids"]["a"] in [row["id"] for row in tracker.ready()]
    tracker.disconnect()


# ── the command surface the tools speak ───────────────────────────────────
def test_json_answers_are_what_the_tools_parse(project):
    created = json.loads(run(project, "create", "--json", "--priority=1",
                             "--type=task", "--", "parsed").output)
    assert created["id"] and created["title"] == "parsed"
    listed = json.loads(run(project, "list", "--limit", "0", "--all", "--json").output)
    assert [item["id"] for item in listed] == [created["id"]]
    shown = json.loads(run(project, "show", created["id"], "--json").output)
    assert shown["id"] == created["id"]


def test_a_marker_lookup_by_external_reference_works(project):
    """The journal proves a lost write by this query; it must not need bd."""
    run(project, "create", "--json", "--external-ref", "grid-op:xyz", "--", "marked")
    found = json.loads(run(project, "list", "--external-ref", "grid-op:xyz",
                           "--json", "--limit", "0", "--all").output)
    assert [item["title"] for item in found] == ["marked"]
    contains = json.loads(run(project, "list", "--external-contains", "grid-op:",
                              "--json", "--limit", "0", "--all").output)
    assert len(contains) == 1


def test_a_claim_records_status_assignee_and_metadata(project):
    created = json.loads(run(project, "create", "--json", "--", "mine").output)
    claimed = json.loads(run(project, "update", created["id"], "--json", "--claim",
                             "--set-metadata", "grid_op=op1", "--set-metadata",
                             "grid_run=r1").output)
    assert claimed["status"] == "in_progress"
    assert claimed["assignee"] == "grid:test"
    assert claimed["metadata"] == {"grid_op": "op1", "grid_run": "r1"}


def test_an_unknown_command_is_refused_not_guessed(project):
    with pytest.raises(commands.CommandError):
        run(project, "mol", "pour")


# ── data: export, import, verify ──────────────────────────────────────────
BD_EXPORT = "\n".join([
    json.dumps({"id": "old-1", "title": "first", "status": "closed", "priority": 1,
                "issue_type": "task", "description": "d", "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-02T00:00:00Z", "close_reason": "done",
                "dependencies": []}),
    json.dumps({"id": "old-2", "title": "second", "status": "open", "priority": 2,
                "issue_type": "task", "description": "", "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "dependencies": [{"id": "old-1", "dependency_type": "blocks"}]}),
])


def test_a_bd_export_round_trips_with_its_ids_and_edges(tmp_path):
    source = tmp_path / "export.jsonl"
    source.write_text(BD_EXPORT, encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    stats = export.import_bd(source, project)
    assert stats["imported"] == 2 and stats["edges"] == 1
    report = export.verify(source, project)
    assert report["ok"], report["problems"]
    tracker = native(project)
    assert tracker.show("old-2")["status"] == "open"
    # old-1 arrived closed, so its child is ready; reopening it holds the child back.
    assert [row["id"] for row in tracker.ready()] == ["old-2"]
    tracker.update("old-1", status="open")
    assert [row["id"] for row in tracker.ready()] == ["old-1"]
    tracker.close("old-1")
    assert [row["id"] for row in tracker.ready()] == ["old-2"]
    tracker.disconnect()


def test_a_difference_is_reported_not_smoothed_over(tmp_path):
    source = tmp_path / "export.jsonl"
    source.write_text(BD_EXPORT, encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    export.import_bd(source, project)
    tracker = native(project)
    tracker.update("old-2", status="closed")
    tracker.disconnect()
    report = export.verify(source, project)
    assert not report["ok"]
    assert any("status" in problem for problem in report["problems"])


# ── the tools, end to end, without bd ─────────────────────────────────────
@pytest.mark.asyncio
async def test_create_and_plan_through_the_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("GRID_TRACKER_BACKEND", "native")
    monkeypatch.chdir(tmp_path)
    assert selection.use_native(tmp_path)
    assert run(tmp_path, "init", "--prefix", "demo").success

    created = await beads_tools.create_bead(context_in(), "a task", priority=1)
    answer = json.loads(created)
    assert answer["committed"] is True and answer["id"]

    planned = await plan(context_in(), [
        PlanTask(key="first", title="First", description="do first"),
        PlanTask(key="second", title="Second", description="do second", depends_on=["first"]),
    ])
    planned_answer = json.loads(planned)
    assert planned_answer["committed"] is True
    assert set(planned_answer["ids"]) == {"first", "second"}
    assert planned_answer["waiting"]

    tracker = native(tmp_path)
    assert sorted(titles(tracker)) == ["First", "a task"]
    tracker.disconnect()


@pytest.mark.asyncio
async def test_the_tools_stay_on_bd_until_a_project_is_migrated(monkeypatch, tmp_path):
    """A bd project must not change its tracker just because native exists."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".beads").mkdir()
    assert not selection.use_native(tmp_path)
    monkeypatch.setenv("GRID_TRACKER_BACKEND", "native")
    assert selection.use_native(tmp_path)


# ── several processes, one file ───────────────────────────────────────────
def _writer(directory, count):
    tracker = Tracker(directory, actor="grid:writer")
    for index in range(count):
        tracker.create(f"concurrent {index}")
    tracker.disconnect()


def test_two_processes_write_one_tracker_without_a_gate(project):
    import multiprocessing as mp

    methods = mp.get_all_start_methods()
    ctx = mp.get_context("fork" if "fork" in methods else "spawn")
    procs = [ctx.Process(target=_writer, args=(str(project), 10)) for _ in range(2)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=120)
    assert [proc.exitcode for proc in procs] == [0, 0]
    tracker = native(project)
    assert len(list(tracker.issue_ids())) == 20
    tracker.disconnect()


# ── parity with bd, when bd is here ───────────────────────────────────────
BD = shutil.which("bd")


def _bd(directory, *argv):
    env = dict(os.environ, BEADS_DISABLE_DOCKER_FALLBACK="1")
    done = subprocess.run(["bd", *argv], cwd=str(directory), capture_output=True,
                          text=True, env=env, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.skipif(not BD, reason="bd is not installed here")
def test_the_same_script_gives_the_same_ready_set_in_bd_and_native(tmp_path):
    """Parity that matters: which tasks are ready, and their statuses."""
    bd_dir = tmp_path / "with-bd"
    native_dir = tmp_path / "with-native"
    bd_dir.mkdir()
    native_dir.mkdir()
    _bd(bd_dir, "init", "--non-interactive", "--skip-agents", "--skip-hooks", "--prefix", "p")
    run(native_dir, "init", "--prefix", "p")

    def script(create, dep, close, ready):
        first = create("first")
        second = create("second")
        third = create("third")
        dep(second, first)
        dep(third, second)
        close(first)
        return sorted(row["title"] for row in ready())

    def bd_create(title):
        return json.loads(_bd(bd_dir, "create", "--json", "--", title))["id"]

    bd_ready_titles = script(
        bd_create,
        lambda child, parent: _bd(bd_dir, "dep", "add", child, parent),
        lambda issue: _bd(bd_dir, "close", issue, "--reason", "done"),
        lambda: json.loads(_bd(bd_dir, "ready", "--json")),
    )

    tracker_holder = {}

    def native_create(title):
        tracker_holder.setdefault("t", native(native_dir))
        return tracker_holder["t"].create(title)["id"]

    native_ready_titles = script(
        native_create,
        lambda child, parent: tracker_holder["t"].dep("add", child, parent),
        lambda issue: tracker_holder["t"].close(issue),
        lambda: tracker_holder["t"].ready(),
    )
    tracker_holder["t"].disconnect()
    assert native_ready_titles == bd_ready_titles
