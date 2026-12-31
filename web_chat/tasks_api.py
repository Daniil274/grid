"""The tracker page's API: the tasks of the user's workspace, live from the tracker.

The chat's plan card follows the tracker calls a conversation's turns made
(web_chat.plan_board); this page asks the tracker itself, through the same
tools the agent uses (tools.beads_tools), so it also sees what no conversation
touched. Every route acts for the identified user in that user's own space
(web_chat.space): one user never sees or changes another's tasks. Writes go
through the tracker only - no file is touched by hand - and a server whose
tracker cannot start answers that the tracker is unavailable instead of
pretending.

Reads answer ``200`` with ``available: false`` and the reason when the tracker
is missing, so the page can degrade; writes are refused (``503`` when no
tracker can run at all, ``400`` for the tracker's own refusal). The board's
task states are the plan card's (web_chat.plan_board.STATES): an open task is
``ready`` without unfinished dependencies and ``waiting`` with them.

With chat spaces (web_chat.space) a project keeps a tracker of its own, in its
space, beside the user's: the chats of a project plan there. A tracker names
its tasks after its directory, so a task's id says whose it is
(``prj-1a2b3c4d-x7q``): the routes on one task find its tracker by it, a new
task goes to the project the request names, and the list without a project is
every tracker's tasks together, each with its ``project_id``.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import weakref
import uuid
import logging
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from core import tracker_lifecycle, tracker_service
from core.tracker import selection as tracker_selection
from tools.beads_tools import BEAD_ID as _ID, _init_args, run_tracker
from web_chat.plan_board import plan_task_ids as _all_plan_task_ids

#: Why no tracker can run at all. The tracker is built in (core.tracker), so
#: this never means "a program is missing": it reports a broken installation.
_tracker_problem = tracker_selection.problem

logger = logging.getLogger("grid.web_chat.tasks_api")

#: A task of a project's own tracker: the tracker prefixes ids with the
#: directory's name (tools.beads_tools._init_args), the project's id.
PROJECT_TASK = re.compile(r"^(prj-[0-9a-f]{8})-")

#: The tracker's statuses; ``closed`` is not one of them: a task closes with its reason
#: through its own route, never as a quiet status change.
_STATUSES = ("open", "in_progress", "blocked", "deferred")


class TaskCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    priority: int = Field(default=2, ge=0, le=4)
    type: Literal["task", "bug", "feature", "epic", "chore", "decision", "spike", "story", "milestone"] = "task"
    description: str = Field(default="", max_length=20000)
    acceptance: str = Field(default="", max_length=20000)
    assignee: Optional[str] = Field(default=None, max_length=100)
    depends_on: List[str] = Field(default_factory=list, max_length=50)
    #: The project whose tracker the task goes to; none: the user's.
    project_id: Optional[str] = Field(default=None, max_length=64)
    #: The client's key for this action: the same key with the same request
    #: answers the task the first attempt made instead of creating a second.
    request_id: Optional[str] = Field(default=None, max_length=120)


class TaskUpdateRequest(BaseModel):
    status: Optional[Literal["open", "in_progress", "blocked", "deferred"]] = None
    title: Optional[str] = Field(default=None, min_length=1, max_length=500)
    description: Optional[str] = Field(default=None, max_length=20000)
    acceptance: Optional[str] = Field(default=None, max_length=20000)
    # An update replaces the notes with what it brings, as the agent tool does.
    notes: Optional[str] = Field(default=None, max_length=20000)
    priority: Optional[int] = Field(default=None, ge=0, le=4)
    type: Optional[Literal["task", "bug", "feature", "epic", "chore", "decision", "spike", "story", "milestone"]] = None
    assignee: Optional[str] = Field(default=None, max_length=100)
    #: The client's key for this change; a repeat answers the first result.
    request_id: Optional[str] = Field(default=None, max_length=120)


class TaskCloseRequest(BaseModel):
    reason: str = Field(default="Completed", min_length=1, max_length=2000)
    request_id: Optional[str] = Field(default=None, max_length=120)


class TaskDepRequest(BaseModel):
    action: Literal["add", "remove"]
    parent_id: str = Field(min_length=1, max_length=64)
    #: The client's key for this change; a repeat answers the first result.
    request_id: Optional[str] = Field(default=None, max_length=120)


def _issue_id(bead_id: str) -> str:
    if not _ID.match(bead_id):
        raise HTTPException(status_code=400, detail=f"Not a task id: {bead_id}")
    return bead_id


def _reason(res: dict[str, Any]) -> str:
    """What the tracker said when it refused: its error, else its output, clipped.

    An answer with no text at all is not a refusal but a lost answer: the tracker was
    stopped on a timeout or died, so the write may already be in the tracker.
    Saying "the tracker refused" there would be a guess about a database
    nobody read.
    """
    text = (res.get("error") or res.get("output") or "").strip()
    if not text:
        text = (
            "the tracker did not answer: the change may or may not have been applied"
            if not res.get("success")
            else "the tracker did not answer"
        )
    return text[:500]


def _unconfirmed(res: dict[str, Any]) -> bool:
    """Whether a failed write may still have reached the tracker."""
    return not res.get("success") and not (res.get("error") or res.get("output") or "").strip()


def _refused_write(res: dict[str, Any]) -> JSONResponse:
    """The page's answer for a write the tracker did not confirm.

    A refusal in the tracker's own words is a ``400`` - nothing was written and the
    reader can fix the request. An answer that never came is ``202`` with
    ``committed: null``: the page must not tell the user nothing happened when
    nobody can know, and must not offer a blind retry for it.
    """
    reason = _reason(res)
    unconfirmed = _unconfirmed(res)
    payload = {
        "ok": False,
        "isError": True,
        "code": res.get("code") or ("tracker_unknown" if unconfirmed else "tracker_rejected"),
        "committed": None if unconfirmed else False,
        "reason": reason,
    }
    if unconfirmed:
        return JSONResponse(payload, status_code=202)
    return JSONResponse(payload, status_code=400)


def _dep_ids(issue: dict[str, Any]) -> List[str]:
    """The ids an issue waits for, from list's or show's dependency rows."""
    ids: List[str] = []
    for dep in issue.get("dependencies") or []:
        if not isinstance(dep, dict):
            continue
        if dep.get("type") not in (None, "blocks", "depends_on", "depends-on"):
            continue  # a relates_to link blocks nothing
        dep_id = dep.get("depends_on_id") or dep.get("id")
        if isinstance(dep_id, str) and dep_id not in ids:
            ids.append(dep_id)
    return ids


def _graph(issues: List[dict[str, Any]]) -> dict[str, List[str]]:
    """What each issue waits for, by id: the edges a cycle would run along."""
    return {
        issue["id"]: _dep_ids(issue)
        for issue in issues
        if isinstance(issue.get("id"), str)
    }


def _dependency_ring(graph: dict[str, List[str]], child: str, parent: str) -> Optional[List[str]]:
    """The chain from *parent* down to *child*, when *parent* already waits for it.

    Adding *child* - depends on - *parent* would then close a ring; the returned
    path names the tasks already between them (``[parent, ..., child]``). None
    when no such chain exists and the edge is safe.
    """
    if child == parent:
        return [child]
    seen = {parent}
    previous: dict[str, str] = {}
    queue = [parent]
    while queue:
        at = queue.pop(0)
        for dep in graph.get(at) or []:
            if dep in seen:
                continue
            seen.add(dep)
            previous[dep] = at
            if dep == child:
                path = [child]
                while path[-1] in previous:
                    path.append(previous[path[-1]])
                path.reverse()
                return path
            queue.append(dep)
    return None


def _ring_reason(names: dict[str, str], child: str, parent: str, ring: List[str]) -> str:
    """Why the edge is refused, naming the ring in the tasks' own titles."""
    label = lambda task_id: names.get(task_id) or task_id
    chain = " → ".join(label(task_id) for task_id in [child, *ring])
    return f"Cannot add this dependency: it would close a cycle ({chain}). Remove one of the links first."


def _task(issue: dict[str, Any], statuses: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """One task as the page's card: the plan card's fields and states."""
    statuses = statuses or {}
    depends_on = _dep_ids(issue)
    waits = [dep for dep in depends_on if statuses.get(dep) != "closed"]
    status = issue.get("status") if issue.get("status") in (*_STATUSES, "closed") else "open"
    if status == "open":
        state = "waiting" if waits else "ready"
    elif status == "deferred":
        state = "waiting"
    else:
        state = status
    titles = {
        dep.get("depends_on_id") or dep.get("id"): dep.get("title")
        for dep in issue.get("dependencies") or []
        if isinstance(dep, dict)
    }
    return {
        "id": issue.get("id") or "",
        "title": issue.get("title") or issue.get("id") or "",
        "description": issue.get("description") or "",
        "acceptance": issue.get("acceptance_criteria") or "",
        "notes": issue.get("notes") or "",
        "status": status,
        "state": state,
        "priority": issue.get("priority") if isinstance(issue.get("priority"), int) else None,
        "type": issue.get("issue_type") or None,
        "assignee": issue.get("assignee") or None,
        "created_at": issue.get("created_at"),
        "updated_at": issue.get("updated_at"),
        "close_reason": issue.get("close_reason") or None,
        "depends_on": depends_on,
        "waits_for": [titles.get(dep) or dep for dep in waits],
        # What the run that took the task reported, when the source carried it
        # (a tracker task does not; a plan snapshot does).
        "report": issue.get("report") if isinstance(issue.get("report"), dict) else None,
    }


def _counts(tasks: List[dict[str, Any]]) -> dict[str, int]:
    return {
        state: sum(task["state"] == state for task in tasks)
        for state in ("ready", "waiting", "in_progress", "blocked", "closed")
    }


def _issues(res: dict[str, Any]) -> List[dict[str, Any]]:
    data = res.get("data")
    if data is None and res.get("output"):
        try:
            data = json.loads(res["output"])
        except ValueError:
            data = None
    if not isinstance(data, list):
        raise HTTPException(status_code=400, detail=_reason(res))
    return [issue for issue in data if isinstance(issue, dict)]


def _one(res: dict[str, Any]) -> dict[str, Any]:
    """The single issue a show/create answered with."""
    for issue in _issues(res):
        if isinstance(issue.get("id"), str):
            return issue
    raise HTTPException(status_code=400, detail=_reason(res))


def _project_known(space: Any, project_id: str) -> bool:
    """Whether the space holds a project by this id (a stub without the route: no)."""
    exists = getattr(space, "project_exists", None)
    if not callable(exists):
        return False
    try:
        return bool(exists(project_id))
    except Exception:  # noqa: BLE001 - an unreadable project list knows no project
        return False


def _project_directory(space: Any, project_id: str) -> Path:
    """The tracker of a project the request *names*; 404 when there is no such project.

    A project the space does not hold is refused before anything is written.
    The user's own tracker is not a fallback here: a task meant for a project
    would otherwise land in the global tracker, and nothing would say so.
    """
    trackers = _project_trackers(space)
    if project_id in trackers:
        return trackers[project_id]
    if not _project_known(space, project_id):
        raise HTTPException(status_code=404, detail=f"Unknown project: {project_id}")
    of_project = getattr(space, "tracker_dir", None)
    return Path(of_project(project_id)) if of_project is not None else Path(space.workspace_path)


def _tracker(space: Any, project: Optional[str] = None, task_id: Optional[str] = None) -> Path:
    """The directory of the tracker meant: the project's, named or told by the
    task's id; else the user's.

    A named project must exist (:func:`_project_directory`). An id naming a
    project this space does not hold is read in the user's tracker, where a
    task with such an id lives when no chat space made it.
    """
    if project is not None:
        return _project_directory(space, project)
    if task_id:
        match = PROJECT_TASK.match(task_id)
        if match:
            # A task's id says whose it is: a project this space holds is
            # found by it, tracker started or not - the read of a task in a
            # project without one simply answers that there is none to read.
            trackers = _project_trackers(space)
            if match.group(1) in trackers:
                return trackers[match.group(1)]
            if _project_known(space, match.group(1)):
                return _project_directory(space, match.group(1))
    return Path(space.workspace_path)


async def _bd_for(
    space: Any, args: List[str], *, project: Optional[str] = None, task_id: Optional[str] = None
) -> dict[str, Any]:
    """Run one tracker command in the tracker meant (:func:`_tracker`); 503 when none can run."""
    problem = _tracker_problem()
    if problem:
        raise HTTPException(status_code=503, detail=f"The tracker is unavailable: {problem}")
    return await run_tracker(args, cwd=str(_tracker(space, project, task_id)))


def _project_trackers(space: Any) -> Dict[str, Path]:
    """The projects that keep a tracker of their own, by id: those with one started."""
    of_projects = getattr(space, "project_trackers", None)
    return dict(of_projects()) if of_projects is not None else {}


# -- the chats' latest plans, without re-reading every chat -------------------
#
# Where a chat's newest plan lives: nowhere cheaper than the chat itself. The
# catalog rows a space keeps for every conversation (core.context
# ``conversation_rows``) hold metadata, counts and the first words - no plan
# task ids; the tracker journal names no conversation; the lazy store maps
# its own tasks, not tracker ids; and the trace step store keeps only the
# steps too heavy to ride along, which a plan step is not. The newest plan is
# a step in a message's trace (web_chat.plan_board.latest_plan), so naming a
# task's source chats means reading each chat - once.
#
# What repeats is the reading, not the plans: a board poll every few seconds
# asked for the same chats' plans again and again, each time parsing cold
# conversations (decrypt, decompress, build every message) only to slice the
# newest forty. So a cold chat's plan task ids are cached against its catalog
# row's fingerprint - ``updated_at`` and the message counts, which any change
# to the stored chat moves - and an unchanged cold chat is never parsed
# again. A chat already parsed in memory (a hot row) is read live from memory
# every time, where reading costs no parse and a running turn's newest plan
# shows at once; its cache entry is dropped, so a chat let go of memory is
# scanned once more before its row can answer for it. A manager with no rows
# to fingerprint (a stub, an older server) is simply scanned as before.
#
# Keyed by the space's own data path, not by the manager object: a space is
# rebuilt whole when it goes stale or idle (web_chat.spaces.SpacePool), and a
# cache keyed weakly by the manager died with every rebuild - the next poll
# then re-parsed every cold chat as if it were the first. The conversations
# path (space.conversations_path, else the store's directory, else the
# manager's persist path) is the same identity across rebuilds, and the
# fingerprint below is what tells a changed chat from an unchanged one, so a
# rebuilt manager answers from the cache exactly when the files say nothing
# moved. A manager with neither path (a stub in a test) keeps the old weak
# keying. One lock guards the caches and single-flights concurrent scans, so
# a poll overlapping a poll pays for one scan, not two.
_source_cache_lock = threading.Lock()
_source_cache: "weakref.WeakKeyDictionary[Any, Dict[str, Any]]" = weakref.WeakKeyDictionary()
_source_caches_by_path: Dict[str, Dict[str, Any]] = {}


def _source_cache_key(space: Any, contexts: Any) -> Optional[str]:
    """A space's stable cache identity: where its conversations live.

    The space's conversations path first (the same across the rebuilds of
    web_chat.spaces), then the manager's store directory, then its persist
    path. None when the space names no path (a stub): the caller falls back
    to keying weakly by the manager itself.
    """
    candidates = [getattr(space, "conversations_path", None)]
    store = getattr(contexts, "store", None)
    candidates.append(getattr(store, "directory", None))
    candidates.append(getattr(contexts, "persist_path", None))
    for candidate in candidates:
        if candidate is None or candidate == "":
            continue
        try:
            return str(Path(candidate))
        except Exception:  # noqa: BLE001 - an unusable path is no identity, never a failure
            continue
    return None


def _source_cache_for(space: Any, contexts: Any) -> Optional[Dict[str, Any]]:
    """The plan-id cache of one conversation manager, or None when it cannot hold one."""
    key = _source_cache_key(space, contexts)
    if key is not None:
        return _source_caches_by_path.setdefault(key, {})
    try:
        cache = _source_cache.get(contexts)
        if cache is None:
            cache = {}
            _source_cache[contexts] = cache
        return cache
    except Exception:  # noqa: BLE001 - an uncacheable manager is scanned, never a failure
        return None


def _source_rows(contexts: Any) -> Dict[str, Dict[str, Any]]:
    """Every conversation's catalog row by id, without parsing any chat.

    Empty when the manager answers none: the scan then has no fingerprint to
    trust and reads each chat live, as it always did.
    """
    rows_of = getattr(contexts, "conversation_rows", None)
    if not callable(rows_of):
        return {}
    try:
        rows = rows_of() or []
    except Exception:  # noqa: BLE001 - rows are an optimisation, never a failure
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            out[row["id"]] = row
    return out


def _source_fingerprint(
    row: Optional[Dict[str, Any]], contexts: Any = None, context_id: Optional[str] = None
) -> Optional[tuple]:
    """What a stored chat's change moves - and what its own scan does not.

    A store-backed chat is fingerprinted by its file's ``(size, mtime_ns)``
    (core.conversation_store.ConversationStore.stat): rewriting the chat
    moves them, parsing or evicting it does not, and the answer is the same
    whoever indexes the catalog - unlike the row's counts, which the
    document indexer (``_record_from_document``) and a parsed bucket
    (``_catalog_record``) can count differently, so a rebuilt manager could
    miss on every chat its predecessor had just scanned. Without a store the
    row's ``updated_at`` and counts are the fingerprint, as before.

    None when the row says nothing - a fingerprint that cannot change would
    answer for a chat forever, so such a row is never trusted.
    """
    store = getattr(contexts, "store", None) if contexts is not None else None
    stat = getattr(store, "stat", None)
    if callable(stat) and isinstance(context_id, str) and context_id:
        try:
            measured = stat(context_id)
        except Exception:  # noqa: BLE001 - a stat that fails falls back to the row
            measured = None
        if measured is not None:
            try:
                return ("file", measured[0], measured[1])
            except Exception:  # noqa: BLE001 - an unusable stat falls back to the row
                pass
    if row is None:
        return None
    fields = (row.get("updated_at"), row.get("message_count"), row.get("visible_count"))
    if all(value is None for value in fields):
        return None
    fingerprint = ("row", *fields)
    try:
        hash(fingerprint)
    except TypeError:
        return None
    return fingerprint


def _parse_stamp(value: Any) -> Optional[datetime]:
    """A stored stamp as an aware datetime; None when it says nothing readable.

    Accepts the tracker's ``...T...Z`` stamps, ISO dates and datetimes (a
    naive one read as UTC), and epoch seconds. A date alone is its midnight.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                parsed = datetime.strptime(text, "%Y-%m-%d")
            else:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
        except ValueError:
            return None
    else:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _period_bounds(updated_from: Optional[str], updated_to: Optional[str]) -> tuple:
    """The ``(from, to)`` period as half-open aware bounds ``[from, to)``.

    No bound given: the open period, today's behaviour of answering every
    task. ``from`` is inclusive and ``to`` is exclusive, so a bare-date
    ``to`` is midnight at the start of that day (a "today" range is
    therefore today to tomorrow) and a stamp exactly on ``to`` is outside.
    An unreadable bound, or a ``from`` after its ``to``, is the caller's
    400 - never a quietly empty board.
    """
    def bound(value: Optional[str], *, _is_to: bool) -> Optional[datetime]:
        if value is None or not str(value).strip():
            return None
        parsed = _parse_stamp(str(value).strip())
        if parsed is None:
            raise HTTPException(status_code=400, detail=f"Not a date: {value}")
        return parsed

    low = bound(updated_from, _is_to=False)
    high = bound(updated_to, _is_to=True)
    if low is not None and high is not None and low > high:
        raise HTTPException(status_code=400, detail="updated_from must be on or before updated_to")
    return (low, high)


def _within_period(stamp: Any, bounds: tuple) -> bool:
    """Whether *stamp* falls in the period; with no period everything does.

    Under a period an unreadable stamp is outside it: it cannot be shown to
    belong to the days asked for, so the task (or the chat scan) is left out.
    The period is half-open: ``from`` counts, ``to`` does not.
    """
    low, high = bounds
    if low is None and high is None:
        return True
    parsed = _parse_stamp(stamp)
    if parsed is None:
        return False
    if low is not None and parsed < low:
        return False
    return high is None or parsed < high


def _short_chat_id(context_id: str) -> str:
    text = str(context_id)
    return text[:12] if len(text) > 12 else text


#: The placeholder title a fresh chat carries (web_chat.views.UNTITLED): it
#: names no chat in particular - every new chat wears it - so as a task's
#: source name it is skipped for the preview below, and a chat with neither
#: is identified by its short id instead of by a shared placeholder.
_UNTITLED_CHAT_TITLE = "New chat"


def _source_name(row: Optional[Dict[str, Any]]) -> Optional[str]:
    """A source chat's readable name from its catalog row, never its body.

    The row's title (metadata.title) first, then the preview of its first
    message that the row already carries. None when the row names neither:
    the caller falls back to a short id. The placeholder title of a fresh
    chat counts as no title (see ``_UNTITLED_CHAT_TITLE``).
    """
    if not isinstance(row, dict):
        return None
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    for candidate in (metadata.get("title"), metadata.get("name"), row.get("title"), row.get("name")):
        if isinstance(candidate, str) and candidate.strip():
            cleaned = " ".join(candidate.split())
            if cleaned != _UNTITLED_CHAT_TITLE:
                return cleaned[:120]
    messages = row.get("messages") or row.get("first_messages") or row.get("first_user")
    if isinstance(messages, dict) or not isinstance(messages, (list, tuple)):
        messages = [messages]
    if messages:
        first = messages[0]
        content = first.get("content") if isinstance(first, dict) else getattr(first, "content", None)
        if isinstance(content, list):
            content = " ".join(str(part.get("text") or "") if isinstance(part, dict) else '' for part in content)
        elif content is not None and not isinstance(content, str):
            content = str(content)
        if isinstance(content, str) and content.strip():
            return " ".join(content.split())[:120] or None
    return None


def _plan_task_ids(contexts: Any, context_id: str) -> tuple:
    """The task ids every plan of one chat ever named, from all its messages; empty on any failure.

    A chat plans in rounds and keeps talking after a plan: a task of an
    earlier round, or of a plan message long past the newest forty, was
    still planned by this chat - so the scan takes every plan snapshot in
    every message, not the newest slice a plan card reads. On a chat
    already in memory this touches no file; on a cold one it parses that
    one chat - the caller decides when that is worth paying, and never
    asks twice for an unchanged cold chat (the fingerprint cache above).
    """
    try:
        snapshot = contexts.get_context_messages(context_id)
        return _all_plan_task_ids(list((snapshot or {}).get("messages") or []))
    except Exception:  # noqa: BLE001 - sources are a convenience, never a failure
        return ()


def _chat_sources(space: Any, period: tuple = (None, None), only_task_ids: Any = None) -> Dict[str, List[Dict[str, Any]]]:
    """The chats whose plans named each task id, as ``{"id", "name"}`` entries.

    Best-effort and read-only: the global tracker has no project to group by,
    so a task's source chats come from scanning every plan of every
    conversation (all rounds, all messages - see :func:`_plan_task_ids`).
    A space without the routes -
    a stub in a test, an older server - simply answers none.

    A chat's name comes from its catalog row alone (its title, else the
    preview of its first message, else a short id) - never from loading the
    chat. Under a *period* (half-open ``updated_at`` bounds) a chat whose
    catalog row falls outside it is skipped before any read or cache use -
    unless the caller names the task ids it is answering for
    (``only_task_ids``, the tasks inside the period). A task updated inside
    the period can still have been planned by a chat last touched outside
    it, and the catalog row holds no plan ids, so that link cannot be had
    for free: an out-of-period chat then answers from its cached plan
    first (no body read) and is parsed once on a cache miss, with only the
    wanted ids kept in the answer. That is the minimal expansion - the
    scan is scoped to the period's own tasks, and the cache above makes a
    repeat poll read none of those chats again. With no period every chat
    is scanned, as before.

    Only the chats' ids are gathered up front: loading every conversation
    view would parse each cold chat once before the per-chat slice below
    parses it again (and a populated space evicts between the two passes).
    A cold chat whose catalog row has not moved since it was last scanned
    answers from the cache above without being parsed at all; the first scan
    of a changed chat is still paid. The scan itself is synchronous and slow
    on a large space, so async callers run it in a thread and never on the
    event loop.
    """
    out: Dict[str, List[Dict[str, Any]]] = {}
    manager = getattr(space, "context_manager", None)
    if not callable(manager):
        return out
    # One scan at a time: a poll that arrives while a scan runs waits for it
    # and then reads the cache it filled, instead of parsing every chat again.
    with _source_cache_lock:
        try:
            contexts = manager()
            list_ids = getattr(contexts, "list_context_ids", None)
            view_rows: Dict[str, Dict[str, Any]] = {}
            if callable(list_ids):
                context_ids = list(list_ids() or [])
            else:
                views = contexts.conversation_views()
                context_ids = [
                    view.get("id") if isinstance(view, dict) else None for view in views or []
                ]
                # The views were already loaded on this fallback path: their
                # metadata/message previews name the chats for free.
                view_rows = {
                    view["id"]: view for view in views or []
                    if isinstance(view, dict) and isinstance(view.get("id"), str)
                }
        except Exception:  # noqa: BLE001 - sources are a convenience, never a failure
            return out
        rows = _source_rows(contexts)
        for view_id, view in view_rows.items():
            rows.setdefault(view_id, view)
        cache = _source_cache_for(space, contexts)
        seen = set()
        for context_id in context_ids:
            if not context_id or context_id in seen:
                continue
            seen.add(context_id)
            row = rows.get(context_id)
            # Outside the asked period: never read, never answered from the
            # cache - unless the caller is answering for named tasks (the
            # period's own tasks): such a chat may have planned one of them,
            # and only the wanted ids are kept below, so no out-of-period
            # task gains a source chat from this scan. ``seen`` already
            # holds it, so its cache entry survives either way.
            wanted = set(only_task_ids) if only_task_ids is not None else None
            if wanted is not None and not wanted:
                continue
            if wanted is None and not _within_period(row.get("updated_at") if row else None, period):
                continue
            name = _source_name(row) or _short_chat_id(context_id)
            fingerprint = _source_fingerprint(row, contexts, context_id)
            # Only a cold row may answer from the cache: a hot chat is already
            # parsed, so reading it live is free and always current.
            cold = bool(row is not None and row.get("cold"))
            cached = cache.get(context_id) if cache is not None else None
            if cold and fingerprint is not None and cached is not None and cached[0] == fingerprint:
                task_ids = cached[1]
            else:
                task_ids = _plan_task_ids(contexts, context_id)
                if cache is not None and cold and fingerprint is not None:
                    cache[context_id] = (fingerprint, task_ids)
                elif cache is not None:
                    # Answered live from memory (or unfingerprintable): never
                    # let this reading answer later for a stored chat.
                    cache.pop(context_id, None)
            if wanted is not None:
                task_ids = tuple(task_id for task_id in task_ids if task_id in wanted)
            for task_id in task_ids:
                entries = out.setdefault(task_id, [])
                if all(entry["id"] != context_id for entry in entries):
                    entries.append({"id": context_id, "name": name})
        if cache is not None:
            # Chats that went away take their cache entries with them.
            for stale in [known for known in cache if known not in seen]:
                del cache[stale]
    return out


# -- writes: the tracker tools' own service, for the page ---------------------


class _HostDirectory:
    """The tracker a page request writes in, as a tool run's factory is.

    ``tools.beads_tools`` resolves its directory and its own workspace through
    the run's factory; a page request has no agent run, so this stands in for
    one: the tracker of the user (or project) the request names, answered in process
    (the page works in the user's own space, not inside an agent's container),
    and the signed-in user as the actor every write is journaled under.
    """

    def __init__(self, directory: Path, user: Optional[str]) -> None:
        self.tracker_directory = str(directory)
        self.container_id = None
        self.extra_roots: Dict[str, str] = {}
        self.user_id = user
        self.config = SimpleNamespace(get_working_directory=lambda: str(directory))


def _action_key(header: Optional[str], body_request_id: Optional[str]) -> str:
    """The one key of a page action: the client's if it sent one, else this request's.

    A page that repeats an action whose answer was lost sends the same key and
    reads the first answer instead of writing twice; a key the client cannot
    send leaves the request to mint its own, which protects nothing but is
    still the journal record the answer is reported from.
    """
    for candidate in (body_request_id, header):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return "ui-" + uuid.uuid4().hex


def _host_write(space: Any, directory: Path, action: str, request_id: str) -> Any:
    """The write context of one page action: its user, its own run, its tracker."""
    user = getattr(space, "user_id", None)
    raw = SimpleNamespace(
        user_id=user,
        # A page action is its own short run: it must refuse a task a live run
        # holds, and it must not take one from a run whose lease is over.
        run_id=f"ui-{action}-{request_id}",
        agent_id="tasks-page",
        context_id=None,
        parent_run_id=None,
        container_id=None,
        factory=_HostDirectory(directory, user),
        task_bindings=[],
    )
    return SimpleNamespace(context=raw)


async def _release_bindings(context: Any) -> None:
    """Hand back the task bindings a page action made.

    A page claim is an action, not a run: the journal refuses it a task a live
    run holds, but it must not keep a lease of its own once the answer is
    sent - the next run would have to wait for it to expire.
    """
    raw = getattr(context, "context", None)
    run_id = getattr(raw, "run_id", None)
    for entry in list(getattr(raw, "task_bindings", None) or []):
        try:
            await asyncio.to_thread(
                tracker_lifecycle.release,
                entry["directory"],
                entry["bead_id"],
                run_id,
                reason="a page action is not a run",
            )
        except Exception:  # noqa: BLE001 - the tracker's answer is what the page reads
            logger.warning(
                "the page's claim binding of %s could not be released",
                entry.get("bead_id"),
                exc_info=True,
            )


def _refusal(receipt: Any) -> JSONResponse:
    """The page's answer for a write the service refused or could not confirm.

    A refusal the journal or the tracker recorded is a ``400`` with what was refused;
    one whose answer never came is ``202`` with ``committed: null`` - the page
    must not say nothing happened when nobody can know.
    """
    payload = getattr(receipt, "payload", None) or {}
    committed = getattr(receipt, "committed", None)
    reason = str(payload.get("error") or payload.get("reason") or "").strip()[:500]
    body: Dict[str, Any] = {
        "ok": False,
        "isError": True,
        "code": payload.get("code") or ("tracker_unknown" if committed is None else "tracker_rejected"),
        "committed": committed,
        "reason": reason or "the tracker refused",
    }
    if payload.get("operation_id"):
        body["operation_id"] = payload["operation_id"]
    return JSONResponse(body, status_code=202 if committed is None else 400)


async def _shown(space: Any, bead_id: str) -> Optional[dict[str, Any]]:
    """The task as the tracker holds it now; None when it cannot be read."""
    res = await _bd_for(space, ["show", bead_id, "--json"], task_id=bead_id)
    if not res.get("success"):
        return None
    for issue in _issues(res):
        if isinstance(issue.get("id"), str):
            return issue
    return None


def _write_page(issue: Optional[dict[str, Any]], project: Optional[str] = None) -> JSONResponse:
    """The page's task for a write that the tracker confirmed."""
    if issue is None:
        # The journal holds the commit; the tracker could not be read back.
        return JSONResponse({"ok": True, "isError": False, "committed": True, "reason": "the tracker did not answer a read-back"}, status_code=202)
    task = _task(issue)
    if project:
        task["project_id"] = project
    return JSONResponse(task)


def register_task_routes(
    api: APIRouter, current_space: Any, current_user: Any = None
) -> None:
    """The tracker page's routes, each acting in the asking user's workspace.

    Доска задач — админская поверхность: с *current_user* все маршруты
    ``/api/tasks*`` отвечают не-админу ``403``. Внутренний трекер (инструменты
    агентов, ``core.tracker``) этим не затрагивается: закрыт только веб-API.
    """
    target = api
    if current_user is not None:
        def require_admin(user: Any = Depends(current_user)) -> Any:
            if not getattr(user, "is_admin", False):
                raise HTTPException(
                    status_code=403,
                    detail="Tasks are available to admins only.",
                )
            return user

        target = APIRouter(dependencies=[Depends(require_admin)])

    @target.get("/api/tasks")
    async def list_tasks(
        status: Optional[Literal["open", "in_progress", "blocked", "deferred", "closed"]] = None,
        project: Optional[str] = None,
        updated_from: Optional[str] = None,
        updated_to: Optional[str] = None,
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        # The period is read before bd runs: an unreadable one is a 400, and
        # no tasks at all when neither bound is given (the board as before).
        period = _period_bounds(updated_from, updated_to)
        # No status filter reaches bd: ``contexts`` is a facet of the whole
        # period, so every status must be read first and the asked status
        # applied afterwards - filtering at bd would take the other
        # statuses' chats out of the context tags with their tasks.
        args = ["list", "--limit", "0", "--all", "--json", "--sort", "updated", "--reverse"]
        # One tracker when a project is named; else the user's and every project's.
        sources: Dict[Optional[str], Any] = {project: None} if project else {None: None, **{
            project_id: None for project_id in _project_trackers(space)}}
        answers = await asyncio.gather(*(_bd_for(space, args, project=source) for source in sources))
        res = answers[0]
        if not any(answer.get("success") for answer in answers):
            # No tracker in this workspace yet, or the tracker refused to read it: the
            # page still opens, with the reason and a way to start one.
            return JSONResponse({"available": False, "reason": _reason(res), "tasks": [], "total": 0, "contexts": []})
        tasks = []
        for source, answer in zip(sources, answers):
            if not answer.get("success"):
                continue
            issues = _issues(answer)
            statuses = {issue.get("id"): issue.get("status") for issue in issues}
            for issue in issues:
                task = _task(issue, statuses)
                if not _within_period(task.get("updated_at"), period):
                    continue
                if source is not None:
                    task["project_id"] = source
                tasks.append(task)
        # The chats that planned a task, so a board without plan snapshots still points back.
        # The scan is scoped to this period's own task ids: a chat last
        # touched outside the period may still have planned one of them, so
        # it is not skipped on its catalog date alone (see _chat_sources) -
        # and its name still comes from that catalog row, never its body.
        chat_sources = await asyncio.to_thread(
            _chat_sources, space, period, {task["id"] for task in tasks}
        )
        contexts: List[Dict[str, Any]] = []
        seen_contexts = set()
        for task in tasks:
            chats = chat_sources.get(task["id"]) or []
            task["chat_ids"] = [chat["id"] for chat in chats]
            task["chats"] = chats
            for chat in chats:
                if chat["id"] not in seen_contexts:
                    seen_contexts.add(chat["id"])
                    contexts.append({"id": chat["id"], "name": chat.get("name", "") or _short_chat_id(chat["id"])})
        # The period's contexts, from the very chats just attached - built
        # before the asked status narrows the tasks below, so the tags list
        # every context of the period whatever status (or client-side
        # context filter) is in force: the page's context tags render this
        # list, so changing the period asks the server again and the tags
        # follow - no second scan, no client guess.
        shown = [task for task in tasks if status is None or task.get("status") == status]
        return JSONResponse({"available": True, "reason": None, "tasks": shown, "total": len(shown), "counts": _counts(shown), "contexts": contexts})

    @target.get("/api/tasks/{bead_id}")
    async def show_task(
        bead_id: str,
        updated_from: Optional[str] = None,
        updated_to: Optional[str] = None,
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        # A direct fetch stays a direct fetch under a period: the period
        # bounds only which source chats are scanned to name it - the scan
        # is scoped to this one task, so a source chat last touched outside
        # the period still names it (see _chat_sources).
        period = _period_bounds(updated_from, updated_to)
        res = await _bd_for(space, ["show", _issue_id(bead_id)], task_id=bead_id)
        if not res.get("success"):
            raise HTTPException(status_code=404 if "not found" in _reason(res).lower() else 400, detail=_reason(res))
        task = _task(_one(res))
        chats = (await asyncio.to_thread(_chat_sources, space, period, {task["id"]})).get(task["id"], [])
        task["chat_ids"] = [chat["id"] for chat in chats]
        task["chats"] = chats
        match = PROJECT_TASK.match(task["id"])
        if match:
            task["project_id"] = match.group(1)
        return JSONResponse(task)

    @target.post("/api/tasks")
    async def create_task(
        body: TaskCreateRequest,
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        """Create a task through the tracker service: its journal, its marker, one answer.

        The request id (the body's ``request_id``, else the ``Idempotency-Key``
        header) is the client's to keep: repeating the same action after a lost
        answer answers the first bead instead of creating a second one. A
        project the request names must be the space's - a task meant for one
        never lands in the user's own tracker.
        """
        # The tracker is built in (core.tracker): only a broken installation
        # makes it unavailable, never a missing external program.
        problem = tracker_selection.problem()
        if problem:
            raise HTTPException(status_code=503, detail=f"The tracker is unavailable: {problem}")
        project = (body.project_id or "").strip() or None
        directory = _project_directory(space, project) if project else Path(space.workspace_path)
        if not tracker_selection.present(directory):
            # A project's (or the user's) first task starts its tracker: the
            # user asked for it, and the write below needs somewhere to land.
            started = await run_tracker(_init_args(str(directory)), cwd=str(directory))
            if not started.get("success") and "already" not in (
                started.get("error") or started.get("output") or ""
            ).lower():
                return _refused_write(started)
        request_id = _action_key(idempotency_key, body.request_id)
        context = _host_write(space, directory, "create", request_id)
        try:
            receipt = await tracker_service.create_bead(
                context=context,
                title=body.title,
                priority=body.priority,
                type=body.type,
                description=body.description,
                acceptance=body.acceptance,
                assignee=body.assignee or "",
                depends_on=body.depends_on,
                request_id=request_id,
            )
        finally:
            await _release_bindings(context)
        if receipt.is_error or receipt.committed is not True:
            return _refusal(receipt)
        created = receipt.data.get("id")
        issue = await _shown(space, created) if isinstance(created, str) else None
        answer = _write_page(issue, project)
        answer.status_code = 201
        return answer

    @target.patch("/api/tasks/{bead_id}")
    async def update_task(
        bead_id: str,
        body: TaskUpdateRequest,
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        """Change one task through the tracker service, and answer with what it holds."""
        bead_id = _issue_id(bead_id)
        problem = _tracker_problem()
        if problem:
            raise HTTPException(status_code=503, detail=f"The tracker is unavailable: {problem}")
        changes = {
            "status": body.status,
            "title": body.title,
            "description": body.description,
            "acceptance": body.acceptance,
            "notes": body.notes,
            "priority": body.priority,
            "type": body.type,
            "assignee": body.assignee,
        }
        if all(value is None for value in changes.values()):
            raise HTTPException(status_code=400, detail="Nothing to update.")
        request_id = _action_key(idempotency_key, body.request_id)
        context = _host_write(space, _tracker(space, task_id=bead_id), "update", request_id)
        try:
            receipt = await tracker_service.update_bead(
                context=context, bead_id=bead_id, request_id=request_id, **changes
            )
        finally:
            await _release_bindings(context)
        if receipt.is_error or receipt.committed is not True:
            return _refusal(receipt)
        return _write_page(await _shown(space, bead_id))

    @target.post("/api/tasks/{bead_id}/close")
    async def close_task(
        bead_id: str,
        body: TaskCloseRequest,
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        """Close a task: the receipt names the reason only once the tracker holds it."""
        bead_id = _issue_id(bead_id)
        problem = _tracker_problem()
        if problem:
            raise HTTPException(status_code=503, detail=f"The tracker is unavailable: {problem}")
        request_id = _action_key(idempotency_key, body.request_id)
        context = _host_write(space, _tracker(space, task_id=bead_id), "close", request_id)
        try:
            receipt = await tracker_service.close_bead(
                context=context, bead_id=bead_id, reason=body.reason, request_id=request_id
            )
        finally:
            await _release_bindings(context)
        if receipt.is_error or receipt.committed is not True:
            return _refusal(receipt)
        issue = await _shown(space, bead_id)
        if issue is None or issue.get("status") != "closed":
            # The journal holds a commit but the tracker does not read back
            # closed: that is not a confirmation, so no receipt is issued.
            return JSONResponse(
                {
                    "ok": False,
                    "isError": True,
                    "code": "tracker_unconfirmed",
                    "committed": None,
                    "reason": "the tracker accepted the close, but the task does not read back closed.",
                },
                status_code=202,
            )
        return JSONResponse(
            {"ok": True, "isError": False, "committed": True, "id": bead_id, "close_reason": body.reason}
        )

    @target.post("/api/tasks/{bead_id}/claim")
    async def claim_task(
        bead_id: str,
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        """Claim a task and answer with a typed receipt of what the tracker holds.

        This is the lifecycle integration point: a caller that must *show*
        ownership (the chat's plan card, a runtime handing its own executed
        claim over) reads the receipt instead of inferring it from prose. The
        claim goes through the tracker service, so it is journaled like the
        agent tools' claims and refused on a task a live run holds; the receipt
        is issued only after the task reads back in progress, and the page's
        own binding is released at once - a page claim is an action, not a run
        that keeps a lease.
        """
        bead_id = _issue_id(bead_id)
        problem = _tracker_problem()
        if problem:
            raise HTTPException(status_code=503, detail=f"The tracker is unavailable: {problem}")
        request_id = _action_key(idempotency_key, None)
        context = _host_write(space, _tracker(space, task_id=bead_id), "claim", request_id)
        try:
            receipt = await tracker_service.update_bead(
                context=context, bead_id=bead_id, claim=True, request_id=request_id
            )
        finally:
            await _release_bindings(context)
        if receipt.is_error or receipt.committed is not True:
            return _refusal(receipt)
        issue = await _shown(space, bead_id)
        status = (issue or {}).get("status")
        if status != "in_progress":
            # The write was accepted but the tracker does not show it: not a
            # confirmation, so no receipt is issued.
            return JSONResponse(
                {
                    "ok": False,
                    "isError": True,
                    "code": "tracker_unconfirmed",
                    "committed": None,
                    "reason": "the tracker answered, but the task does not read back in progress.",
                },
                status_code=202,
            )
        typed = {
            "tool": "beads_update",
            "isError": False,
            "bead_id": bead_id,
            "status": status,
            "assignee": issue.get("assignee"),
            "committed": True,
        }
        return JSONResponse({"ok": True, "isError": False, "committed": True, "receipt": typed})

    @target.post("/api/tasks/{bead_id}/deps")
    async def task_dependency(
        bead_id: str,
        body: TaskDepRequest,
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        """Add or remove one dependency edge, through the journaled tracker service."""
        # dep add/remove <blocked> <blocker>: this task waits for the parent.
        child = _issue_id(bead_id)
        parent = _issue_id(body.parent_id)
        problem = _tracker_problem()
        if problem:
            raise HTTPException(status_code=503, detail=f"The tracker is unavailable: {problem}")
        directory = _tracker(space, task_id=child)
        if body.action == "add":
            # A ring is not refused by the storage itself, so the graph is checked here
            # first: a task that already waits, through the chain, for *child*
            # cannot also become its blocker. The reason names the would-be ring.
            if child == parent:
                raise HTTPException(status_code=400, detail="A task cannot depend on itself.")
            if directory != _tracker(space, task_id=parent):
                raise HTTPException(status_code=400, detail="A task can wait only for a task of its own tracker.")
            listing = await _bd_for(space, ["list", "--limit", "0", "--all", "--json"], task_id=child)
            data = listing.get("data") if listing.get("success") else None
            issues = [issue for issue in data if isinstance(issue, dict)] if isinstance(data, list) else []
            ring = _dependency_ring(_graph(issues), child, parent)
            if ring:
                names = {issue.get("id"): issue.get("title") for issue in issues}
                raise HTTPException(status_code=400, detail=_ring_reason(names, child, parent, ring))
        request_id = _action_key(idempotency_key, body.request_id)
        context = _host_write(space, directory, "dep", request_id)
        try:
            receipt = await tracker_service.dep(
                context=context,
                action=body.action,
                child_id=child,
                parent_id=parent,
                request_id=request_id,
            )
        finally:
            await _release_bindings(context)
        if receipt.is_error:
            return _refusal(receipt)
        # A dependency is a state, not a transcript: the answer is the tracker
        # holding the edge (or not), which is also what proves a lost answer.
        issue = await _shown(space, child)
        held = parent in (_dep_ids(issue) if issue else [])
        if held != (body.action == "add"):
            return JSONResponse(
                {
                    "ok": False,
                    "isError": True,
                    "code": "tracker_unconfirmed",
                    "committed": None,
                    "reason": "the tracker does not read back the edge this request asked for.",
                },
                status_code=202,
            )
        return JSONResponse(
            {"ok": True, "isError": False, "committed": True, "id": child, "action": body.action, "parent_id": parent}
        )

    @target.post("/api/tasks/init")
    async def init_tracker(project: Optional[str] = None, space: Any = Depends(current_space)) -> JSONResponse:
        """Start a tracker in the user's workspace - or the project's space -
        the page's own choice, never an implicit side effect of reading it."""
        res = await _bd_for(space, _init_args(str(_tracker(space, project))), project=project)
        if not res.get("success"):
            text = (res.get("error") or res.get("output") or "").lower()
            if "already" not in text:
                return _refused_write(res)
        return JSONResponse({"ok": True})

    if target is not api:
        api.include_router(target)
