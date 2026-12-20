"""The projects API: continues that carry context, and the projects' plan.

The routes mount on the real :class:`WebChatServer` over a dummy space that
lends a real ``ContextManager`` and a real ``ProjectStore`` (see the projects
section of ``test_web_chat_session``); the tracker is mocked, so no bd runs.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

SAME_SITE = {"Origin": "http://testserver"}

#: A plan snapshot as a turn's trace leaves it: one open task.
PLAN = {
    "tasks": [
        {"id": "grid-a1", "key": "a1", "title": "Do it", "status": "open", "depends_on": []},
    ],
    "counts": {"ready": 1, "waiting": 0, "in_progress": 0, "blocked": 0, "closed": 0},
    "total": 1,
}

#: A bd issue as ``list --json`` prints it.
ISSUE = {
    "id": "grid-a1",
    "title": "Do it",
    "status": "closed",
    "description": "",
    "acceptance_criteria": "",
    "notes": "",
    "priority": 2,
    "issue_type": "task",
    "dependencies": [],
    "close_reason": "done",
}


def _plan_message(text: str = "planned") -> dict:
    return {"metadata": {"trace": [{"kind": "plan", "plan": PLAN}]}}


@pytest.fixture
def space(tmp_path):
    """A dummy space with a real ContextManager and a real ProjectStore."""
    from core.context import ContextManager

    from tests.test_web_ui_routes import _DummySpace
    from web_chat.projects import ProjectStore

    dummy = _DummySpace()
    manager = ContextManager(persist_path=str(tmp_path / "conversations.json"))
    dummy._context_manager = manager
    dummy.conversations_path = tmp_path / "conversations.json"
    store = ProjectStore(tmp_path / "projects.json")
    dummy.project_store = store
    dummy.project_exists = store.exists

    def update(context_id, **updates):
        manager.update_context_metadata(context_id, {k: v for k, v in updates.items() if v is not None})

    def by_project():
        grouped = {}
        for view in manager.conversation_views():
            project_id = (view.get("metadata") or {}).get("project_id") or None
            grouped.setdefault(project_id, []).append(view["id"])
        return grouped

    dummy.update_conversation_metadata = update
    dummy.conversations_by_project = by_project
    return dummy


@pytest.fixture
def client(space):
    from fastapi.testclient import TestClient

    from tests.test_web_ui_routes import _server

    return TestClient(_server(space).app, headers=SAME_SITE)


def _messages(space, context_id):
    return space.context_manager().conversation_view(context_id)["messages"]


def _seeds(space, context_id):
    return [m for m in _messages(space, context_id) if (m.metadata or {}).get("type") == "context_seed"]


# -- the CRUD routes ---------------------------------------------------------------


def test_projects_are_created_listed_patched_and_deleted(client):
    project = client.post("/api/projects", json={"title": "Grid", "description": "the app"}).json()
    assert project["title"] == "Grid" and project["id"].startswith("prj-")
    child = client.post("/api/projects", json={"title": "Chats", "parent_id": project["id"]}).json()

    assert client.get("/api/projects").json()["projects"][0]["id"] == project["id"]
    patched = client.patch(f"/api/projects/{project['id']}", json={"notes": "shared notes"})
    assert patched.status_code == 200 and patched.json()["notes"] == "shared notes"
    assert client.patch("/api/projects/prj-ghost", json={"title": "x"}).status_code == 404

    deleted = client.delete(f"/api/projects/{project['id']}").json()
    assert deleted["ok"] is True and deleted["moved_projects"] == 1
    assert [item["id"] for item in client.get("/api/projects").json()["projects"]] == [child["id"]]
    assert client.delete("/api/projects/prj-ghost").status_code == 404


def test_a_chat_moves_to_a_project_and_is_detached(client):
    first = client.post("/api/projects", json={"title": "one"}).json()
    second = client.post("/api/projects", json={"title": "two"}).json()
    context_id = client.post("/api/chat/conversations", json={"project_id": first["id"]}).json()["id"]

    moved = client.put(f"/api/chat/conversations/{context_id}/project", json={"project_id": second["id"]})
    assert moved.status_code == 200 and moved.json()["project_id"] == second["id"]
    assert client.put(f"/api/chat/conversations/{context_id}/project", json={"project_id": None}).json()["project_id"] is None
    assert client.put("/api/chat/conversations/ctx-ghost/project", json={"project_id": first["id"]}).status_code == 404


# -- seeding ----------------------------------------------------------------------


def test_a_new_chat_is_not_seeded_with_its_projects_notes(client, space):
    """Creating a chat in a project leaves it empty: the notes are not pushed in."""
    project = client.post("/api/projects", json={"title": "Grid"}).json()
    client.patch(f"/api/projects/{project['id']}", json={"notes": "Always run the tests."})

    context_id = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    assert _messages(space, context_id) == []


def test_a_changed_note_is_not_pushed_into_a_chat_that_already_exists(client, space):
    project = client.post("/api/projects", json={"title": "Grid"}).json()
    context_id = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]

    client.patch(f"/api/projects/{project['id']}", json={"notes": "Always run the tests."})
    assert _messages(space, context_id) == []


def test_continue_inherits_the_project_and_seeds_the_plan(client, space):
    project = client.post("/api/projects", json={"title": "Grid"}).json()
    source = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    manager = space.context_manager()
    manager.update_context_metadata(source, {"title": "Planning"})
    manager.append_message_to(source, "assistant", "Here is the plan.", **_plan_message())

    continued = client.post(f"/api/chat/conversations/{source}/continue", json={"strategy": "plan"})
    assert continued.status_code == 201
    body = continued.json()
    assert body["project_id"] == project["id"] and body["continued_from"] == source
    metadata = manager.get_context_metadata(body["id"])
    assert metadata["project_id"] == project["id"] and metadata["continued_from"] == source

    seeds = _seeds(space, body["id"])
    assert len(seeds) == 1 and seeds[0].role == "user"
    assert "Do it" in seeds[0].content and "Planning" in seeds[0].content
    assert "Here is the plan." in seeds[0].content
    assert seeds[0].metadata["type"] == "context_seed" and seeds[0].metadata["source_id"] == source


def test_continue_tail_seeds_the_recent_messages(client, space):
    source = client.post("/api/chat/conversations", json={}).json()["id"]
    manager = space.context_manager()
    manager.update_context_metadata(source, {"title": "Chat"})
    manager.append_message_to(source, "user", "first question")
    manager.append_message_to(source, "assistant", "first answer")
    manager.append_message_to(source, "user", "second question")

    new_id = client.post(f"/api/chat/conversations/{source}/continue", json={"strategy": "tail"}).json()["id"]
    assert new_id != source
    # No project on the source: the continuation inherits none.
    assert space.context_manager().get_context_metadata(new_id).get("project_id") is None
    seed = _seeds(space, new_id)[0].content
    assert "second question" in seed and "first answer" in seed


def test_continue_tail_leaves_a_legacy_project_seed_behind(client, space):
    """An old auto-seed is not copied into the continued chat as ordinary text."""
    manager = space.context_manager()
    source = client.post("/api/chat/conversations", json={}).json()["id"]
    manager.append_message_to(
        source,
        "user",
        "Project context: Launch\n\nShip on Monday",
        {"type": "context_seed", "source_id": "project:prj-1", "source_title": "Launch"},
    )
    manager.append_message_to(source, "user", "a real question")
    manager.append_message_to(source, "assistant", "a real answer")

    new_id = client.post(f"/api/chat/conversations/{source}/continue", json={"strategy": "tail"}).json()["id"]
    seed = _seeds(space, new_id)[0].content
    assert "a real question" in seed and "a real answer" in seed
    assert "Ship on Monday" not in seed


def test_continue_defaults_to_the_plan_strategy(client, space):
    source = client.post("/api/chat/conversations", json={}).json()["id"]
    space.context_manager().append_message_to(source, "user", "hi", {"type": "user_input"})
    body = client.post(f"/api/chat/conversations/{source}/continue", json={}).json()
    assert body["strategy"] == "plan"


def test_continue_on_an_unknown_chat_is_404(client):
    assert client.post("/api/chat/conversations/ctx-ghost/continue", json={}).status_code == 404


# -- the plan ---------------------------------------------------------------------


def test_the_projects_plan_merges_the_chats_tasks_and_prioritises_bd(client, space):
    project = client.post("/api/projects", json={"title": "Grid"}).json()
    first = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    second = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    manager = space.context_manager()
    manager.update_context_metadata(first, {"title": "One"})
    manager.update_context_metadata(second, {"title": "Two"})
    manager.append_message_to(first, "assistant", "planned", **_plan_message())
    manager.append_message_to(second, "assistant", "planned again", **_plan_message())

    with patch("web_chat.projects_api._bd_for", new=AsyncMock(return_value={"success": True, "data": [ISSUE]})):
        plan = client.get(f"/api/projects/{project['id']}/plan").json()

    assert plan["chats"] == {first: "One", second: "Two"}
    assert plan["total"] == 1
    task = plan["tasks"][0]
    # bd's status and fields win over the trace's open task.
    assert task["id"] == "grid-a1" and task["source"] == "bd" and task["state"] == "closed"
    assert sorted(task["chat_ids"]) == sorted([first, second])
    assert plan["counts"]["closed"] == 1


def test_the_projects_plan_falls_back_to_trace_when_bd_is_missing(client, space):
    project = client.post("/api/projects", json={"title": "Grid"}).json()
    chat = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    space.context_manager().append_message_to(chat, "assistant", "planned", **_plan_message())

    async def unavailable(_space, _args):
        from fastapi import HTTPException

        raise HTTPException(status_code=503, detail="The tracker is unavailable")

    with patch("web_chat.projects_api._bd_for", new=unavailable):
        plan = client.get(f"/api/projects/{project['id']}/plan").json()

    task = plan["tasks"][0]
    assert task["source"] == "trace" and task["state"] == "ready" and task["chat_ids"] == [chat]


def test_the_projects_plan_keeps_tasks_of_earlier_plan_rounds(client, space):
    """A task an earlier round of a project chat planned stays on the board.

    The newest snapshot need not carry it - later rounds continue the
    plan, they do not erase its history - so the board takes every plan
    round of the chat, not only the latest.
    """
    project = client.post("/api/projects", json={"title": "Grid"}).json()
    chat = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    manager = space.context_manager()
    manager.update_context_metadata(chat, {"title": "Round chat"})
    manager.append_message_to(chat, "assistant", "first round", **{"metadata": {"trace": [{"kind": "plan", "plan": _plan_with("p-old")}]}})
    manager.append_message_to(chat, "assistant", "second round", **{"metadata": {"trace": [{"kind": "plan", "plan": _plan_with("p-new")}]}})

    async def unavailable(_space, _args, **_kwargs):
        from fastapi import HTTPException

        raise HTTPException(status_code=503, detail="The tracker is unavailable")

    with patch("web_chat.projects_api._bd_for", new=unavailable):
        plan = client.get(f"/api/projects/{project['id']}/plan").json()

    by_id = {task["id"]: task for task in plan["tasks"]}
    assert set(by_id) == {"p-old", "p-new"}
    assert by_id["p-old"]["chat_ids"] == [chat]
    assert by_id["p-new"]["chat_ids"] == [chat]
    assert plan["contexts"] == [{"id": chat, "name": "Round chat"}]


def test_the_projects_plan_names_the_chat_that_planned_an_own_tracker_task(client, space, tmp_path):
    """A chat outside the project's grouping still names its planned tasks.

    The chat that planned the task need not carry the project's id (it may
    predate the assignment): the project's own tracker task alone must
    not fall into "no context" - the board resolves its chat the same way
    the global tracker does, and the facet follows.
    """
    project = client.post("/api/projects", json={"title": "Grid"}).json()
    chat = client.post("/api/chat/conversations", json={}).json()["id"]
    manager = space.context_manager()
    manager.update_context_metadata(chat, {"title": "Outside chat"})
    manager.append_message_to(chat, "assistant", "planned", **{"metadata": {"trace": [{"kind": "plan", "plan": _plan_with("p-x")}]}})

    async def bd_for(_space, _args, project=None):
        if project:
            return {"success": True, "data": [{**ISSUE, "id": "p-x"}]}
        return {"success": True, "data": []}

    with patch("web_chat.projects_api._bd_for", new=bd_for), patch(
        "web_chat.projects_api._project_trackers", return_value={project["id"]: tmp_path}
    ):
        plan = client.get(f"/api/projects/{project['id']}/plan").json()

    assert [task["id"] for task in plan["tasks"]] == ["p-x"]
    assert plan["tasks"][0]["chat_ids"] == [chat]
    assert plan["contexts"] == [{"id": chat, "name": "Outside chat"}]


def test_the_projects_plan_of_an_unknown_project_is_404(client):
    assert client.get("/api/projects/prj-ghost/plan").status_code == 404


def _plan_with(task_id):
    return {"tasks": [{"id": task_id, "key": task_id, "title": f"Do {task_id}", "status": "open", "depends_on": []}],
            "counts": {"ready": 1, "waiting": 0, "in_progress": 0, "blocked": 0, "closed": 0}, "total": 1}


def test_the_projects_plan_period_answers_only_its_tasks_and_their_contexts(client, space):
    """A period bounds the plan's tasks and its ``contexts`` field alike.

    Only the chats that planned a task updated inside [from, to) are
    contexts of the period: a chat whose only task is older, and a chat
    with no tasks at all, stay out - the whole-history chats map that used
    to feed the tracker's tags is not the tags' source. The title map
    itself still answers every chat, for naming chips. No period answers
    everything again, and an unreadable one is a 400.
    """
    project = client.post("/api/projects", json={"title": "Grid"}).json()
    in_period = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    out_period = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    idle = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    manager = space.context_manager()
    manager.update_context_metadata(in_period, {"title": "October chat"})
    manager.update_context_metadata(out_period, {"title": "September chat"})
    manager.update_context_metadata(idle, {"title": "Idle chat"})
    manager.append_message_to(in_period, "assistant", "planned", **{"metadata": {"trace": [{"kind": "plan", "plan": _plan_with("p-in")}]}})
    manager.append_message_to(out_period, "assistant", "planned", **{"metadata": {"trace": [{"kind": "plan", "plan": _plan_with("p-out")}]}})

    issues = [
        {**ISSUE, "id": "p-in", "updated_at": "2026-10-05T12:00:00Z"},
        {**ISSUE, "id": "p-out", "updated_at": "2026-09-02T12:00:00Z"},
    ]
    with patch("web_chat.projects_api._bd_for", new=AsyncMock(return_value={"success": True, "data": issues})):
        plan = client.get(
            f"/api/projects/{project['id']}/plan?updated_from=2026-10-01&updated_to=2026-11-01"
        ).json()
        everything = client.get(f"/api/projects/{project['id']}/plan").json()
        refused = client.get(f"/api/projects/{project['id']}/plan?updated_from=not-a-date")

    assert [task["id"] for task in plan["tasks"]] == ["p-in"]
    assert plan["total"] == 1
    assert plan["contexts"] == [{"id": in_period, "name": "October chat"}]
    assert plan["chats"] == {in_period: "October chat", out_period: "September chat", idle: "Idle chat"}

    assert [task["id"] for task in everything["tasks"]] == ["p-in", "p-out"]
    assert everything["contexts"] == [
        {"id": in_period, "name": "October chat"},
        {"id": out_period, "name": "September chat"},
    ]
    assert refused.status_code == 400


def _plan_with_ids(*task_ids):
    return {"tasks": [{"id": task_id, "key": task_id, "title": f"Do {task_id}", "status": "open", "depends_on": []} for task_id in task_ids],
            "counts": {"ready": len(task_ids), "waiting": 0, "in_progress": 0, "blocked": 0, "closed": 0}, "total": len(task_ids)}


def test_the_projects_plan_names_untitled_chats_by_their_first_words(client, space):
    """Every period context in project mode names its chat - never an empty tag.

    A titled chat answers its title; an untitled one answers the preview of
    its first user message (the view is already loaded for its plan) and
    only a chat with neither falls back to a short id. The project's own
    tracker task, which no chat planned, answers with empty chat lists and
    no facet entry: the page heads that group explicitly instead.
    """
    project = client.post("/api/projects", json={"title": "Grid"}).json()
    titled = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    untitled = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    bare = client.post("/api/chat/conversations", json={"project_id": project["id"]}).json()["id"]
    manager = space.context_manager()
    manager.update_context_metadata(titled, {"title": "October chat"})
    manager.append_message_to(titled, "assistant", "planned", **{"metadata": {"trace": [{"kind": "plan", "plan": _plan_with_ids("p-titled")}]}})
    manager.append_message_to(untitled, "user", "Refactor   the cache layer please")
    manager.append_message_to(untitled, "assistant", "planned", **{"metadata": {"trace": [{"kind": "plan", "plan": _plan_with_ids("p-untitled")}]}})
    manager.append_message_to(bare, "assistant", "planned", **{"metadata": {"trace": [{"kind": "plan", "plan": _plan_with_ids("p-bare")}]}})

    own_id = f"{project['id']}-x1"
    issues = [
        {**ISSUE, "id": "p-titled", "updated_at": "2026-10-05T12:00:00Z"},
        {**ISSUE, "id": "p-untitled", "updated_at": "2026-10-06T12:00:00Z"},
        {**ISSUE, "id": "p-bare", "updated_at": "2026-10-07T12:00:00Z"},
    ]

    async def bd_for(_space, _args, project=None, **_kwargs):
        if project is not None:
            return {"success": True, "data": [{**ISSUE, "id": own_id, "updated_at": "2026-10-08T12:00:00Z"}]}
        return {"success": True, "data": issues}

    space.project_trackers = lambda: {project["id"]: object()}
    with patch("web_chat.projects_api._bd_for", new=bd_for):
        plan = client.get(
            f"/api/projects/{project['id']}/plan?updated_from=2026-10-01&updated_to=2026-11-01"
        ).json()

    by_id = {task["id"]: task for task in plan["tasks"]}
    assert set(by_id) == {"p-titled", "p-untitled", "p-bare", own_id}
    assert by_id[own_id]["chat_ids"] == []
    assert plan["chats"][titled] == "October chat"
    assert plan["chats"][untitled] == "Refactor the cache layer please"
    assert plan["chats"][bare] == bare[:12]
    assert plan["contexts"] == [
        {"id": titled, "name": "October chat"},
        {"id": untitled, "name": "Refactor the cache layer please"},
        {"id": bare, "name": bare[:12]},
    ]
    assert all(context["name"] for context in plan["contexts"])


def test_a_conversations_plan_is_its_newest_snapshot(client, space):
    context_id = client.post("/api/chat/conversations", json={}).json()["id"]
    manager = space.context_manager()
    empty = client.get(f"/api/chat/conversations/{context_id}/plan").json()
    assert empty["total"] == 0
    assert not empty.get("contexts")
    manager.append_message_to(context_id, "assistant", "planned", **_plan_message())

    plan = client.get(f"/api/chat/conversations/{context_id}/plan").json()
    assert plan["total"] == 1 and plan["tasks"][0]["id"] == "grid-a1" and plan["counts"]["ready"] == 1
    # The one chat behind the plan facets it, named by short id when the
    # chat has neither a title nor a first user message.
    assert plan["contexts"] == [{"id": context_id, "name": context_id[:12]}]
    assert plan["chats"] == {context_id: context_id[:12]}
    assert client.get("/api/chat/conversations/ctx-ghost/plan").status_code == 404


def test_a_conversations_plan_names_an_untitled_chat_by_its_first_words(client, space):
    context_id = client.post("/api/chat/conversations", json={}).json()["id"]
    manager = space.context_manager()
    manager.append_message_to(context_id, "user", "Fix the   login redirect")
    manager.append_message_to(context_id, "assistant", "planned", **_plan_message())

    plan = client.get(f"/api/chat/conversations/{context_id}/plan").json()
    assert plan["contexts"] == [{"id": context_id, "name": "Fix the login redirect"}]
    assert plan["chats"] == {context_id: "Fix the login redirect"}
