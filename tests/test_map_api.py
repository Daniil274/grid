"""The visual GRID's map API (web_chat/map_api.py) and its page route.

The tracker is a real one, made in ``tmp_path`` by the built-in tracker itself
(``tools.beads_tools.run_tracker``), and only the *answer* is stubbed where a
test is about the route's own behaviour (the items it makes of the tasks, the
bounds it holds, what it does when the tracker refuses). The project's space is
a real directory, so the files are listed by the same code the files page uses.
Two spaces stand behind one app for the isolation test: a project of one is not
found by the other.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from core.tracker import store as tracker_store
from tools import beads_tools
from web_chat import map_api
from web_chat.map_api import register_map_routes
from web_chat.projects import ProjectStore
from web_chat.turns import TurnBoard


# -- the space -------------------------------------------------------------------


class FakeManager:
    """What the map asks of a context manager: the chats, a chat's messages and runs."""

    def __init__(self, views, messages=None, executions=None):
        self._views = views
        self._messages = messages if messages is not None else {}
        self._executions = executions if executions is not None else {}

    def conversation_views(self):
        return list(self._views)

    def get_context_messages(self, context_id, *, limit=None, preview_limit=500, include_full=False):
        messages = list(self._messages.get(context_id, []))
        return {
            "context_id": context_id,
            "count": len(messages),
            "messages": messages[-limit:] if limit else messages,
        }

    def get_context_executions(self, context_id, *, limit=None, preview_limit=500, include_full=False):
        executions = list(self._executions.get(context_id, []))
        return {
            "context_id": context_id,
            "count": len(executions),
            "executions": executions[-limit:] if limit else executions,
        }


class FakeSpace:
    """A space with a real project store and a real folder of files."""

    def __init__(self, root: Path, *, project_spaces=True):
        root.mkdir(parents=True, exist_ok=True)
        self.project_store = ProjectStore(root / "projects.json")
        self.project_exists = self.project_store.exists
        self.chat_spaces = project_spaces
        self.layout = SimpleNamespace(project_spaces=root / "projects")
        self.turns = TurnBoard()
        self.workspace_path = str(root / "workspace")
        self._views = []
        #: Stored messages by chat id, as the context manager would answer them.
        self.messages = {}
        #: Stored runs by chat id, as the context manager would answer them.
        self.executions = {}
        self.waiting = {}

    def context_manager(self):
        return FakeManager(self._views, self.messages, self.executions)

    def awaiting_approval(self):
        return self.waiting

    def space_dir(self, project_id: str) -> Path:
        directory = self.layout.project_spaces / project_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory


def view(chat_id: str, project_id, *, title=None, updated_at="2026-01-01T00:00:00Z", messages=None):
    return {
        "id": chat_id,
        "metadata": {"project_id": project_id, "title": title or chat_id},
        "updated_at": updated_at,
        "messages": messages or [],
    }


class TrackerAnswers:
    """A stand-in for one tracker read: canned answers, and what was asked."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    async def __call__(self, args, cwd=None):
        self.calls.append((list(args), Path(cwd)))
        return self.answer(args, Path(cwd)) if callable(self.answer) else self.answer


def issue(task_id, *, created_at="2026-01-01T00:00:00Z", status="open", **extra):
    """One tracker issue, with the secret fields the map must never pass on."""
    return {
        "id": task_id,
        "title": f"Task {task_id}",
        "status": status,
        "description": "SECRET description",
        "notes": "SECRET notes",
        "acceptance_criteria": "",
        "priority": 2,
        "issue_type": "task",
        "assignee": None,
        "created_at": created_at,
        "updated_at": created_at,
        "dependencies": [],
        **extra,
    }


def make_app(spaces, build=None):
    """An app whose space is chosen by the ``x-user`` header (one per user)."""
    app = FastAPI()
    api = APIRouter()

    def current_space(request: Request):
        user = request.headers.get("x-user", "u1")
        if user not in spaces:
            raise HTTPException(status_code=401, detail="Sign in")
        return spaces[user]

    register_map_routes(api, current_space, build=build)
    app.include_router(api)
    return app


def state(root: Path) -> dict[str, tuple]:
    """Every path of *root* with its size and moment: a tree, byte for byte."""
    return {
        str(path.relative_to(root)): (path.stat().st_size, path.stat().st_mtime_ns, path.is_dir())
        for path in sorted(root.rglob("*"))
    }


@pytest.fixture
def tracker(monkeypatch):
    """The map's tracker read, answered from here instead of from the database."""
    stub = TrackerAnswers({"success": True, "data": []})
    monkeypatch.setattr(map_api, "run_tracker", stub)
    return stub


@pytest.fixture
def space(tmp_path):
    return FakeSpace(tmp_path / "u1")


@pytest.fixture
def client(space, tracker):
    return TestClient(make_app({"u1": space}))


def make_tracker(directory: Path, project_id: str) -> None:
    """A real tracker of the project's own, made by the tracker itself."""
    directory.mkdir(parents=True, exist_ok=True)
    answer = asyncio.run(
        beads_tools.run_tracker(["init", "--prefix", project_id], cwd=str(directory))
    )
    assert answer["success"], answer


def project(space, title="Grid", parent_id=None, description=""):
    """A project of *space* whose own directory holds a real tracker."""
    record = space.project_store.create(title, parent_id=parent_id, description=description)
    make_tracker(space.layout.project_spaces / record.id, record.id)
    return record


# -- the map ---------------------------------------------------------------------


def test_the_map_has_the_page_contract(client, space, tracker):
    root = project(space, "GRID", description="the app")
    child = project(space, "Chats", parent_id=root.id)
    archived = project(space, "Archived", parent_id=root.id)
    space.project_store.update(archived.id, archived=True)
    space._views = [
        view("chat-1", root.id, title="First chat", updated_at="2026-02-01T00:00:00Z"),
        view("chat-2", root.id, title="Second chat", updated_at="2026-01-01T00:00:00Z"),
        view("chat-other", "prj-other", title="Elsewhere"),
    ]
    tracker.answer = {"success": True, "data": [issue(f"{root.id}-a", status="in_progress", dependencies=[
        {"depends_on_id": f"{root.id}-b", "type": "blocks", "title": "Other"},
    ])]}
    (space.space_dir(root.id) / "notes.md").write_text("hi", encoding="utf-8")

    body = client.get(f"/api/projects/{root.id}/map").json()

    assert body["project"] == {
        "id": root.id,
        "title": "GRID",
        "parent_id": None,
        "description": "the app",
        "updated_at": body["project"]["updated_at"],
    }
    assert body["path"] == []
    assert body["children"] == [{"id": child.id, "title": "Chats"}]

    tasks = body["tasks"]
    assert tasks["available"] is True and tasks["reason"] is None
    assert tasks["total"] == 1 and tasks["truncated"] is False
    task = tasks["items"][0]
    assert set(task) == set(map_api.TASK_FIELDS)
    assert (task["id"], task["state"], task["depends_on"]) == (f"{root.id}-a", "in_progress", [f"{root.id}-b"])
    # The map shows where a task is, never what it says.
    assert "SECRET" not in json.dumps(body)
    assert tasks["counts"]["in_progress"] == 1
    # A task carries the place it was read from, like a file.
    assert tasks["source"] == map_api.SOURCE_PROJECT

    # Newest chat first; the other project's chat never appears.
    assert [item["chat_id"] for item in body["chats"]["items"]] == ["chat-1", "chat-2"]
    assert body["chats"]["total"] == 2
    # The map is a summary: no chat's steps and no chat's activity live here.
    assert "processes" not in body
    assert set(body["chats"]["items"][0]) == {
        "chat_id", "title", "updated_at", "active", "awaiting_approval",
        "task_links", "task_links_total", "task_link_counts",
        # The desk's own state: the newest public action and its sub-agents,
        # so the office shows what happens without opening a chat.
        "last_step", "subagents", "active_agents",
    }
    assert body["chats"]["items"][0]["last_step"] is None
    assert body["chats"]["items"][0]["subagents"] == []

    files = body["files"]
    assert files["available"] is True
    assert files["source"] == map_api.SOURCE_PROJECT and files["note"] is None
    assert [item["name"] for item in files["items"]] == ["notes.md"]
    assert files["items"][0]["kind"] == "file" and files["items"][0]["size"] == 2

    # The read was one list of this project's own tracker, and nothing that writes.
    assert tracker.calls[0][1] == space.layout.project_spaces / root.id
    assert tuple(tracker.calls[0][0]) == map_api.TRACKER_LIST_ARGS
    assert "--all" in tracker.calls[0][0] and "--json" in tracker.calls[0][0]
    assert body["files_url"] == "/files?context=chat-1&path=project"


def test_the_map_names_the_running_commit_and_nothing_more(space, tracker):
    root = project(space)
    full = "abcdef0" + "1" * 33
    build = {"version": "1.2.3", "commit": "abcdef0", "commit_full": full, "source": "git"}
    app = make_app({"u1": space}, build=lambda: build)

    response = TestClient(app).get(f"/api/projects/{root.id}/map")

    assert response.status_code == 200
    # A website-only operator sees which code is live: the short commit, not a path.
    assert response.json()["server"] == {
        "version": "1.2.3", "commit": "abcdef0", "source": "git",
        "reason_code": None, "reason": None,
    }
    assert full not in response.text


def test_an_unknown_build_carries_a_typed_reason(space, tracker):
    root = project(space)
    build = {"version": "1.2.3", "commit": "unknown", "commit_full": "unknown", "source": "unknown"}
    app = make_app({"u1": space}, build=lambda: build)

    server = TestClient(app).get(f"/api/projects/{root.id}/map").json()["server"]

    assert server["commit"] is None and server["source"] == "unknown"
    assert server["reason_code"] == map_api.BUILD_UNKNOWN
    assert server["reason"] == map_api.BUILD_UNKNOWN_TEXT
    assert server["version"] == "1.2.3"


def test_a_build_value_that_is_not_a_commit_is_never_shown(space, tracker):
    """An environment stamp is not trusted as a hash: no paths or secrets leak."""
    root = project(space)
    build = {"version": "1.2.3", "commit": "/srv/secret", "commit_full": "/srv/secret", "source": "env"}
    body = TestClient(make_app({"u1": space}, build=lambda: build)).get(
        f"/api/projects/{root.id}/map"
    ).json()

    assert body["server"]["commit"] is None
    assert body["server"]["reason_code"] == map_api.BUILD_UNKNOWN
    assert "/srv/secret" not in json.dumps(body)


def test_the_path_is_the_ancestors_from_the_root(client, space):
    top = project(space, "Top")
    middle = project(space, "Middle", parent_id=top.id)
    leaf = project(space, "Leaf", parent_id=middle.id)

    body = client.get(f"/api/projects/{leaf.id}/map").json()

    assert body["path"] == [{"id": top.id, "title": "Top"}, {"id": middle.id, "title": "Middle"}]
    assert body["children"] == []


def test_an_unknown_project_is_not_found(client):
    response = client.get("/api/projects/prj-00000000-nope/map")
    assert response.status_code == 404
    assert response.json() == {"detail": "Project not found"}


def test_another_users_project_is_not_found(tmp_path, tracker, space):
    theirs = FakeSpace(tmp_path / "u2")
    project(theirs, "Theirs")
    client = TestClient(make_app({"u1": space, "u2": theirs}))

    mine = project(space, "Mine")
    assert client.get(f"/api/projects/{mine.id}/map", headers={"x-user": "u1"}).status_code == 200
    # The same id under the other user is another project's store: not found.
    foreign = client.get(f"/api/projects/{mine.id}/map", headers={"x-user": "u2"})
    assert foreign.status_code == 404


# -- bounds ----------------------------------------------------------------------


def test_tasks_are_bounded_and_come_oldest_first(client, space, tracker):
    root = project(space)
    tracker.answer = {
        "success": True,
        "data": [issue(f"{root.id}-t{index:03d}", created_at=f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}Z")
                 for index in range(map_api.TASKS_LIMIT + 5)],
    }

    body = client.get(f"/api/projects/{root.id}/map").json()

    tasks = body["tasks"]
    assert tasks["total"] == map_api.TASKS_LIMIT + 5
    assert tasks["truncated"] is True
    assert len(tasks["items"]) == map_api.TASKS_LIMIT
    assert tasks["items"][0]["id"] == f"{root.id}-t000"
    created = [task["created_at"] for task in tasks["items"]]
    assert created == sorted(created)


def test_chats_are_bounded_and_running_chats_come_first(client, space, tracker):
    root = project(space)
    space._views = [
        view(f"chat-{index:02d}", root.id, updated_at=f"2026-01-{index + 1:02d}T00:00:00Z")
        for index in range(map_api.CHATS_LIMIT + 3)
    ]

    body = client.get(f"/api/projects/{root.id}/map").json()

    chats = body["chats"]
    assert chats["total"] == map_api.CHATS_LIMIT + 3
    assert chats["truncated"] is True
    assert len(chats["items"]) == map_api.CHATS_LIMIT
    # Without a running turn the newest chat is first.
    assert chats["items"][0]["chat_id"] == f"chat-{map_api.CHATS_LIMIT + 2:02d}"
    # A running chat, however old, comes above the idle ones.
    space.turns.register("chat-00", object(), _Running())
    body = client.get(f"/api/projects/{root.id}/map").json()
    assert body["chats"]["items"][0]["chat_id"] == "chat-00"
    assert body["chats"]["items"][0]["active"] is True


class _Running:
    """A task that never finishes: the chat's turn is on."""

    def done(self):
        return False


class _LiveTurn:
    """A running turn as the map reads it: its public steps and plan only."""

    def __init__(self, steps, plan, activity=None):
        self._steps = list(steps)
        self._plan = plan
        self._activity = activity

    def recent_steps(self):
        return list(self._steps)

    def recent_activity(self):
        return self._activity

    def plan_snapshot(self):
        return self._plan


def traced(*steps):
    """One stored assistant message whose metadata holds *steps* as its trace."""
    return {"role": "assistant", "metadata": {"trace": list(steps)}}


def activity_step(step_id, kind="tool", *, title="Step", status="done", at_ms=0,
                  duration_ms=None, subtitle="", body="", refs=(), **extra):
    """One real trace step, with the payloads the activity projection must drop."""
    return {
        "id": step_id,
        "kind": kind,
        "title": title,
        "status": status,
        "at_ms": at_ms,
        "duration_ms": duration_ms,
        "subtitle": subtitle,
        "body": body,
        "refs": [dict(ref) for ref in refs],
        **extra,
    }


def file_ref(detail, label=None):
    return {"kind": "file", "label": label or detail, "detail": detail}


def test_an_idle_chat_links_its_plans_tasks_and_keeps_its_trace_in_the_detail(
    client, space, tracker
):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    # The plan is the newest one the conversation left; its trace is no longer
    # part of the lightweight map - it is read as the chat's own detail.
    space.messages["chat-1"] = [
        traced({"kind": "plan", "title": "Plan · 0/2 done", "plan": {"tasks": [
            {"id": f"{root.id}-a", "title": "SECRET task title",
             "description": "SECRET description", "turn": False},
            {"id": f"{root.id}-b", "notes": "SECRET notes", "turn": True},
            # Another project's task (or a free-form id) is never a link here.
            {"id": "prj-other-1", "turn": True},
        ]}}),
        traced(
            {"id": "s-search", "kind": "tool", "status": "done",
             "title": "Searched the web", "subtitle": "SECRET query"},
            {"id": "s-read", "kind": "tool", "status": "done",
             "title": "  Read   the\nfile  ", "body": "SECRET body"},
            {"id": "s-long", "kind": "tool", "status": "done", "title": "x" * 300},
            {"id": "s-think", "kind": "reasoning", "status": "done",
             "title": "Thinking", "body": "SECRET thinking"},
        ),
    ]

    response = client.get(f"/api/projects/{root.id}/map")
    item = response.json()["chats"]["items"][0]

    # The overview keeps the typed links and none of the chat's steps.
    assert "steps" not in item and "activity" not in item
    assert item["task_links"] == [
        {"task_id": f"{root.id}-a", "relation": map_api.PLAN_RELATION},
        {"task_id": f"{root.id}-b", "relation": map_api.TURN_RELATION},
    ]
    assert item["task_links_total"] == 2
    assert item["task_link_counts"] == {"turn": 1, "plan": 1}
    # What a task says never leaves: only typed links.
    assert "SECRET" not in response.text
    assert "prj-other" not in response.text

    # The same trace, read through the chat's own detail: one bounded title
    # per operation, normalized and cut, and not one step's own words.
    detail_response = detail(client, root.id)
    operations = detail_response.json()["operations"]["items"]
    assert [(op["id"], op["title"]) for op in operations] == [
        ("s-search", "Searched the web"),
        ("s-read", "Read the file"),
        ("s-long", "x" * map_api.ACTIVITY_TITLE_LIMIT),
        ("s-think", "Thinking"),
    ]
    assert all(op["summary"] == "" for op in operations)
    assert "SECRET" not in detail_response.text
    assert "prj-other" not in detail_response.text


def test_a_running_chats_live_plan_replaces_the_stored_one(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    space.messages["chat-1"] = [traced(
        {"kind": "plan", "title": "Plan · 9/9 done", "plan": {"tasks": [
            {"id": f"{root.id}-old", "turn": True},
        ]}},
        {"kind": "tool", "title": "A stored step"},
    )]
    live = _LiveTurn(
        ["Ran the tests", "Wrote the fix", "  Closed   the bead "],
        {"tasks": [
            {"id": f"{root.id}-new", "description": "SECRET", "turn": True},
            {"id": f"{root.id}-kept", "notes": "SECRET", "turn": False},
        ], "counts": {}, "total": 2},
    )
    space.turns.register("chat-1", live, _Running())

    response = client.get(f"/api/projects/{root.id}/map")
    item = response.json()["chats"]["items"][0]

    assert item["active"] is True
    # A running turn's steps are not a summary field of the map either.
    assert "steps" not in item and "activity" not in item
    assert item["task_links"] == [
        {"task_id": f"{root.id}-new", "relation": map_api.TURN_RELATION},
        {"task_id": f"{root.id}-kept", "relation": map_api.PLAN_RELATION},
    ]
    # The live plan replaces the stored one: no link of an older turn.
    assert item["task_links_total"] == 2
    assert item["task_link_counts"] == {"turn": 1, "plan": 1}
    assert f"{root.id}-old" not in response.text
    assert "A stored step" not in response.text
    assert "Ran the tests" not in response.text
    assert "SECRET" not in response.text


def test_the_map_carries_only_the_newest_public_step_and_no_narration(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    space.messages["chat-1"] = [traced(activity_step(
        "stored", "message", title="Stored", subtitle="SECRET stored narration",
    ))]
    live_steps = [
        activity_step(f"live{index}", "tool", title=f"Live {index}") for index in range(7)
    ]
    live_steps.append(activity_step(
        "live-message", "message", title="Live narration", subtitle="Reading the file",
    ))
    live = _LiveTurn(
        ["Live step"],
        {"tasks": [], "counts": {}, "total": 0},
        activity=map_api.public_activity(live_steps),
    )
    space.turns.register("chat-1", live, _Running())

    response = client.get(f"/api/projects/{root.id}/map")
    item = response.json()["chats"]["items"][0]

    # The map is a summary: one step names what the desk does now, and the
    # rest of the trace stays in the chat's own detail.
    assert set(item) == {
        "chat_id", "title", "updated_at", "active", "awaiting_approval",
        "task_links", "task_links_total", "task_link_counts",
        "last_step", "subagents", "active_agents",
    }
    assert item["last_step"] == {
        "id": "live-message", "kind": "message", "title": "Live narration",
        "status": "done", "at_ms": 0, "duration_ms": None, "context_id": "root",
    }
    # A message's narration and a step's payload never reach the map.
    assert "SECRET stored narration" not in response.text
    assert "Reading the file" not in response.text
    assert "Live 0" not in response.text
    assert "Live step" not in response.text


def test_the_chat_detail_keeps_the_hierarchy_and_the_map_has_no_activity(
    client, space, tracker
):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    steps = [
        activity_step("s1", "tool", title="Root action"),
        activity_step(
            "s2", "agent", title="Agent A",
            subtitle="SECRET A prompt", body="SECRET A reasoning",
            input_payload={"prompt": "SECRET A input"},
            result_payload={"report": "SECRET A report"},
        ),
        activity_step("s3", "tool", title="A work", parent_id="s2"),
        activity_step(
            "s4", "message", title="A says", parent_id="s2",
            subtitle="A public line", body="SECRET A message",
        ),
        activity_step(
            "s5", "agent", title="Agent B", status="running", parent_id="s2",
            subtitle="SECRET B prompt", body="SECRET B reasoning",
        ),
        activity_step("s6", "tool", title="B work", status="running", parent_id="s5"),
    ]
    space.messages["chat-1"] = [traced(*steps)]

    # The lightweight map is a summary for both a stored and a running turn.
    stored_item = client.get(f"/api/projects/{root.id}/map").json()["chats"]["items"][0]
    assert "activity" not in stored_item and "steps" not in stored_item
    assert "SECRET" not in json.dumps(stored_item)

    live = _LiveTurn(
        ["Live step"], {"tasks": [], "counts": {}, "total": 0},
        activity=map_api.public_activity(steps),
    )
    space.turns.register("chat-1", live, _Running())
    live_item = client.get(f"/api/projects/{root.id}/map").json()["chats"]["items"][0]
    assert live_item["active"] is True
    assert "activity" not in live_item and "steps" not in live_item

    # The chat's own detail keeps the hierarchy as parent links - and nothing raw.
    response = detail(client, root.id)
    operations = response.json()["operations"]["items"]
    assert [(op["id"], op["parent_id"]) for op in operations] == [
        ("s1", None), ("s2", None), ("s3", "s2"),
        ("s4", "s2"), ("s5", "s2"), ("s6", "s5"),
    ]
    # The message names no id of its own, so its position names it - and that
    # is the run its six operations are tied to.
    assert [op["execution_id"] for op in operations] == ["message:message:0"] * 6
    assert operations[3]["summary"] == "A public line"
    assert operations[4]["status"] == "running"
    assert operations[5]["status"] == "running"
    assert "SECRET" not in response.text


def test_a_chats_executors_are_its_subagents_on_the_map(client, space, tracker):
    """The orchestrate book is what a desk shows without opening the chat."""
    root = project(space)
    chat = view("chat-1", root.id)
    chat["metadata"][map_api.ORCHESTRATE_EXECUTORS_KEY] = {
        "ctx-old": {
            "label": "Executor · prj-1111-old",
            "bead_id": f"{root.id}-old",
            "context_id": "ctx-old",
            "status": "done",
            "task": "SECRET task text",
            "instructions": "SECRET instructions",
            "init_tools": {"TOOL_TASK": "SECRET init tools"},
        },
        "ctx-new": {
            "label": "Executor · prj-2222-new [grid-op]",
            "context_id": "ctx-new",
            "status": "running",
            "task_bindings": [{"bead_id": f"{root.id}-new", "context_id": "ctx-new"}],
            "init_tools": {"SECRET": "SECRET"},
        },
    }
    space._views = [chat]

    response = client.get(f"/api/projects/{root.id}/map")
    item = response.json()["chats"]["items"][0]

    # Newest first, and each entry names where it works and which task it holds -
    # never the instructions or the tools the executor was given.
    assert item["subagents"] == [
        {
            "context_id": "ctx-new",
            "label": "Executor · prj-2222-new [grid-op]",
            "status": "running",
            "parent_id": None,
            "task_id": f"{root.id}-new",
            "source": "executor",
        },
        {
            "context_id": "ctx-old",
            "label": "Executor · prj-1111-old",
            "status": "done",
            "parent_id": None,
            "task_id": f"{root.id}-old",
            "source": "executor",
        },
    ]
    assert item["active_agents"] == 1
    assert "SECRET" not in response.text


def test_a_traces_agent_steps_are_the_subagents_of_its_chat(client, space, tracker):
    """A chat whose book is gone still shows the sub-agents its trace opened."""
    root = project(space)
    space._views = [view("chat-1", root.id)]
    steps = [
        activity_step("s1", "tool", title="Root action"),
        activity_step(
            "a1", "agent", title="Executor · prj-1", status="running",
            subtitle="SECRET prompt", input_payload={"prompt": "SECRET input"},
        ),
        activity_step("a2", "agent", title="Executor · prj-2", status="done", parent_id="a1"),
        activity_step("s2", "tool", title="A work", status="running", parent_id="a1"),
    ]
    space.messages["chat-1"] = [traced(*steps)]

    response = client.get(f"/api/projects/{root.id}/map")
    item = response.json()["chats"]["items"][0]

    # The turn's own agent is not a sub-agent; the nested one hangs from it.
    assert item["subagents"] == [
        {
            "context_id": "a1",
            "label": "Executor · prj-1",
            "status": "running",
            "parent_id": "root",
            "task_id": None,
            "source": "trace",
        },
        {
            "context_id": "a2",
            "label": "Executor · prj-2",
            "status": "done",
            "parent_id": "a1",
            "task_id": None,
            "source": "trace",
        },
    ]
    assert item["active_agents"] == 1
    # A prompt or a payload of a sub-agent stays in the chat's own detail.
    assert "SECRET" not in response.text


def test_a_chat_that_did_nothing_has_no_step_and_no_subagent(client, space, tracker):
    """An empty chat is drawn empty: no invented desk, no invented work."""
    root = project(space)
    space._views = [view("chat-1", root.id)]

    item = client.get(f"/api/projects/{root.id}/map").json()["chats"]["items"][0]

    assert item["last_step"] is None
    assert item["subagents"] == []
    assert item["active_agents"] == 0


def test_the_detail_hides_reasoning_payloads_and_unsafe_file_refs(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    space.messages["chat-1"] = [traced(
        # Not a step the detail knows: its kind, status and id are allowlisted.
        activity_step("s4", "SECRET-kind", title="Unknown"),
        activity_step("s5", "tool", title="Unknown status", status="victory"),
        activity_step("/absolute/id", "tool", title="Unknown id"),
        activity_step(
            "s1", "reasoning", title="Thinking",
            subtitle="SECRET reasoning subtitle", body="SECRET reasoning body",
            at_ms=10, duration_ms=5,
        ),
        activity_step(
            "s2", "tool", title="Read file", detail="SECRET detail",
            input_payload={"path": "SECRET input"},
            result_payload={"raw_text": "SECRET result"},
            refs=[
                file_ref("project/src/a.py"),
                # The same file named plainly: one chip, not two.
                file_ref("src/a.py"),
                file_ref("/etc/passwd"),
                file_ref("..\\secret.py"),
                file_ref("../outside.py"),
                file_ref("project/.beads/beads.db"),
                file_ref(".git/config"),
                file_ref("user/notes.md"),
                file_ref("C:\\windows\\a.py"),
                file_ref("file:///etc/passwd"),
                {"kind": "url", "label": "example.com", "detail": "https://example.com/SECRET"},
            ],
        ),
        activity_step(
            "s3", "message", title="Narrating",
            subtitle="  I will   read project/src/a.py ",
            body="SECRET message body",
        ),
    )]

    map_response = client.get(f"/api/projects/{root.id}/map")
    assert "activity" not in map_response.json()["chats"]["items"][0]

    response = detail(client, root.id)
    operations = response.json()["operations"]["items"]
    assert [operation["id"] for operation in operations] == ["s1", "s2", "s3"]
    for operation in operations:
        assert set(operation) == {
            "id", "execution_id", "parent_id", "kind", "title", "status",
            "at_ms", "duration_ms", "files", "summary",
        }
        assert operation["execution_id"] == "message:message:0"
        assert operation["parent_id"] is None
    reasoning, tool, message = operations
    # A reasoning subtitle is its own thinking; not even the summary carries it.
    assert (reasoning["kind"], reasoning["summary"]) == ("reasoning", "")
    assert (reasoning["at_ms"], reasoning["duration_ms"]) == (10, 5)
    assert tool["summary"] == ""
    # Only safe project-relative paths survive, normalized and deduplicated.
    assert tool["files"] == ["src/a.py"]
    assert message["summary"] == "I will read project/src/a.py"
    assert "SECRET" not in response.text
    assert "/etc/passwd" not in response.text
    assert "beads.db" not in response.text
    assert "user/notes.md" not in response.text
    assert "outside.py" not in response.text


def test_the_detail_keeps_a_traces_order_four_files_and_one_title(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    steps = [
        activity_step(f"s{index}", title=f"Step {index}", at_ms=index, duration_ms=1)
        for index in range(8)
    ]
    steps[-1]["refs"] = [file_ref(f"project/src/f{index}.py") for index in range(6)]
    steps[-1]["title"] = "x" * 300
    steps[0]["status"] = "running"
    space.messages["chat-1"] = [traced(*steps)]

    # The map reports the chat and none of its eight steps.
    item = client.get(f"/api/projects/{root.id}/map").json()["chats"]["items"][0]
    assert "activity" not in item and "steps" not in item

    operations = detail(client, root.id).json()["operations"]["items"]
    assert [operation["id"] for operation in operations] == [
        f"s{index}" for index in range(8)
    ]
    assert operations[-1]["title"] == "x" * map_api.ACTIVITY_TITLE_LIMIT
    assert operations[-1]["files"] == [f"src/f{index}.py" for index in range(4)]
    assert operations[-1]["at_ms"] == 7 and operations[-1]["duration_ms"] == 1
    # A trace step stays a step: nothing of its 300-character title leaks whole.
    assert "x" * (map_api.ACTIVITY_TITLE_LIMIT + 1) not in json.dumps(operations)


def test_a_messages_summary_is_the_only_public_narration(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    space.messages["chat-1"] = [traced(activity_step(
        "m1", "message", title="Narration", subtitle="word " * 100,
    ))]

    # The map carries no narration at all; the detail carries the one public kind.
    assert "activity" not in client.get(
        f"/api/projects/{root.id}/map"
    ).json()["chats"]["items"][0]
    entry = detail(client, root.id).json()["operations"]["items"][0]

    expected = (" ".join(["word"] * 100))[:map_api.ACTIVITY_SUMMARY_LIMIT]
    assert entry["summary"] == expected
    assert len(entry["summary"]) == map_api.ACTIVITY_SUMMARY_LIMIT


def test_task_links_are_bounded_while_the_total_counts_all(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    plan = {"tasks": [
        {"id": f"{root.id}-t{index:02d}", "turn": index % 2 == 0}
        for index in range(map_api.TASK_LINKS_LIMIT + 10)
    ]}
    space.messages["chat-1"] = [traced(
        {"kind": "plan", "plan": plan},
        *[{"kind": "tool", "title": f"Step {index}"} for index in range(6)],
    )]

    item = client.get(f"/api/projects/{root.id}/map").json()["chats"]["items"][0]

    # The links are bounded; the chat's own steps are not a map field any more.
    assert "steps" not in item and "activity" not in item
    assert len(item["task_links"]) == map_api.TASK_LINKS_LIMIT
    assert item["task_links_total"] == map_api.TASK_LINKS_LIMIT + 10
    # The counts of both relations are exact over the whole plan, not over the
    # links the bound left: every second task of the sixty is a turn link.
    every_second = (map_api.TASK_LINKS_LIMIT + 10) // 2
    assert item["task_link_counts"] == {"turn": every_second, "plan": every_second}
    assert item["task_links"][-1] == {
        "task_id": f"{root.id}-t{map_api.TASK_LINKS_LIMIT - 1:02d}",
        "relation": map_api.PLAN_RELATION,
    }


def test_duplicate_plan_links_count_once_and_keep_the_stronger_relation(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    repeated = f"{root.id}-same"
    space.messages["chat-1"] = [traced(
        {"kind": "plan", "plan": {"tasks": [
            {"id": repeated, "turn": False},
            {"id": repeated, "turn": True},
            {"id": repeated, "turn": False},
        ]}},
    )]

    item = client.get(f"/api/projects/{root.id}/map").json()["chats"]["items"][0]

    assert item["task_links"] == [{"task_id": repeated, "relation": map_api.TURN_RELATION}]
    assert item["task_links_total"] == 1
    assert item["task_link_counts"] == {"turn": 1, "plan": 0}


def test_an_empty_or_a_foreign_plan_is_counted_as_no_link(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id), view("chat-2", root.id)]
    # A chat that left no plan at all, and one whose plan names only tasks of
    # another project (or free-form ids): neither has a link of this project.
    space.messages["chat-2"] = [traced({"kind": "plan", "plan": {"tasks": [
        {"id": "prj-other-1", "turn": True},
        {"id": "prj-other-2", "turn": False},
        {"id": "no-prefix", "turn": True},
        {"id": None, "turn": True},
        {"turn": True},
    ]}})]

    items = client.get(f"/api/projects/{root.id}/map").json()["chats"]["items"]

    assert [item["task_link_counts"] for item in items] == [
        {"turn": 0, "plan": 0},
        {"turn": 0, "plan": 0},
    ]
    assert [item["task_links_total"] for item in items] == [0, 0]


def test_a_chat_whose_history_cannot_be_read_still_has_a_map(tmp_path, tracker):
    space = FakeSpace(tmp_path / "u1")
    root = project(space)
    space._views = [view("chat-1", root.id)]

    def boom(*_args, **_kwargs):
        raise RuntimeError("the history is unreadable")

    space.context_manager = lambda: SimpleNamespace(
        conversation_views=lambda: list(space._views),
        get_context_messages=boom,
    )

    response = TestClient(make_app({"u1": space})).get(f"/api/projects/{root.id}/map")

    assert response.status_code == 200
    item = response.json()["chats"]["items"][0]
    # An unreadable history leaves the chat in the map, with no links and
    # without inventing the steps or the activity the old contract showed.
    assert (item["task_links"], item["task_links_total"]) == ([], 0)
    assert item["task_link_counts"] == {"turn": 0, "plan": 0}
    assert "steps" not in item and "activity" not in item
    assert item["chat_id"] == "chat-1"


def test_files_are_bounded_hidden_entries_excluded(client, space, tracker):
    root = project(space)
    directory = space.space_dir(root.id)
    for index in range(map_api.FILES_LIMIT + 1):
        (directory / f"file-{index:03d}.txt").write_text("x", encoding="utf-8")

    files = client.get(f"/api/projects/{root.id}/map").json()["files"]

    assert files["available"] is True
    assert files["total"] == map_api.FILES_LIMIT + 1
    assert files["truncated"] is True
    assert len(files["items"]) == map_api.FILES_LIMIT


def test_files_are_the_projects_space_without_tool_state(client, space, tracker):
    root = project(space)
    directory = space.space_dir(root.id)
    for name in (".beads", ".git", ".codegraph", ".grid"):
        (directory / name).mkdir(exist_ok=True)
    (directory / "docs").mkdir()
    (directory / "report.md").write_text("done", encoding="utf-8")

    body = client.get(f"/api/projects/{root.id}/map").json()
    files = body["files"]

    assert [item["name"] for item in files["items"]] == ["docs", "report.md"]
    assert [item["kind"] for item in files["items"]] == ["dir", "file"]
    assert files["items"][0]["size"] is None
    # No absolute path anywhere in the answer.
    assert str(directory) not in json.dumps(body)
    assert all(not str(item["path"]).startswith("/") for item in files["items"])


def test_files_come_from_a_chats_space_when_the_projects_own_holds_nothing(
    client, space, tracker, tmp_path
):
    """With chat spaces, the work is in a chat's space: "0 files" would be a lie."""
    root = project(space)
    space._views = [view("chat-1", root.id)]
    chat_space = tmp_path / "chat-spaces" / "space-1"
    chat_space.mkdir(parents=True)
    (chat_space / "report.md").write_text("done", encoding="utf-8")
    (chat_space / ".git").mkdir()
    space.chat_roots = lambda context_id: (
        SimpleNamespace(chat=chat_space, project_id=root.id) if context_id == "chat-1" else None
    )

    files = client.get(f"/api/projects/{root.id}/map").json()["files"]

    assert files["available"] is True
    assert files["source"] == map_api.SOURCE_CHAT
    assert files["note"] == map_api.CHAT_FILES_NOTE
    assert [item["name"] for item in files["items"]] == ["report.md"]
    assert "space-1" not in json.dumps(files)


def test_a_chat_of_another_project_is_no_source_of_files(client, space, tracker):
    """A chat's space is read only for a chat the map listed as this project's."""
    root = project(space)
    space._views = [view("chat-1", root.id)]
    elsewhere = space.layout.project_spaces / "prj-00000000-other"
    elsewhere.mkdir(parents=True)
    (elsewhere / "THEIR SECRET.md").write_text("x", encoding="utf-8")
    space.chat_roots = lambda context_id: SimpleNamespace(
        chat=elsewhere, project_id="prj-00000000-other"
    )

    files = client.get(f"/api/projects/{root.id}/map").json()["files"]

    assert files["source"] == map_api.SOURCE_PROJECT
    assert "THEIR SECRET.md" not in json.dumps(files)


def test_a_one_user_server_reads_the_files_of_its_workspace(tmp_path, tracker):
    """Without per-project spaces the workspace *is* where the project works."""
    space = FakeSpace(tmp_path / "u1", project_spaces=False)
    root = space.project_store.create("One folder")
    workspace = Path(space.workspace_path)
    workspace.mkdir(parents=True)
    (workspace / "notes.md").write_text("hi", encoding="utf-8")
    (workspace / ".grid").mkdir()
    client = TestClient(make_app({"u1": space}))

    files = client.get(f"/api/projects/{root.id}/map").json()["files"]

    assert files["available"] is True
    assert files["source"] == map_api.SOURCE_WORKSPACE
    assert files["note"] == map_api.WORKSPACE_FILES_NOTE
    assert [item["name"] for item in files["items"]] == ["notes.md"]
    # The folder itself is never spelled out.
    assert str(workspace) not in json.dumps(files)


def test_a_one_user_server_reads_the_tracker_of_its_workspace(tmp_path, tracker):
    """A tracker in the workspace is this project's, and the map says where it read."""
    space = FakeSpace(tmp_path / "u1", project_spaces=False)
    root = space.project_store.create("One folder")
    workspace = Path(space.workspace_path)
    make_tracker(workspace, root.id)
    tracker.answer = {"success": True, "data": [issue(f"{root.id}-a")]}
    client = TestClient(make_app({"u1": space}))

    tasks = client.get(f"/api/projects/{root.id}/map").json()["tasks"]

    assert tasks["available"] is True
    assert tasks["source"] == map_api.SOURCE_WORKSPACE
    assert [item["id"] for item in tasks["items"]] == [f"{root.id}-a"]
    assert tracker.calls[0][1] == workspace


def test_the_workspace_tracker_of_another_project_is_still_refused(tmp_path, tracker):
    """Sharing a folder does not share tasks: the prefix check still holds."""
    space = FakeSpace(tmp_path / "u1", project_spaces=False)
    root = space.project_store.create("One folder")
    make_tracker(Path(space.workspace_path), root.id)
    tracker.answer = {"success": True, "data": [issue("prj-00000000-other-a")]}
    client = TestClient(make_app({"u1": space}))

    tasks = client.get(f"/api/projects/{root.id}/map").json()["tasks"]

    assert tasks == map_api._no_tasks(map_api.ReasonCode.FOREIGN_TRACKER)


def test_a_project_without_a_space_answers_no_files(tmp_path, tracker):
    space = FakeSpace(tmp_path / "u1", project_spaces=False)
    root = project(space)
    client = TestClient(make_app({"u1": space}))

    body = client.get(f"/api/projects/{root.id}/map").json()

    assert body["files"]["available"] is False
    assert body["files"]["reason"] and body["files"]["items"] == []
    assert body["files_url"] is None


@pytest.mark.parametrize("kind", [
    "missing-space", "missing", "empty", "beads-only", "space-link", "db-link",
    "tracker-parent",
])
def test_a_project_without_its_own_tracker_reads_nothing(space, client, tracker, tmp_path, kind):
    """No tracker of its own means no tasks - and no read of anyone else's."""
    root = space.project_store.create("No tracker of its own")
    directory = space.layout.project_spaces / root.id
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    make_tracker(foreign, root.id)
    if kind != "missing-space":
        directory.mkdir(parents=True)
    if kind == "space-link":
        directory.rmdir()
        directory.symlink_to(foreign, target_is_directory=True)
    elif kind == "beads-only":
        # Another tool's state beside the project is not this project's tracker.
        (directory / ".beads").mkdir()
        (directory / ".beads" / "beads.db").touch()
    elif kind == "db-link":
        make_tracker(directory, root.id)
        database = tracker_store.db_path(directory)
        database.unlink()
        database.symlink_to(tracker_store.db_path(foreign))
    elif kind == "tracker-parent":
        # The tracker walks up to the nearest database; the map must not.
        make_tracker(directory.parent, root.id)
        created = asyncio.run(
            beads_tools.run_tracker(["create", "THE SPACE'S OWN TASK"], cwd=str(directory.parent))
        )
        assert created["success"], created

    body = client.get(f"/api/projects/{root.id}/map").json()

    assert body["tasks"] == map_api._no_tasks(map_api.ReasonCode.NO_TRACKER)
    assert "THE SPACE'S OWN TASK" not in json.dumps(body)
    assert tracker.calls == [], "a project without its own tracker must read nothing"
    if kind == "missing-space":
        assert not directory.exists(), "GET must not create a space"


def test_a_tracker_of_a_space_directory_is_not_read_by_its_project(space, client, tracker):
    """The user's own tracker holds tasks; a project without one shows none of them."""
    directory = space.layout.project_spaces
    directory.mkdir(parents=True, exist_ok=True)
    make_tracker(directory, "prj-space")
    created = asyncio.run(beads_tools.run_tracker(["create", "NOT THIS PROJECT'S"], cwd=str(directory)))
    assert created["success"], created
    root = project(space)  # a real tracker of its own, and the stub answers for it
    tracker.answer = {"success": True, "data": [issue(f"{root.id}-a")]}

    body = TestClient(make_app({"u1": space})).get(f"/api/projects/{root.id}/map").json()

    assert [item["id"] for item in body["tasks"]["items"]] == [f"{root.id}-a"]
    assert "NOT THIS PROJECT'S" not in json.dumps(body)


def test_foreign_or_mixed_ids_are_not_exposed(client, space, tracker):
    root = project(space)
    for issues in ([issue("foreign-secret")], [issue(f"{root.id}-own"), issue("foreign-secret")]):
        tracker.answer = {"success": True, "data": issues}
        tasks = client.get(f"/api/projects/{root.id}/map").json()["tasks"]
        assert tasks == map_api._no_tasks(map_api.ReasonCode.FOREIGN_TRACKER)


def test_tracker_lstat_failure_is_closed(space, monkeypatch):
    root = project(space)
    def denied(path):
        raise PermissionError("unreadable")
    monkeypatch.setattr(map_api.os, "lstat", denied)
    assert map_api._own_tracker(space.layout.project_spaces / root.id) is None


def test_a_real_tracker_is_read_and_the_project_is_left_alone(tmp_path):
    """The built-in tracker, read for real: its tasks, and nothing added to the space."""
    space = FakeSpace(tmp_path / "u1")
    root = space.project_store.create("Real")
    directory = space.layout.project_spaces / root.id
    make_tracker(directory, root.id)
    created = asyncio.run(
        beads_tools.run_tracker(["create", "ONLY THIS TASK", "--json"], cwd=str(directory))
    )
    assert created["success"], created
    before = set(state(directory))

    body = TestClient(make_app({"u1": space})).get(f"/api/projects/{root.id}/map").json()

    assert body["tasks"]["available"] is True, body["tasks"]
    assert [item["title"] for item in body["tasks"]["items"]] == ["ONLY THIS TASK"]
    assert [item["id"] for item in body["tasks"]["items"]] == [created["data"]["id"]]
    assert set(state(directory)) == before, "the map added nothing to the project"


# -- the tracker's own failures --------------------------------------------------


def test_a_refusal_is_the_trackers_own_words(client, space, tracker):
    """A refusal is repeated, not classified: no diagnosis code, no fixed sentence."""
    root = project(space)
    tracker.answer = {"success": False, "error": "the tracker refused: no command given"}

    response = client.get(f"/api/projects/{root.id}/map")

    assert response.status_code == 200
    assert response.json()["tasks"] == map_api._no_tasks(
        map_api.ReasonCode.TRACKER_REFUSED, "the tracker refused: no command given"
    )


def test_a_refusal_never_carries_a_path_of_this_server(client, space, tracker):
    """The tracker's words are the project's, but never where the server keeps it."""
    root = project(space)
    tracker.answer = {
        "success": False,
        "error": "cannot open /srv/private/space/.grid/tracker/tracker.sqlite3",
    }

    body = client.get(f"/api/projects/{root.id}/map").json()

    tasks = body["tasks"]
    assert tasks["available"] is False
    assert tasks["reason_code"] == map_api.ReasonCode.TRACKER_REFUSED.value
    assert tasks["reason"] == "cannot open ..."
    for leak in ("/srv", "private", "sqlite3"):
        assert leak not in json.dumps(body)


def test_a_tracker_that_answers_nothing_is_not_called_a_refusal(client, space, tracker):
    """Silence is a lost answer, not a refusal: the map does not guess."""
    root = project(space)
    tracker.answer = {"success": False, "error": "", "output": ""}

    tasks = client.get(f"/api/projects/{root.id}/map").json()["tasks"]

    assert tasks == map_api._no_tasks(map_api.ReasonCode.INVALID_ANSWER)


def test_a_task_list_that_is_not_a_list_is_not_shown(client, space, tracker):
    root = project(space)
    tracker.answer = {"success": True, "data": {"not": "a list"}}

    tasks = client.get(f"/api/projects/{root.id}/map").json()["tasks"]

    assert tasks == map_api._no_tasks(map_api.ReasonCode.INVALID_ANSWER)


def test_a_refusal_is_logged_with_the_trackers_words(client, space, tracker, caplog):
    root = project(space)
    tracker.answer = {"success": False, "error": "the tracker refused: no command given"}

    with caplog.at_level(logging.WARNING, logger="web_chat.map_api"):
        client.get(f"/api/projects/{root.id}/map")

    logged = [record.getMessage() for record in caplog.records]
    assert any("refused" in line and "no command given" in line for line in logged)


def test_a_tracker_that_does_not_answer_in_time(monkeypatch, client, space):
    root = project(space)

    async def slow(args, cwd=None):
        await asyncio.sleep(5)
        return {"success": True, "data": []}

    monkeypatch.setattr(map_api, "run_tracker", slow)
    monkeypatch.setattr(map_api, "TRACKER_TIMEOUT_SECONDS", 0.01)

    tasks = client.get(f"/api/projects/{root.id}/map").json()["tasks"]

    assert tasks == map_api._no_tasks(map_api.ReasonCode.TIMEOUT)


# -- revalidation ----------------------------------------------------------------


def test_the_etag_revalidates_the_map(client, space):
    root = project(space)
    first = client.get(f"/api/projects/{root.id}/map")
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert first.headers["cache-control"] == "private, no-cache"

    again = client.get(f"/api/projects/{root.id}/map")
    assert again.headers["etag"] == etag

    cached = client.get(f"/api/projects/{root.id}/map", headers={"If-None-Match": etag})
    assert cached.status_code == 304
    assert cached.content == b""
    # A weak tag matches too.
    weak = client.get(f"/api/projects/{root.id}/map", headers={"If-None-Match": f"W/{etag}"})
    assert weak.status_code == 304
    # Another project's map is another body.
    other = project(space, "Other")
    assert client.get(f"/api/projects/{other.id}/map", headers={"If-None-Match": etag}).status_code == 200


# -- the page --------------------------------------------------------------------


def test_the_grid_page_serves_its_shell(tmp_path, monkeypatch, space):
    from web_chat import server as server_module
    from tests.test_web_ui_routes import _server

    shell = tmp_path / "grid.html"
    shell.write_text("<!doctype html><title>GRID</title>", encoding="utf-8")
    monkeypatch.setattr(server_module, "GRID_HTML", shell)

    page = TestClient(_server().app).get("/map")

    assert page.status_code == 200
    assert "GRID" in page.text
    assert page.headers["cache-control"] == "no-store"


def test_the_grid_page_says_so_when_its_file_is_missing(tmp_path, monkeypatch, space):
    from web_chat import server as server_module
    from tests.test_web_ui_routes import _server

    monkeypatch.setattr(server_module, "GRID_HTML", tmp_path / "not-written-yet.html")

    page = TestClient(_server().app).get("/map")

    assert page.status_code == 503
    assert "not-written-yet.html" in page.text


# -- typed reasons ---------------------------------------------------------------


def test_map_identifies_the_commit_the_server_loaded(space):
    root = project(space)
    build = {"version": "1.2.3", "commit": "abcdef0123456789", "source": "git",
             "commit_full": "abcdef0123456789"}

    body = TestClient(make_app({"u1": space}, build=lambda: build)).get(
        f"/api/projects/{root.id}/map"
    ).json()

    assert body["server"] == {
        "version": "1.2.3", "commit": "abcdef0", "source": "git",
        "reason_code": None, "reason": None,
    }
    assert "commit_full" not in json.dumps(body)


def test_map_names_unknown_or_untrusted_commit_without_leaking_it(space):
    root = project(space)
    build = {"version": "1.2.3", "commit": "../private/path", "source": "env"}

    body = TestClient(make_app({"u1": space}, build=lambda: build)).get(
        f"/api/projects/{root.id}/map"
    ).json()

    assert body["server"]["commit"] is None
    assert body["server"]["reason_code"] == map_api.BUILD_UNKNOWN
    assert body["server"]["reason"] == map_api.BUILD_UNKNOWN_TEXT
    assert "private" not in json.dumps(body)


def test_each_unavailable_section_carries_the_code_of_its_sentence(tmp_path, tracker):
    """A client branches on ``reason_code``; the sentence is only for a person."""
    space = FakeSpace(tmp_path / "u1", project_spaces=False)
    root = space.project_store.create("No space")

    body = TestClient(make_app({"u1": space})).get(f"/api/projects/{root.id}/map").json()

    for section in ("tasks", "files"):
        assert body[section]["available"] is False
        assert body[section]["reason_code"] == map_api.ReasonCode.NO_SPACE.value
        assert body[section]["reason"] == map_api.REASON_TEXT[map_api.ReasonCode.NO_SPACE]
    # An available section says so with a null code, never with an absent key.
    assert body["chats"]["available"] is True
    assert body["chats"]["reason_code"] is None


def test_chats_that_cannot_be_listed_name_their_code(tmp_path, tracker):
    space = FakeSpace(tmp_path / "u1")
    space.context_manager = None
    root = project(space)

    chats = TestClient(make_app({"u1": space})).get(
        f"/api/projects/{root.id}/map"
    ).json()["chats"]

    assert chats["available"] is False
    assert chats["reason_code"] == map_api.ReasonCode.NO_CHATS.value
    assert chats["reason"] == map_api.REASON_TEXT[map_api.ReasonCode.NO_CHATS]
    assert chats["items"] == [] and chats["total"] == 0
    assert "processes" not in chats


def test_files_that_are_not_a_folder_name_their_code(tmp_path, tracker):
    space = FakeSpace(tmp_path / "u1")
    root = space.project_store.create("Not a folder")
    space.layout.project_spaces.mkdir(parents=True, exist_ok=True)
    (space.layout.project_spaces / root.id).write_text("not a directory", encoding="utf-8")

    files = TestClient(make_app({"u1": space})).get(f"/api/projects/{root.id}/map").json()["files"]

    assert files["available"] is False
    assert files["reason_code"] == map_api.ReasonCode.NOT_A_FOLDER.value
    assert files["reason"] == map_api.REASON_TEXT[map_api.ReasonCode.NOT_A_FOLDER]


# -- end to end: the server's own app, a real tracker ----------------------------


def _real_tracker(directory: Path, project_id: str, tasks: list[str]) -> list[dict]:
    """A real tracker of *directory* with *tasks*, the second depending on the first."""
    make_tracker(directory, project_id)
    created = []
    for title in tasks:
        answer = asyncio.run(
            beads_tools.run_tracker(["create", title, "--json"], cwd=str(directory))
        )
        assert answer["success"], answer
        created.append(answer["data"])
    if len(created) > 1:
        answer = asyncio.run(beads_tools.run_tracker(
            ["dep", "add", created[1]["id"], created[0]["id"]], cwd=str(directory)
        ))
        assert answer["success"], answer
    return created


def test_the_map_reads_a_real_tracker_through_the_servers_own_app(tmp_path):
    """A tracker, two tasks and a dependency, read by the app the server builds."""
    from tests.test_web_ui_routes import _DummySpace, _server

    root = tmp_path / "server"
    store = ProjectStore(root / "projects.json")
    record = store.create("End to end")
    space = _DummySpace()
    space.project_store = store
    space.project_exists = store.exists
    space.chat_spaces = True
    space.layout = SimpleNamespace(project_spaces=root / "spaces")
    space.context_manager = lambda: FakeManager([view("chat-e2e", record.id, title="Map chat")])
    space.awaiting_approval = lambda: {}

    directory = root / "spaces" / record.id
    created = _real_tracker(directory, record.id, ["First task", "Second task"])
    (directory / "notes.md").write_text("a file of the project", encoding="utf-8")
    before = set(state(directory))

    response = TestClient(_server(space).app).get(f"/api/projects/{record.id}/map")

    assert response.status_code == 200
    body = response.json()
    tasks = body["tasks"]
    assert tasks["available"] is True, tasks
    assert tasks["reason"] is None and tasks["reason_code"] is None
    assert sorted(item["id"] for item in tasks["items"]) == sorted(task["id"] for task in created)
    # The map's own rule: oldest first, ties by id.
    order = [(item["created_at"] or "", item["id"]) for item in tasks["items"]]
    assert order == sorted(order), "the map must keep tasks oldest first, ties by id"
    dependent = next(item for item in tasks["items"] if item["id"] == created[1]["id"])
    assert dependent["depends_on"] == [created[0]["id"]]
    assert [item["name"] for item in body["files"]["items"]] == ["notes.md"]
    assert [item["chat_id"] for item in body["chats"]["items"]] == ["chat-e2e"]
    # Reading the tracker added nothing to the project.
    assert set(state(directory)) == before, "the map added something to the project it read"


# -- a chat's lazy detail --------------------------------------------------------

#: A payload that lives only in metadata, a trace body or a run's own preview.
SECRET = "SECRET-payload-that-never-leaves"


def step(step_id, kind, title, *, status="done", parent_id=None, at_ms=1000,
         duration_ms=5, refs=None, body=SECRET, subtitle=""):
    """One stored trace step, with the raw parts the detail must never pass on."""
    return {
        "id": step_id,
        "kind": kind,
        "title": title,
        "status": status,
        "subtitle": subtitle,
        "body": body,
        "refs": refs or [],
        "at_ms": at_ms,
        "duration_ms": duration_ms,
        "parent_id": parent_id,
    }


def stored(role, preview, *, message_id=None, timestamp="2026-01-01T00:00:00Z",
           kind=None, turn_id=None, trace=None, has_image=False):
    """One message as ``get_context_messages`` answers it (metadata included)."""
    metadata = {}
    if message_id is not None:
        metadata["message_id"] = message_id
    if kind is not None:
        metadata["kind"] = kind
    if turn_id is not None:
        metadata["turn_id"] = turn_id
    if trace is not None:
        metadata["trace"] = trace
    return {
        "role": role,
        "timestamp": timestamp,
        "metadata": metadata,
        "preview": preview,
        "has_image": has_image,
    }


def run(agent, start, end, *, turn_id=None, error=None, context_id="chat-1"):
    """One run as ``get_context_executions`` answers it (previews included)."""
    return {
        "agent_name": agent,
        "start_time": start,
        "end_time": end,
        "context_id": context_id,
        "error": error,
        "input_preview": SECRET,
        "output_preview": SECRET,
        "input_length": len(SECRET),
        "output_length": len(SECRET),
        "has_error": bool(error),
        **({"turn_id": turn_id} if turn_id is not None else {}),
    }


def detail(client, project_id, chat_id="chat-1", **kwargs):
    return client.get(f"/api/projects/{project_id}/map/chats/{chat_id}", **kwargs)


def test_the_chat_detail_is_the_safe_hierarchy_of_one_chat(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id, title="First chat")]
    trace = [
        step("s-msg", "message", "Answer", subtitle="I will look at the tests."),
        step("s-tool", "tool", "Read a file",
             refs=[{"kind": "file", "label": "src/a.py", "detail": "src/a.py"}]),
        step("s-agent", "agent", "Delegate the check", at_ms=2000),
        step("s-child", "tool", "Run the tests", parent_id="s-agent", at_ms=2100),
    ]
    space.messages["chat-1"] = [
        stored("user", "Please check the tests", message_id="m-user"),
        stored("assistant", "Done", message_id="m-assistant", kind="agent_response",
               turn_id="t-1", trace=trace),
    ]
    space.executions["chat-1"] = [run("dev", 100.0, 101.5, turn_id="t-1")]

    body = detail(client, root.id).json()

    assert body["chat"] == {
        "id": "chat-1", "title": "First chat", "href": "/?conversation=chat-1",
    }
    assert [m["role"] for m in body["messages"]["items"]] == ["user", "assistant"]
    assistant = body["messages"]["items"][1]
    assert assistant["id"] == "m-assistant"
    assert assistant["turn_id"] == "t-1"
    assert assistant["kind"] == "agent_response"
    assert assistant["has_image"] is False
    assert len(assistant["preview"]) <= 180
    assert body["messages"]["total"] == 2
    assert body["messages"]["truncated"] is False

    assert body["executions"]["items"] == [{
        "id": "turn:t-1", "turn_id": "t-1",
        # The execution's own conversation, kept with the run so the office can
        # bind a run to the chat it belongs to.
        "context_id": "chat-1",
        "agent": "dev", "status": "done",
        "start_time": 100.0, "end_time": 101.5, "duration_ms": 1500, "error": False,
    }]
    assert body["executions"]["total"] == 1

    ops = {op["id"]: op for op in body["operations"]["items"]}
    assert list(ops) == ["s-msg", "s-tool", "s-agent", "s-child"]
    assert ops["s-agent"]["kind"] == "agent"
    assert ops["s-child"]["parent_id"] == "s-agent"
    assert ops["s-tool"]["parent_id"] is None
    assert ops["s-tool"]["files"] == ["src/a.py"]
    assert ops["s-msg"]["summary"] == "I will look at the tests."
    assert {op["execution_id"] for op in ops.values()} == {"turn:t-1"}
    assert body["operations"]["total"] == 4
    assert body["operations"]["truncated"] is False


def test_the_detail_never_carries_a_payload_or_raw_metadata(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    trace = [
        step("s-tool", "tool", "Read", subtitle=SECRET, body=SECRET, refs=[
            {"kind": "file", "label": "/etc/passwd", "detail": "/etc/passwd"},
            {"kind": "file", "label": "user/notes.md", "detail": "user/notes.md"},
            {"kind": "file", "label": "src/ok.py", "detail": "src/ok.py"},
        ]),
    ]
    space.messages["chat-1"] = [stored(
        "assistant", "Read it", message_id="m-a", turn_id="t-1", kind="agent_response",
        trace=trace,
    )]
    space.executions["chat-1"] = [run("dev", 1.0, 2.0, turn_id="t-1", error=SECRET)]

    response = detail(client, root.id)

    assert response.status_code == 200
    assert SECRET not in response.text
    body = response.json()
    assert "metadata" not in body
    operation = body["operations"]["items"][0]
    assert operation["files"] == ["src/ok.py"]  # no absolute or foreign ref survives
    assert operation["summary"] == ""  # a tool step's subtitle is never narration
    assert body["executions"]["items"][0]["error"] is True
    assert "prompt" not in response.text and "token" not in response.text


def test_a_legacy_message_owns_its_own_operations(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    space.messages["chat-1"] = [
        stored("assistant", "old answer", message_id="m-old",
               trace=[step("legacy-0", "tool", "Old step")]),
    ]
    space.executions["chat-1"] = [run("dev", 5.0, 6.0)]  # stored before turn ids

    body = detail(client, root.id).json()

    run_ids = [item["id"] for item in body["executions"]["items"]]
    assert run_ids == ["legacy:chat-1:0:5", "message:m-old"]
    assert body["executions"]["items"][0]["turn_id"] is None
    assert body["executions"]["items"][1]["turn_id"] is None
    # No run is guessed from the neighbour: the message owns its own trace.
    assert body["operations"]["items"][0]["execution_id"] == "message:m-old"


def test_a_message_without_a_stored_id_gets_a_stable_position(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    space.messages["chat-1"] = [stored("system", "the rules", timestamp="")]

    body = detail(client, root.id).json()

    assert body["messages"]["items"][0]["id"] == "message:0"
    assert body["messages"]["items"][0]["time"] is None
    assert body["messages"]["items"][0]["kind"] is None


def test_the_detail_bounds_each_section_and_says_so(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    space.messages["chat-1"] = [
        stored("user" if index % 2 == 0 else "assistant", f"message {index}",
               message_id=f"m-{index}")
        for index in range(40)
    ]
    space.executions["chat-1"] = [
        run("dev", float(index), float(index) + 0.5, turn_id=f"t-{index}")
        for index in range(35)
    ]
    space.messages["chat-1"].append(stored(
        "assistant", "big", message_id="m-big", turn_id="t-big",
        trace=[step(f"s-{index}", "tool", f"Step {index}") for index in range(120)],
    ))
    space.executions["chat-1"].append(run("dev", 100.0, 101.0, turn_id="t-big"))

    body = detail(client, root.id).json()

    assert len(body["messages"]["items"]) == 30
    assert body["messages"]["total"] == 41 and body["messages"]["truncated"] is True
    assert len(body["executions"]["items"]) == 30
    assert body["executions"]["total"] == 36 and body["executions"]["truncated"] is True
    assert len(body["operations"]["items"]) == 100
    assert body["operations"]["total"] == 120 and body["operations"]["truncated"] is True
    # Every shown operation still names a run the answer holds.
    shown_runs = {item["id"] for item in body["executions"]["items"]}
    assert {op["execution_id"] for op in body["operations"]["items"]} <= shown_runs


def test_unknown_roles_kinds_and_parents_degrade(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    trace = [
        step("s-orphan", "tool", "Orphan", parent_id="not-in-this-trace"),
        {"id": "s-unknown", "kind": "mystery", "title": "Nope", "status": "done"},
        step("s-self", "tool", "Self", parent_id="s-self"),
        {"id": "s-no-title", "kind": "tool", "title": "", "status": "done"},
        {"id": "../bad id", "kind": "tool", "title": "Bad", "status": "done"},
    ]
    space.messages["chat-1"] = [
        stored("tool", SECRET, message_id="m-unknown-role"),
        stored("moderator", "moderation", message_id="m-odd"),
        stored("assistant", "answer", message_id="m-a", turn_id="t-1", trace=trace),
    ]
    space.executions["chat-1"] = [run("dev", 1.0, 2.0, turn_id="t-1")]

    response = detail(client, root.id)
    body = response.json()

    roles = [item["role"] for item in body["messages"]["items"]]
    assert roles == ["other", "other", "assistant"]
    for item in body["messages"]["items"][:2]:
        assert item["preview"] == "" and item["kind"] is None and item["has_image"] is False
    assert SECRET not in response.text

    ops = {op["id"]: op for op in body["operations"]["items"]}
    assert set(ops) == {"s-orphan", "s-self"}
    assert ops["s-orphan"]["parent_id"] is None
    assert ops["s-self"]["parent_id"] is None


def test_an_agent_step_nests_its_children_only_when_it_is_shown(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    trace = [
        step(f"s-{index}", "tool", f"Step {index}") for index in range(99)
    ] + [
        step("s-agent", "agent", "Delegate", at_ms=5000),
        step("s-child", "tool", "Child", parent_id="s-agent", at_ms=5001),
    ]
    space.messages["chat-1"] = [
        stored("assistant", "answer", message_id="m-a", turn_id="t-1", trace=trace),
    ]
    space.executions["chat-1"] = [run("dev", 1.0, 2.0, turn_id="t-1")]

    body = detail(client, root.id).json()

    ops = {op["id"]: op for op in body["operations"]["items"]}
    assert body["operations"]["total"] == 101 and body["operations"]["truncated"] is True
    assert "s-0" not in ops  # the oldest step fell outside the cap
    assert ops["s-1"]["id"] == "s-1"
    assert ops["s-child"]["parent_id"] == "s-agent"


def test_the_detail_answers_404_for_a_foreign_or_unknown_chat(client, space, tracker):
    root = project(space)
    space._views = [
        view("chat-own", root.id),
        view("chat-elsewhere", "prj-00000000-other"),
    ]
    space.messages["chat-elsewhere"] = [stored("user", "theirs", message_id="m-x")]

    for chat_id in ("chat-elsewhere", "chat-unknown"):
        response = detail(client, root.id, chat_id)
        assert response.status_code == 404
        assert response.json() == {"detail": "Chat not found"}


def test_another_users_chat_is_not_found(tmp_path, tracker, space):
    theirs = FakeSpace(tmp_path / "u2")
    their_project = project(theirs, "Theirs")
    theirs._views = [view("chat-theirs", their_project.id)]
    theirs.messages["chat-theirs"] = [stored("user", "theirs", message_id="m-t")]
    theirs.executions["chat-theirs"] = [run("dev", 1.0, 2.0)]
    client = TestClient(make_app({"u1": space, "u2": theirs}))
    mine = project(space, "Mine")

    # The chat id is real, but under my space and my project it does not exist.
    assert detail(client, mine.id, "chat-theirs", headers={"x-user": "u1"}).status_code == 404
    assert detail(
        client, their_project.id, "chat-theirs", headers={"x-user": "u1"}
    ).status_code == 404  # their project id is not in my store
    assert detail(
        client, their_project.id, "chat-theirs", headers={"x-user": "u2"}
    ).status_code == 200


def test_the_detail_requires_an_identified_user(client, space):
    root = project(space)
    response = detail(client, root.id, headers={"x-user": "stranger"})
    assert response.status_code == 401


def test_the_detail_revalidates_with_its_etag(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    space.messages["chat-1"] = [stored("user", "hello", message_id="m-u")]

    first = detail(client, root.id)
    etag = first.headers["etag"]
    assert etag
    again = detail(client, root.id, headers={"If-None-Match": etag})
    assert again.status_code == 304


def test_the_lightweight_map_is_unchanged_by_the_detail(client, space, tracker):
    root = project(space)
    space._views = [view("chat-1", root.id)]
    space.messages["chat-1"] = [stored("assistant", "answer", message_id="m-a", turn_id="t-1",
                                       trace=[step("s-1", "tool", "One")])]
    space.executions["chat-1"] = [run("dev", 1.0, 2.0, turn_id="t-1")]

    body = client.get(f"/api/projects/{root.id}/map").json()
    item = body["chats"]["items"][0]

    # The map lists a chat's summary only: the newest public step of its work,
    # never its transcript and never the whole trace.
    assert [entry["chat_id"] for entry in body["chats"]["items"]] == ["chat-1"]
    assert set(item) == {
        "chat_id", "title", "updated_at", "active", "awaiting_approval",
        "task_links", "task_links_total", "task_link_counts",
        "last_step", "subagents", "active_agents",
    }
    assert "messages" not in item and "executions" not in item and "activity" not in item
    assert item["last_step"]["id"] == "s-1" and item["last_step"]["title"] == "One"
    # One step is not the trace: the detail's items and payloads stay there.
    assert "input_preview" not in json.dumps(body)
    assert item["subagents"] == [] and item["active_agents"] == 0

    # The detail is a second read: it carries what the map left out, and it
    # leaves the lightweight answer exactly as it was.
    detail_body = detail(client, root.id).json()
    assert [message["id"] for message in detail_body["messages"]["items"]] == ["m-a"]
    assert [operation["id"] for operation in detail_body["operations"]["items"]] == ["s-1"]
    assert client.get(f"/api/projects/{root.id}/map").json() == body
