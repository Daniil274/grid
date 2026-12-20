"""The projects API: the hierarchy, and which chat belongs to which project.

The store is :mod:`web_chat.projects`; the chats live in the space's context
manager, whose ``project_id`` metadata this module is the only writer of. The
two are joined here so a project deletion re-parents both the sub-projects (the
store's job) and the chats (this module's), and so the list can report how many
chats each project holds.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

from core.context import is_tool_result
from core.interruption import CONTEXT_SEED_TYPE, is_legacy_project_context_seed
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from web_chat.plan_board import STATES, all_plans, latest_plan
from web_chat.project_shares import ProjectShareError
from web_chat.projects import Project, ProjectError
from web_chat.schemas import (
    ContinueRequest,
    ConversationProjectRequest,
    ProjectCreateRequest,
    ProjectUpdateRequest,
)
from web_chat.tasks_api import (
    _UNTITLED_CHAT_TITLE,
    _bd_for,
    _chat_sources,
    _counts,
    _issues,
    _period_bounds,
    _project_trackers,
    _short_chat_id,
    _source_name,
    _source_rows,
    _task,
    _within_period,
)

logger = logging.getLogger("grid.web_chat.projects_api")

#: How much of a chat's tail a ``tail`` continuation carries, and how long.
TAIL_MESSAGES = 8
SEED_LIMIT = 20000
ANSWER_TAIL_LIMIT = 2000


def register_project_routes(
    api: APIRouter, current_space: Any, project_shares: Any = None
) -> None:
    """Mount the project routes on *api*; every one resolves the space itself.

    ``project_shares`` is the server's :class:`web_chat.project_shares.ProjectShareStore`
    when it has one: a deleted project's public link is revoked with it, so a
    link handed out yesterday cannot open a tombstone.
    """
    @api.get("/api/projects")
    async def list_projects(space: Any = Depends(current_space)) -> JSONResponse:
        counts = {project_id: len(ids) for project_id, ids in space.conversations_by_project().items()}
        return JSONResponse(
            {"projects": [_project(project, counts.get(project.id, 0)) for project in space.project_store.list()]}
        )

    @api.post("/api/projects")
    async def create_project(body: ProjectCreateRequest, space: Any = Depends(current_space)) -> JSONResponse:
        try:
            project = space.project_store.create(
                body.title, parent_id=body.parent_id, description=body.description or ""
            )
        except ProjectError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return JSONResponse(_project(project, 0), status_code=201)

    @api.patch("/api/projects/{project_id}")
    async def update_project(
        project_id: str, body: ProjectUpdateRequest, space: Any = Depends(current_space)
    ) -> JSONResponse:
        changes = body.model_dump(exclude_unset=True)
        try:
            project = space.project_store.update(project_id, **changes)
        except KeyError:
            raise HTTPException(status_code=404, detail="Project not found") from None
        except ProjectError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        counts = {pid: len(ids) for pid, ids in space.conversations_by_project().items()}
        return JSONResponse(_project(project, counts.get(project.id, 0)))

    @api.delete("/api/projects/{project_id}")
    async def delete_project(project_id: str, space: Any = Depends(current_space)) -> JSONResponse:
        """Remove a project, moving its sub-projects and chats up to its parent."""
        try:
            parent_id, moved_projects = space.project_store.delete(project_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="Project not found") from None
        if project_shares is not None:
            # The link goes first: the project it named is about to stop existing.
            try:
                project_shares.revoke_project(space.user_id, project_id)
            except ProjectShareError as exc:
                logger.warning("The shared link of %s could not be revoked: %s", project_id, exc)
        moved_chats = _reparent_chats(space, project_id, parent_id)
        # Its space goes to the trash and its memory with it; its chats live on.
        release = getattr(space, "release_project", None)
        if release is not None:
            await release(project_id)
        return JSONResponse({"ok": True, "moved_chats": moved_chats, "moved_projects": len(moved_projects)})

    @api.put("/api/chat/conversations/{context_id}/project")
    async def set_conversation_project(
        context_id: str, body: ConversationProjectRequest, space: Any = Depends(current_space)
    ) -> JSONResponse:
        """Bind a chat to a project, or detach it when ``project_id`` is null."""
        if body.project_id is not None and not space.project_exists(body.project_id):
            raise HTTPException(status_code=404, detail="Project not found") from None
        # None must reach the metadata (detaching); update_conversation_metadata drops it.
        if not space.context_manager().update_context_metadata(
            context_id, {"project_id": body.project_id}, create=False
        ):
            raise HTTPException(status_code=404, detail="Conversation not found") from None
        return JSONResponse({"id": context_id, "project_id": body.project_id})

    @api.post("/api/chat/conversations/{context_id}/continue")
    async def continue_conversation(
        context_id: str, body: ContinueRequest, space: Any = Depends(current_space)
    ) -> JSONResponse:
        """A new chat seeded from this one; it inherits the source's project."""
        manager = space.context_manager()
        view = manager.conversation_view(context_id)
        if view is None:
            raise HTTPException(status_code=404, detail="Conversation not found") from None
        metadata = view["metadata"]
        project_id = metadata.get("project_id") or None
        if project_id is not None and not space.project_exists(project_id):
            project_id = None  # a project deleted under the chat: continue without it
        title = metadata.get("title") or context_id
        seed = _seed_text(
            body.strategy, title, view["messages"], latest_plan(_plan_messages(manager, context_id))
        )
        new_id = manager.start_new_context()
        changes = {"created_by_web": True, "continued_from": context_id}
        if project_id is not None:
            changes["project_id"] = project_id
        manager.update_context_metadata(new_id, changes)
        # The continuation keeps working on the files the chat it continues made.
        assign = getattr(space, "assign_chat_space", None)
        if assign is not None:
            assign(new_id, like=context_id)
        manager.append_message_to(
            new_id,
            "user",
            seed,
            {"type": CONTEXT_SEED_TYPE, "source_id": context_id, "source_title": title},
        )
        return JSONResponse(
            {"id": new_id, "project_id": project_id, "continued_from": context_id, "strategy": body.strategy},
            status_code=201,
        )

    @api.get("/api/projects/{project_id}/plan")
    async def project_plan(
        project_id: str,
        updated_from: Optional[str] = None,
        updated_to: Optional[str] = None,
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        """Every task the project's chats planned, with the tracker's statuses.

        Under a period (``updated_from``/``updated_to``, half-open as on
        ``/api/tasks``) only the tasks updated inside it are answered, and
        ``contexts`` names exactly the chats that planned one of those
        tasks - never every chat the project ever had. The full ``chats``
        title map still rides along so a chip can name its chat; the
        tracker's context tags render ``contexts``, not that map.
        """
        period = _period_bounds(updated_from, updated_to)
        if not space.project_exists(project_id):
            raise HTTPException(status_code=404, detail="Project not found") from None
        manager = space.context_manager()
        chats: Dict[str, str] = {}
        merged: Dict[str, Dict[str, Any]] = {}
        for context_id in space.conversations_by_project().get(project_id, []):
            view = manager.conversation_view(context_id)
            if view is None:
                continue
            chats[context_id] = _chat_display_name(view, context_id)
            # Every plan round of the chat, not only the newest snapshot: a
            # task an earlier round planned was still planned here. The
            # newest snapshot of a task is the entry the board shows.
            for plan in all_plans(_all_plan_messages(manager, context_id)):
                for task in plan.get("tasks") or []:
                    task_id = task.get("id")
                    if not isinstance(task_id, str):
                        continue
                    entry = merged.get(task_id)
                    if entry is None:
                        # Which turn touched a task is one chat's story, not the project's.
                        merged[task_id] = {
                            **{name: value for name, value in task.items() if name != "turn"},
                            "chat_ids": [context_id],
                            "source": "trace",
                        }
                    else:
                        entry.update({name: value for name, value in task.items() if name != "turn"})
                        if context_id not in entry["chat_ids"]:
                            entry["chat_ids"].append(context_id)
        tasks = list(merged.values())
        statuses = {task["id"]: task.get("status") for task in tasks}
        for task in tasks:
            # A snapshot from before plans carried states: derive it as bd's tasks do.
            task.setdefault("state", _trace_state(task, statuses))
        # The tracker is the source of truth about a task's status. In the
        # user's tracker a task no conversation's plan named never enters the
        # project's board; a project's own tracker is the project's board.
        known = await _bd_tasks(space)
        own = await _bd_tasks(space, project_id) if project_id in _project_trackers(space) else {}
        for task in tasks:
            if task["id"] in own or task["id"] in known:
                task.update(own.get(task["id"]) or known[task["id"]])
                task["source"] = "bd"
        planned = {task["id"] for task in tasks}
        for task_id, task in own.items():
            if task_id not in planned:
                tasks.append({**task, "chat_ids": [], "source": "bd"})
        for task in tasks:
            if task["id"] in own:
                task["project_id"] = project_id
        tasks = [task for task in tasks if _within_period(task.get("updated_at"), period)]
        # A chat that planned a task of this project's tracker need not carry
        # the project's id itself (a chat made before the assignment, or in
        # the user's space): the project's chats above never saw it, so its
        # tasks would fall into "no context" here. Resolve those chats the
        # same way the global board does - every conversation's plans,
        # scoped to the period's own task ids still missing a chat.
        missing = {task["id"] for task in tasks if not task.get("chat_ids")}
        if missing:
            resolved = await asyncio.to_thread(_chat_sources, space, period, missing)
            for task in tasks:
                for chat in resolved.get(task["id"]) or []:
                    task.setdefault("chat_ids", [])
                    if chat["id"] not in task["chat_ids"]:
                        task["chat_ids"].append(chat["id"])
                    chats.setdefault(chat["id"], chat.get("name") or _short_chat_id(chat["id"]))
        contexts: List[Dict[str, Any]] = []
        seen_contexts = set()
        for task in tasks:
            for context_id in task.get("chat_ids") or []:
                if context_id not in seen_contexts:
                    seen_contexts.add(context_id)
                    # Every period context names its chat: the title map's
                    # name, else the preview the view already carries, else
                    # a short id - never an empty tag.
                    contexts.append({"id": context_id, "name": chats.get(context_id) or _short_chat_id(context_id)})
        return JSONResponse(
            {"tasks": tasks, "counts": _counts(tasks), "chats": chats, "total": len(tasks), "contexts": contexts}
        )

    @api.get("/api/chat/conversations/{context_id}/plan")
    async def conversation_plan(context_id: str, space: Any = Depends(current_space)) -> JSONResponse:
        """The newest plan snapshot this chat's turns left, or an empty one."""
        manager = space.context_manager()
        if not manager.has_context(context_id):
            raise HTTPException(status_code=404, detail="Conversation not found") from None
        plan = latest_plan(_plan_messages(manager, context_id))
        body = plan or {"tasks": [], "counts": {state: 0 for state in STATES}, "total": 0}
        # The one chat behind these tasks, named from its catalog row (a
        # title, else the first-message preview, else a short id): the
        # tracker page's conversation mode groups the plan's tasks under
        # it, and a group header must never be blank. No tasks, no facet.
        if body.get("tasks"):
            name = _source_name(_source_rows(manager).get(context_id)) or _short_chat_id(context_id)
            body = {
                **body,
                "contexts": [{"id": context_id, "name": name}],
                "chats": {context_id: name},
            }
        return JSONResponse(body)


def _chat_display_name(view: Dict[str, Any], context_id: str) -> str:
    """A chat's display name from its loaded view: title, else first user words, else a short id.

    The view is already loaded for its plan, so its first user message
    names an untitled chat for free - the same preview a catalog row
    carries, without reading any further into the chat.
    """
    metadata = view.get("metadata") if isinstance(view.get("metadata"), dict) else {}
    title = metadata.get("title") or metadata.get("name")
    if isinstance(title, str) and title.strip() and " ".join(title.split()) != _UNTITLED_CHAT_TITLE:
        # A fresh chat's placeholder title names no chat in particular:
        # fall through to its first user words, as the chat list does.
        return " ".join(title.split())[:120]
    for message in view.get("messages") or []:
        role = message.get("role") if isinstance(message, dict) else getattr(message, "role", None)
        if role != "user":
            continue
        if is_legacy_project_context_seed(message):
            continue
        return _source_name({"messages": [message]}) or _short_chat_id(context_id)
    return _short_chat_id(context_id)


def _trace_state(task: Dict[str, Any], statuses: Dict[str, Any]) -> str:
    """The board state of a planned task from its status and what it waits for."""
    status = task.get("status") or "open"
    if status == "open":
        waits = [dep for dep in task.get("depends_on") or [] if statuses.get(dep, "open") != "closed"]
        return "waiting" if waits else "ready"
    return "waiting" if status == "deferred" else status


def _plan_messages(manager: Any, context_id: str) -> List[Dict[str, Any]]:
    """The same recent slice a turn reads its plan from (plan_board.latest_plan)."""
    try:
        snapshot = manager.get_context_messages(context_id, limit=40)
    except Exception:  # noqa: BLE001 - a plan is best-effort, never a hard failure
        return []
    return list((snapshot or {}).get("messages") or [])


def _all_plan_messages(manager: Any, context_id: str) -> List[Dict[str, Any]]:
    """Every message of a chat, for the union of all its plan rounds.

    Unlike :func:`_plan_messages` (the slice a turn continues its plan
    from), naming which chats planned a project's tasks takes every
    snapshot the chat ever recorded - an earlier round's task must not
    lose its chat when a newer round drops it.
    """
    try:
        snapshot = manager.get_context_messages(context_id)
    except Exception:  # noqa: BLE001 - a plan is best-effort, never a hard failure
        return []
    return list((snapshot or {}).get("messages") or [])


async def _bd_tasks(space: Any, project: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """The tracker's tasks by id - the project's own, when named; an empty map
    when bd or the tracker is missing."""
    try:
        args = ["list", "--limit", "0", "--all", "--json", "--sort", "updated", "--reverse"]
        result = await (_bd_for(space, args, project=project) if project else _bd_for(space, args))
    except HTTPException:
        return {}
    if not result.get("success"):
        return {}
    try:
        issues = _issues(result)
    except HTTPException:
        return {}
    statuses = {issue.get("id"): issue.get("status") for issue in issues}
    return {issue["id"]: _task(issue, statuses) for issue in issues if isinstance(issue.get("id"), str)}


def _message_text(message: Any) -> str:
    """A conversation message's text, whether it holds a string or content parts."""
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    parts: List[str] = []
    for part in content if isinstance(content, list) else []:
        text = part.get("text") if isinstance(part, dict) else None
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


def _seed_text(strategy: str, title: str, messages: List[Any], plan: Optional[Dict[str, Any]]) -> str:
    """The seed message a continued chat starts from: the plan, or the tail."""
    lines = [f'Continuing from "{title}".']
    if strategy == "tail":
        chosen = [
            f"{message.role}: {_message_text(message)}"
            for message in messages
            if not is_tool_result(message) and not is_legacy_project_context_seed(message)
        ][-TAIL_MESSAGES:]
        return "\n".join([*lines, "", *chosen])[:SEED_LIMIT]
    tasks = (plan or {}).get("tasks") or []
    if tasks:
        lines += ["", "Plan so far:"]
        for task in tasks:
            deps = task.get("depends_on") or []
            waits = f" (depends on {', '.join(deps)})" if deps else ""
            lines.append(f"- [{task.get('status') or 'open'}] {task.get('title') or task.get('id')}{waits}")
    answer = next(
        (_message_text(message) for message in reversed(messages) if message.role == "assistant"),
        "",
    )
    if answer:
        lines += ["", "Where the last answer left off:", answer[-ANSWER_TAIL_LIMIT:]]
    return "\n".join(lines)[:SEED_LIMIT]


def _project(project: Project, chat_count: int) -> Dict[str, Any]:
    data = project.to_dict()
    data["chat_count"] = chat_count
    return data


def _reparent_chats(space: Any, project_id: str, parent_id: Optional[str]) -> int:
    """Move every chat of a deleted project to *parent_id*; return how many moved."""
    manager = space.context_manager()
    moved = 0
    for context_id in space.conversations_by_project().get(project_id, []):
        if manager.update_context_metadata(context_id, {"project_id": parent_id}, create=False):
            moved += 1
    return moved
