"""The visual GRID's first slice: one project as a map.

The page (``web_chat/grid.html``) draws a project as a place: its parent path
above, its sub-projects around it, the tasks its tracker holds, the chats that
work there, and the files its space keeps. This module gathers exactly that
one answer, so the picture costs one round trip.

    GET /api/projects/{project_id}/map    the project, its place and its work

Every route acts for the identified user in that user's own space
(``web_chat.space``), so a project of another user's space is not found at all
(``404``). The route only reads - it creates no folder and no tracker - and
what it reads stays bounded:

* tasks come from the project's **own** tracker only: the built-in tracker's
  database inside the project's space, read in this process through
  :func:`tools.beads_tools.run_tracker`. A project without one of its own
  answers ``available: false``; the tracker is found by the exact project
  directory, never by walking up to a neighbour's or to the user's own, and
  every returned id must carry the project's prefix. What the tracker answers
  is what the map shows: a refusal is repeated in its own words, bounded and
  without a path, and no cause is classified for it;
* processes are the chats of the project, with the run state the rail shows;
* files are the top level of the project's space, without the tool state
  that lives there (``.beads``, ``.git``, ``.codegraph``, ``.grid``, every
  other hidden entry). A file is a file on disk, not a verified result.

No message text beyond a chat's title, no task notes or descriptions, no link
target and no absolute filesystem path leaves this route. The tracker read and
the folder listing run off the event loop, each under its own deadline.

The answer is stable JSON with an ETag (sha256 of its bytes), so a browser
that already has this map revalidates it with ``If-None-Match`` and gets
``304``.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import math
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import Response

from core.tracker import store as tracker_store
from tools.beads_tools import run_tracker
from web_chat.build_info import SHORT as BUILD_COMMIT_SHORT
from web_chat.build_info import UNKNOWN, read_build_info
from web_chat.files.explorer_api import list_folder
from web_chat.plan_board import latest_plan
from web_chat.session import (
    ACTIVITY_SUMMARY_LIMIT,
    ACTIVITY_TITLE_LIMIT,
    CONTEXT_ROOT_ID,
    public_activity,
)
from web_chat.space import SPACE_ID
from web_chat.tasks_api import _counts, _issues, _task
from web_chat.trace import normalize_steps
from web_chat.files.views import conversation_title

logger = logging.getLogger(__name__)

#: How many tasks, chats and file entries one map shows at most.
TASKS_LIMIT = 300
CHATS_LIMIT = 50
FILES_LIMIT = 100

#: What the map says of a chat's work: the latest steps of its turn, and the
#: tasks the conversation's plan ties it to.
STEPS_LIMIT = 3
STEP_TITLE_LIMIT = 120
TASK_LINKS_LIMIT = 50

#: Where ``orchestrate`` keeps the executors of one conversation, by their
#: context id (``tools.orchestrator_tools.EXECUTORS_KEY``). The name is
#: repeated rather than imported: a map is drawn without loading the agent
#: runtime for one metadata key, and a test holds the two names equal.
ORCHESTRATE_EXECUTORS_KEY = "orchestrate_executors"

#: How many sub-agents one chat's summary names: the desks of its office.
SUBAGENTS_LIMIT = 12

#: How many of a project's chats the files section looks into when the
#: project's own space holds nothing visible: with chat spaces, a chat's own
#: space is where its work really is.
FILES_CHATS_LOOKED_AT = 5

#: Where the files and tasks of a project were read: its own space, the space
#: of one of its chats, or the workspace a one-user server works in.
SOURCE_PROJECT = "project"
SOURCE_CHAT = "chat"
SOURCE_WORKSPACE = "workspace"

#: Why those other places were read: one sentence for a person, never a path.
CHAT_FILES_NOTE = "This project's own space holds nothing yet: these are the files of its chat's space."
WORKSPACE_FILES_NOTE = (
    "This server works in one folder for its user: these are the files of that workspace."
)

#: A chat's detail is loaded lazily, apart from the lightweight map, and each
#: of its sections is bounded on its own: the newest messages and runs, and
#: every operation of them up to a hard cap.
DETAIL_MESSAGES_LIMIT = 30
DETAIL_EXECUTIONS_LIMIT = 30
DETAIL_OPERATIONS_LIMIT = 100
DETAIL_PREVIEW_LIMIT = 180
DETAIL_AGENT_LIMIT = 80
DETAIL_TIME_LIMIT = 40

#: The allowlist of a stored message: its role, its tagged kind and every id.
#: An unknown role is named ``other`` and carries none of its content.
_DETAIL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_DETAIL_ROLES = frozenset({"user", "assistant", "system"})
_DETAIL_KINDS = {
    "continuation": "continuation",
    "context_compacted": "compaction",
    "compaction": "compaction",
    "context": "context",
    "tool_result": "tool_result",
    "agent_response": "agent_response",
}

#: How long the tracker read and the folder listing may take before the map
#: says so.
TRACKER_TIMEOUT_SECONDS = 20.0
FOLDER_TIMEOUT_SECONDS = 10.0

#: How much of a tracker message a log line, and a refusal the map shows, keeps.
LOG_LIMIT = 800

#: What the map reads of a tracker: a list, and nothing that writes.
TRACKER_LIST_ARGS = ("list", "--limit", "0", "--all", "--json", "--sort", "created")

#: An absolute path of this server, as a message might spell one out. The map
#: repeats a tracker's refusal but never says where the server keeps its files.
_ABSOLUTE_PATH = re.compile(r"(?:[A-Za-z]:)?[\\/][^\s'\"(),;]*")

#: The task fields the map shows: what places a task, never what it says.
TASK_FIELDS = (
    "id",
    "title",
    "status",
    "state",
    "priority",
    "type",
    "assignee",
    "created_at",
    "updated_at",
    "depends_on",
    "close_reason",
)

#: The kinds of a file entry: a link is a link, never passed off as a file.
FILE_KINDS = ("dir", "file", "link", "other")

#: The relations a chat's task link can carry: a task this turn touched
#: (``turn``) or one its plan holds from earlier (``plan``).
TURN_RELATION = "turn"
PLAN_RELATION = "plan"


def _subagent_entry(
    context_id: Any, label: Any, status: Any, *, source: str, parent_id: Any = None,
    task_id: Any = None,
) -> Optional[dict[str, Any]]:
    """One sub-agent as the office may draw it, or None when it cannot be named."""
    name = _detail_id(context_id)
    if name is None:
        return None
    return {
        "context_id": name,
        "label": _detail_text(label, STEP_TITLE_LIMIT) or name,
        # A status is one of the trace's own words or nothing at all.
        "status": _detail_text(status, 24) or None,
        "parent_id": _detail_id(parent_id),
        # The tracked task it works on, when anything said which one.
        "task_id": _detail_text(task_id, 64) or None,
        # Where the map learned about it: an executor of the conversation's
        # orchestrate book, or an agent step of the turn's own trace.
        "source": source,
    }


def _book_subagents(metadata: dict[str, Any]) -> List[dict[str, Any]]:
    """The executors a chat started, as the office should see their desks.

    ``orchestrate`` keeps them in the conversation's metadata
    (:data:`ORCHESTRATE_EXECUTORS_KEY`): what each was made for, how its run
    ended and the tasks it claimed. Only those facts leave here - never the
    instructions, tools or init_tools the record also holds - and each entry
    is bounded like any other name of the map. Newest first, like the book.
    """
    book = metadata.get(ORCHESTRATE_EXECUTORS_KEY)
    if not isinstance(book, dict):
        return []
    shown: List[dict[str, Any]] = []
    for handle, record in reversed(list(book.items())):
        if not isinstance(record, dict):
            continue
        bindings = record.get("task_bindings")
        task_id = None
        if isinstance(bindings, list):
            for binding in bindings:
                if isinstance(binding, dict) and isinstance(binding.get("bead_id"), str):
                    task_id = binding["bead_id"]
                    break
        entry = _subagent_entry(
            record.get("context_id") or handle,
            record.get("label") or record.get("task"),
            record.get("status"),
            source="executor",
            task_id=record.get("bead_id") or task_id,
        )
        if entry is not None:
            shown.append(entry)
        if len(shown) >= SUBAGENTS_LIMIT:
            break
    return shown


def _trace_subagents(activity: dict[str, Any]) -> List[dict[str, Any]]:
    """The sub-agents the chat's own trace shows: one context per ``agent`` step.

    :func:`web_chat.session.public_activity` already projects the hierarchy and
    its labels; the root context is the turn's own agent, not a sub-agent, so
    it is left out here.
    """
    shown: List[dict[str, Any]] = []
    for context in activity.get("contexts") or []:
        if not isinstance(context, dict) or context.get("id") == CONTEXT_ROOT_ID:
            continue
        entry = _subagent_entry(
            context.get("id"),
            context.get("label"),
            context.get("status"),
            source="trace",
            parent_id=context.get("parent_id"),
        )
        if entry is not None:
            shown.append(entry)
        if len(shown) >= SUBAGENTS_LIMIT:
            break
    return shown


def _last_step(activity: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The newest public step of the chat's work, or None when it did nothing yet.

    Only where the step is and what it is doing leaves here: its id, kind,
    status, title and timings. A message's narration (``summary``) and its
    file chips belong to the chat's own detail, not to a summary a page shows
    for every desk at once.
    """
    items = activity.get("items")
    if not isinstance(items, list):
        return None
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        context_id = _detail_id(item.get("context_id"))
        return {
            "id": _detail_id(item.get("id")),
            "kind": _detail_text(item.get("kind"), 24) or None,
            "title": _detail_text(item.get("title"), STEP_TITLE_LIMIT) or None,
            "status": _detail_text(item.get("status"), 24) or None,
            "at_ms": item.get("at_ms") if isinstance(item.get("at_ms"), (int, float)) else None,
            "duration_ms": (
                item.get("duration_ms")
                if isinstance(item.get("duration_ms"), (int, float))
                else None
            ),
            "context_id": context_id,
        }
    return None


class ReasonCode(str, Enum):
    """Why the map shows no tasks: a code to branch on, never a sentence.

    The browser gets the prose of :data:`REASON_TEXT` and nothing else; the code
    stays on this side, where a diagnostic can name the cause without parsing
    text. New causes get a new member - never a new sentence in a caller.
    """

    NO_SPACE = "no_space"
    NO_TRACKER = "no_tracker"
    FOREIGN_TRACKER = "foreign_tracker"
    TRACKER_REFUSED = "tracker_refused"
    TIMEOUT = "timeout"
    INVALID_ANSWER = "invalid_answer"
    # The sections the map reads without a tracker name their own causes.
    NO_CHATS = "no_chats"
    UNREADABLE = "unreadable"
    NOT_A_FOLDER = "not_a_folder"
    FILES_TIMEOUT = "files_timeout"


#: What the map tells the browser about each cause it names itself. A tracker
#: that refused speaks its own words instead (see :func:`_public_refusal`).
REASON_TEXT = {
    ReasonCode.NO_SPACE: "This project has no space of its own on this server.",
    ReasonCode.NO_TRACKER: "This project has no tracker of its own yet.",
    ReasonCode.FOREIGN_TRACKER: "The tracker holds tasks that are not this project's own; they are not shown.",
    ReasonCode.TRACKER_REFUSED: "The project's own tracker could not read its tasks.",
    ReasonCode.TIMEOUT: "The tracker did not answer in time.",
    ReasonCode.INVALID_ANSWER: "The project's local tracker answered with something the map cannot read.",
    ReasonCode.NO_CHATS: "This project's chats cannot be listed on this server.",
    ReasonCode.UNREADABLE: "This project's space cannot be read.",
    ReasonCode.NOT_A_FOLDER: "This project's space is not a folder; it is not read.",
    ReasonCode.FILES_TIMEOUT: "The project's files did not answer in time.",
}

#: The files section names the same missing space with the same words.
NO_SPACE = REASON_TEXT[ReasonCode.NO_SPACE]

#: The server section: a short commit, or the one reason it cannot be named.
BUILD_UNKNOWN = "build_commit_unknown"
BUILD_UNKNOWN_TEXT = "This server does not know which commit of the code it runs."
_HEX = frozenset("0123456789abcdef")


@functools.lru_cache(maxsize=1)
def _build_info() -> dict[str, Any]:
    """Which code this process runs, read once: it cannot change under it."""
    return read_build_info()


def _public_build(info: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """The build identity a page may show: a short commit or a typed reason.

    No full hash, no checkout path and no environment value beyond a validated
    short commit: either ``commit`` names the code, or ``reason_code`` names the
    one honest answer - this server cannot tell. ``version`` is always there.
    """
    info = _build_info() if info is None else info
    version = str(info.get("version") or UNKNOWN)
    commit = str(info.get("commit") or "").strip().lower()
    if len(commit) < BUILD_COMMIT_SHORT or not set(commit) <= _HEX:
        return {"version": version, "commit": None, "source": "unknown",
                "reason_code": BUILD_UNKNOWN, "reason": BUILD_UNKNOWN_TEXT}
    return {"version": version, "commit": commit[:BUILD_COMMIT_SHORT],
            "source": str(info.get("source") or UNKNOWN),
            "reason_code": None, "reason": None}


def _canonical(payload: dict[str, Any]) -> str:
    """The one byte order of a map: what its ETag is taken over."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _etag_of(body: str) -> str:
    return '"' + hashlib.sha256(body.encode("utf-8")).hexdigest() + '"'


def _matches(header: Optional[str], etag: str) -> bool:
    """Whether an ``If-None-Match`` header names *etag* (weak tags and ``*`` too)."""
    if not header:
        return False
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == etag or candidate == "*":
            return True
    return False


def _project_payload(project: Any) -> dict[str, Any]:
    return {
        "id": project.id,
        "title": project.title,
        "parent_id": project.parent_id,
        "description": project.description,
        "updated_at": project.updated_at,
    }


def _ancestors(store: Any, project: Any) -> List[dict[str, str]]:
    """The project's parents, root first: the path the map draws above it."""
    path: List[dict[str, str]] = []
    seen = {project.id}
    parent_id = project.parent_id
    while parent_id and parent_id not in seen:
        seen.add(parent_id)
        parent = store.get(parent_id)
        if parent is None:
            break
        path.append({"id": parent.id, "title": parent.title})
        parent_id = parent.parent_id
    path.reverse()
    return path


def _children(store: Any, project_id: str) -> List[dict[str, str]]:
    """The project's direct sub-projects, archived ones left out."""
    found = [
        project
        for project in store.list()
        if project.parent_id == project_id and not project.archived
    ]
    found.sort(key=lambda project: ((project.title or "").casefold(), project.id))
    return [{"id": project.id, "title": project.title} for project in found]


def _project_space(space: Any, project_id: str) -> Optional[Path]:
    """The directory of the project's space, when this server keeps one.

    Only a name a space may have (``SPACE_ID``) becomes a path; nothing is
    created - the directory may well not exist yet.
    """
    if not getattr(space, "chat_spaces", False):
        return None
    if not SPACE_ID.fullmatch(str(project_id or "")):
        return None
    layout = getattr(space, "layout", None)
    project_spaces = getattr(layout, "project_spaces", None) if layout is not None else None
    if project_spaces is None:
        return None
    return Path(project_spaces) / project_id


def _workspace(space: Any) -> Optional[Path]:
    """The directory a one-user server works in, when that is where work is.

    Only a space without per-project spaces has one workspace for everything:
    there the project's work really is the workspace, and a map that answered
    "no files" for it would be wrong. With chat spaces on, the workspace is
    the user's own folder and not any one project's: it is not read here.
    """
    if getattr(space, "chat_spaces", False):
        return None
    path = getattr(space, "workspace_path", None)
    return Path(path) if path else None


def _chat_space(space: Any, project_id: str, chat_id: str) -> Optional[Path]:
    """The directory of chat *chat_id*'s own space, when it has one of this project.

    ``chat_roots`` is the space's own answer to "where does this chat work",
    so the map never guesses a layout: no chat space, no chat spaces at all or
    a chat of another project all answer None. Nothing is created - the map
    only reads.
    """
    roots_of = getattr(space, "chat_roots", None)
    if not callable(roots_of):
        return None
    try:
        roots = roots_of(chat_id)
    except Exception:  # noqa: BLE001 - an unreadable chat space is no file source
        logger.debug("map: no chat space for a chat of %s", project_id, exc_info=True)
        return None
    if roots is None or getattr(roots, "project_id", None) != project_id:
        return None
    chat = getattr(roots, "chat", None)
    return Path(chat) if chat else None


def _readable_directory(directory: Optional[Path]) -> Optional[Path]:
    """*directory* when it is a directory this server may read, else None."""
    if directory is None:
        return None
    try:
        info = os.lstat(directory)
    except OSError:
        return None
    return directory if stat.S_ISDIR(info.st_mode) else None


def _own_tracker(directory: Optional[Path]) -> Optional[Path]:
    """The database the project keeps for itself, or None when it keeps none.

    Only the project's **own** file counts. :func:`core.tracker.store.identity`
    walks up to the nearest tracker, which is right for an agent working in a
    subdirectory and wrong for a map: a project without a tracker would read
    its space's or the user's. Asking for the exact directory's file is what
    keeps one project's tasks off another project's map.

    Nothing is created and nothing is opened here: a missing file is the honest
    ``no_tracker`` and not an error.
    """
    if directory is None:
        return None
    directory = directory.absolute()
    database = tracker_store.db_path(directory)
    try:
        # A link is not this project's space, and a database that is not a file
        # of it is read by the tracker as no tracker at all: say so here.
        if directory.resolve() != directory:
            return None
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return None
        if not stat.S_ISREG(os.lstat(database).st_mode):
            return None
    except (OSError, ValueError):
        return None
    return database


def _public_refusal(answer: dict[str, Any]) -> str:
    """What the tracker said when it refused: one bounded line, no path of ours.

    The tracker answers in this process, so its words are already about the
    project and are shown as they come - there is no process boundary to
    explain and no cause to classify. A refusal may still spell out where a
    file lives; the map says that something failed without saying where the
    server keeps it.
    """
    words = " ".join(str(answer.get("error") or answer.get("output") or "").split())
    return _ABSOLUTE_PATH.sub("...", words)[:LOG_LIMIT]


def _logged(text: Optional[str]) -> str:
    """A tracker message, one line and bounded: a log line, never a payload."""
    collapsed = " ".join((text or "").split())
    return collapsed[:LOG_LIMIT] + ("..." if len(collapsed) > LOG_LIMIT else "")


@dataclass(frozen=True)
class TasksSlice:
    """The tasks section of the map and, beside it, why it is empty.

    The payload is the browser's: prose only. The code stays here, so a
    diagnostic surface can name the cause without parsing that prose.
    """

    payload: dict[str, Any]
    reason: Optional[ReasonCode] = None


def _no_tasks(code: ReasonCode, message: Optional[str] = None) -> dict[str, Any]:
    """An empty tasks section: the map's own sentence, or the tracker's words."""
    return {"available": False, "reason": message or REASON_TEXT[code],
            "reason_code": code.value,
            # Nothing was read, so nothing names a place it was read from.
            "source": None,
            "items": [], "total": 0,
            "truncated": False, "counts": _counts([])}


async def _tracker_source(space: Any, project_id: str) -> tuple[Optional[Path], Optional[str]]:
    """Where this project's tracker is read from, and which space that is.

    Its own space first, exactly: a project's space keeps its own database and
    a neighbour's is never walked up to (:func:`_own_tracker`). Where the
    server keeps no space per project - a one-user server, a device - the
    workspace is where the work and its tracker are, and it is the only place
    left to look. Ownership is still proven by the caller's prefix check: a
    workspace tracker holding another project's tasks answers
    ``foreign_tracker`` and shows none of them.
    """
    directory = _project_space(space, project_id)
    if directory is not None and await asyncio.to_thread(_own_tracker, directory) is not None:
        return directory, SOURCE_PROJECT
    workspace = _workspace(space)
    if workspace is not None and await asyncio.to_thread(_own_tracker, workspace) is not None:
        return workspace, SOURCE_WORKSPACE
    return None, None


async def _tasks(space: Any, project_id: str) -> TasksSlice:
    """The project's own tracker as the map's task items, bounded and sorted by age."""
    directory, source = await _tracker_source(space, project_id)
    if directory is None:
        # No tracker anywhere this project's work could be: the map says which
        # of the two it is - no space at all, or a space without a tracker.
        nowhere = _project_space(space, project_id) is None and _readable_directory(
            _workspace(space)
        ) is None
        if nowhere:
            return TasksSlice(_no_tasks(ReasonCode.NO_SPACE), ReasonCode.NO_SPACE)
        return TasksSlice(_no_tasks(ReasonCode.NO_TRACKER), ReasonCode.NO_TRACKER)
    try:
        answer = await asyncio.wait_for(
            run_tracker(list(TRACKER_LIST_ARGS), cwd=str(directory)),
            TRACKER_TIMEOUT_SECONDS + 1,
        )
    except asyncio.TimeoutError:
        logger.warning("map: the tracker of %s did not answer in %ss",
                       project_id, TRACKER_TIMEOUT_SECONDS)
        return TasksSlice(_no_tasks(ReasonCode.TIMEOUT), ReasonCode.TIMEOUT)
    if not answer.get("success"):
        logger.warning("map: the tracker of %s refused: %s", project_id,
                       _logged(answer.get("error") or answer.get("output")))
        refusal = _public_refusal(answer)
        if not refusal:
            # An answer with no words at all is not a refusal but a lost one:
            # "the tracker refused" would be a guess about a database nobody read.
            return TasksSlice(_no_tasks(ReasonCode.INVALID_ANSWER), ReasonCode.INVALID_ANSWER)
        return TasksSlice(_no_tasks(ReasonCode.TRACKER_REFUSED, refusal),
                          ReasonCode.TRACKER_REFUSED)
    try:
        issues = _issues(answer)
    except HTTPException:
        logger.warning("map: the tracker of %s answered without a task list", project_id)
        return TasksSlice(_no_tasks(ReasonCode.INVALID_ANSWER), ReasonCode.INVALID_ANSWER)
    # Defense in depth, not discovery isolation: the local database may have
    # been populated with issues belonging to a different project.
    prefix = f"{project_id}-"
    if any(not str(issue.get("id") or "").startswith(prefix) for issue in issues):
        return TasksSlice(_no_tasks(ReasonCode.FOREIGN_TRACKER), ReasonCode.FOREIGN_TRACKER)
    statuses = {issue.get("id"): issue.get("status") for issue in issues}
    mapped = [_task(issue, statuses) for issue in issues]
    # Oldest first: a task keeps its place on the map as newer ones arrive.
    mapped.sort(key=lambda task: (task.get("created_at") or "", task.get("id") or ""))
    items = [{name: task.get(name) for name in TASK_FIELDS} for task in mapped]
    return TasksSlice({
        "available": True,
        "reason": None,
        "reason_code": None,
        # Which folder these tasks were read from: the project's own space or
        # the workspace a one-user server works in.
        "source": source,
        "items": items[:TASKS_LIMIT],
        "total": len(items),
        "truncated": len(items) > TASKS_LIMIT,
        # Over every task of the tracker, not over the shown items.
        "counts": _counts(mapped),
    })


def _chats(space: Any, project_id: str) -> dict[str, Any]:
    """The chats of the project: which work now, which wait for the user.

    ``conversation_views`` gives every chat of the space (its metadata copied,
    its message list a shallow copy of references); the title is the user's,
    or the first words of the chat's first user message, as the rail shows it.
    Each chat also carries the last steps of its work and the typed links to
    the tasks of this project's plan (:func:`_activity`): what the chat did,
    never what a tool was given or returned.
    """
    manager = getattr(space, "context_manager", None)
    unavailable = {
        "available": False,
        "reason": REASON_TEXT[ReasonCode.NO_CHATS],
        "reason_code": ReasonCode.NO_CHATS.value,
        "items": [],
        "total": 0,
        "truncated": False,
        "counts": {"active": 0, "awaiting_approval": 0},
    }
    if manager is None:
        return unavailable
    try:
        views = manager().conversation_views()
    except Exception:  # noqa: BLE001 - a map without chats is still a map
        logger.warning("map: the chats of %s could not be listed", project_id)
        return unavailable
    awaiting: Dict[str, list] = {}
    of_approvals = getattr(space, "awaiting_approval", None)
    if callable(of_approvals):
        try:
            awaiting = of_approvals() or {}
        except Exception:  # noqa: BLE001
            awaiting = {}
    turns = getattr(space, "turns", None)
    items: List[dict[str, Any]] = []
    for view in views or []:
        if not isinstance(view, dict):
            continue
        metadata = view.get("metadata") or {}
        if (metadata.get("project_id") or None) != project_id:
            continue
        chat_id = view.get("id")
        if not chat_id:
            continue
        try:
            title = conversation_title(view)
        except Exception:  # noqa: BLE001 - the title is never worth a failed map
            title = metadata.get("title") or chat_id
        running = False
        if turns is not None:
            try:
                running = bool(turns.is_running(chat_id))
            except Exception:  # noqa: BLE001
                running = False
        activity, _, links, links_total, link_counts = _activity(
            space, chat_id, project_id, running=running
        )
        # Who and what works on this chat right now: the executors of its
        # orchestrate book and the sub-agents its own trace shows. Both are
        # bounded, payload-free names, so a desk of the office tells a person
        # what happens on it without opening the chat's detail.
        subagents = _book_subagents(metadata) + _trace_subagents(activity)
        items.append(
            {
                "chat_id": chat_id,
                "title": title,
                "updated_at": view.get("updated_at") or metadata.get("updated_at"),
                "active": running,
                "awaiting_approval": bool(awaiting.get(chat_id)),
                "task_links": links,
                "task_links_total": links_total,
                "task_link_counts": link_counts,
                # The newest public step: the action the desk is doing.
                "last_step": _last_step(activity),
                # Its sub-agents, newest first, and how many of them work now.
                "subagents": subagents[:SUBAGENTS_LIMIT],
                "active_agents": sum(
                    1 for entry in subagents if entry.get("status") == "running"
                ),
            }
        )
    # The running chats above the idle ones; newest first; the id breaks a tie.
    items.sort(key=lambda item: str(item["chat_id"]))
    items.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
    items.sort(key=lambda item: not item["active"])
    return {
        "available": True,
        "reason": None,
        "reason_code": None,
        "items": items[:CHATS_LIMIT],
        "total": len(items),
        "truncated": len(items) > CHATS_LIMIT,
        "counts": {
            "active": sum(item["active"] for item in items),
            "awaiting_approval": sum(item["awaiting_approval"] for item in items),
        },
    }


def _step_titles(steps: Any) -> List[str]:
    """The last :data:`STEPS_LIMIT` titles of *steps*, normalized and bounded.

    A step of a live trace is a dict and one of a turn's ``recent_steps`` a
    string; only the title leaves this function - never a subtitle, a body or
    a payload - with its whitespace collapsed and cut to
    :data:`STEP_TITLE_LIMIT` characters.
    """
    titles: List[str] = []
    for entry in steps or []:
        title = entry.get("title") if isinstance(entry, dict) else entry
        if not isinstance(title, str):
            continue
        text = " ".join(title.split())
        if not text:
            continue
        titles.append(text[:STEP_TITLE_LIMIT])
    return titles[-STEPS_LIMIT:]


def _stored_trace(messages: List[Any]) -> List[Any]:
    """The newest nonempty stored trace of the conversation, or an empty list."""
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        metadata = message.get("metadata") or {}
        trace = metadata.get("trace") or normalize_steps(metadata.get("trace_events")) or []
        if isinstance(trace, list) and trace:
            return trace
    return []


def _no_link_counts() -> dict[str, int]:
    """No task of this project's plan is known to the chat."""
    return {TURN_RELATION: 0, PLAN_RELATION: 0}


def _task_links(
    plan: Optional[dict[str, Any]], project_id: str
) -> tuple[List[dict[str, str]], int, dict[str, int]]:
    """The plan's tasks of this project as typed links; the counts before the bound.

    Only a task id that carries the project's own prefix is a link: a plan that
    names a task of another project (or a free-form id) never reaches the map.
    The relation says whether this turn touched the task, never what the task
    says - no title, description or note of a task leaves here.

    The third answer counts the unique valid task ids of each relation over the
    whole plan, before the :data:`TASK_LINKS_LIMIT` bound: a link is counted
    once, under its stronger relation, whatever the bound shows.
    """
    prefix = f"{project_id}-"
    by_id: Dict[str, dict[str, str]] = {}
    for task in (plan or {}).get("tasks") or []:
        task_id = task.get("id") if isinstance(task, dict) else None
        if not isinstance(task_id, str) or not task_id.startswith(prefix) or len(task_id) <= len(prefix):
            continue
        relation = TURN_RELATION if task.get("turn") is True else PLAN_RELATION
        current = by_id.get(task_id)
        if current is None or relation == TURN_RELATION:
            by_id[task_id] = {
                "task_id": task_id,
                "relation": relation,
            }
    links = list(by_id.values())
    counts = _no_link_counts()
    for link in links:
        counts[link["relation"]] += 1
    return links[:TASK_LINKS_LIMIT], len(links), counts


def _reported_activity(value: Any) -> dict[str, Any]:
    """The live activity a turn reports, with every item re-normalized here.

    The turn's ``recent_activity`` already projects its trace; the map checks
    the shape again so an unknown turn can never widen the contract - its
    contexts and each item's ``context_id`` included. The total is the turn's
    own count before its bound, never smaller than what is shown.
    """
    if isinstance(value, dict):
        return public_activity(value)
    return public_activity(value if isinstance(value, list) else [])


def _live_activity(
    turn: Any, project_id: str
) -> tuple[dict[str, Any], List[str], List[dict[str, str]], int, dict[str, int]]:
    """What a running turn did so far, read through its public methods only."""
    activity = getattr(turn, "recent_activity", None)
    shown = _reported_activity(activity() if callable(activity) else None)
    recent = getattr(turn, "recent_steps", None)
    steps = _step_titles(recent() if callable(recent) else [])
    snapshot = getattr(turn, "plan_snapshot", None)
    links, total, counts = _task_links(snapshot() if callable(snapshot) else None, project_id)
    return shown, steps, links, total, counts


def _stored_activity(
    manager: Any, chat_id: str, project_id: str
) -> tuple[dict[str, Any], List[str], List[dict[str, str]], int, dict[str, int]]:
    """What an idle chat's newest stored turn and plan hold, from one read."""
    snapshot = manager.get_context_messages(chat_id, limit=40)
    messages = list((snapshot or {}).get("messages") or [])
    trace = _stored_trace(messages)
    links, total, counts = _task_links(latest_plan(messages), project_id)
    return public_activity(trace), _step_titles(trace), links, total, counts


def _activity(
    space: Any, chat_id: str, project_id: str, *, running: bool
) -> tuple[dict[str, Any], List[str], List[dict[str, str]], int, dict[str, int]]:
    """A chat's latest steps and task links; none of them worth a failed map.

    A running chat is read from its live turn (``recent_steps`` and the live
    plan snapshot of its board) - the live plan *replaces* the stored one, so
    the turn flags of two different turns are never mixed. An idle chat is
    read from its newest stored trace and the plan its messages left. Any
    trouble reading either is logged and answered as "no activity": the map
    of a project must not fail because one chat's history could not be read.
    """
    try:
        if running:
            turns = getattr(space, "turns", None)
            active = turns.get(chat_id) if turns is not None else None
            if active is not None:
                return _live_activity(active[0], project_id)
        manager = getattr(space, "context_manager", None)
        if callable(manager):
            return _stored_activity(manager(), chat_id, project_id)
    except Exception:  # noqa: BLE001 - activity is a convenience, never a failure
        logger.debug("map: no activity for a chat of %s", project_id, exc_info=True)
    return public_activity([]), [], [], 0, _no_link_counts()


def _modified(mtime: Any) -> Optional[str]:
    if not isinstance(mtime, (int, float)):
        return None
    try:
        moment = datetime.fromtimestamp(float(mtime), timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _file_counts(items: List[dict[str, Any]]) -> dict[str, int]:
    return {kind: sum(item["kind"] == kind for item in items) for kind in FILE_KINDS}


def _no_files(code: ReasonCode) -> dict[str, Any]:
    return {"available": False, "reason": REASON_TEXT[code], "reason_code": code.value,
            # Nothing was read, so nothing names a place it was read from.
            "source": None,
            "note": None,
            "items": [], "total": 0, "truncated": False,
            "counts": _file_counts([])}


def _visible(entries: List[Any]) -> List[dict[str, Any]]:
    """The entries a map may show: a named file, never tool state or a dot entry."""
    shown: List[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        # Tools keep their state in hidden folders; they are not the project's files.
        if not name or name.startswith("."):
            continue
        shown.append(entry)
    return shown


def _listing(
    entries: List[dict[str, Any]], *, source: str, note: Optional[str] = None
) -> dict[str, Any]:
    """The files section of one folder: its entries, and where they were read."""
    items = []
    for entry in _visible(entries):
        name = str(entry.get("name") or "")
        kind = entry.get("kind") if entry.get("kind") in FILE_KINDS else "other"
        items.append(
            {
                "name": name,
                # Relative to the project's space: never an absolute path, never a link's target.
                "path": entry.get("path") or name,
                "kind": kind,
                "size": entry.get("size") if kind == "file" else None,
                "modified": _modified(entry.get("mtime")),
            }
        )
    return {
        "available": True,
        "reason": None,
        "reason_code": None,
        # Which folder this is: the project's own space, a chat's space, or the
        # workspace a one-user server works in.
        "source": source,
        # One sentence for a person: why these files, when it is not the
        # project's own space that was read. Never a path.
        "note": note,
        "items": items[:FILES_LIMIT],
        "total": len(items),
        "truncated": len(items) > FILES_LIMIT,
        # Over every entry, not over the shown items.
        "counts": _file_counts(items),
    }


def _file_sources(space: Any, project_id: str, chats: List[str]) -> List[tuple[str, Path, Optional[str]]]:
    """Where this project's files can be, best first: source, folder and note.

    The project's own space is what the map shows when it keeps one. Two more
    places are where a project's work really is, and a map that answered "0
    files" without looking there would be false:

    * a chat's own space - with chat spaces on, the chats of a project work in
      spaces of their own, so a project's own space can stay empty;
    * the workspace - a server without per-project spaces works in one folder,
      and that folder is the project's.

    Only this user's own spaces are ever named: a chat is looked at only after
    it was listed as a chat of *this* project, and the workspace is offered
    only where the server keeps no per-project space at all. A folder on
    another machine (a device's working directory) is not a folder this server
    can read, so it is not offered.
    """
    found: List[tuple[str, Path, Optional[str]]] = []
    directory = _project_space(space, project_id)
    if directory is not None:
        found.append((SOURCE_PROJECT, directory, None))
    for chat_id in chats[:FILES_CHATS_LOOKED_AT]:
        # The map creates nothing: a chat's space that does not exist yet is
        # not a place files are, so it is not offered as one.
        chat = _readable_directory(_chat_space(space, project_id, chat_id))
        if chat is not None:
            found.append((SOURCE_CHAT, chat, CHAT_FILES_NOTE))
    workspace = _readable_directory(_workspace(space))
    if workspace is not None:
        found.append((SOURCE_WORKSPACE, workspace, WORKSPACE_FILES_NOTE))
    return found


async def _list_folder(directory: Path) -> Optional[List[dict[str, Any]]]:
    """The entries of *directory*, or None when it cannot be read now.

    The folder is listed by the same code the files page uses, off the event
    loop and under the map's own deadline.
    """
    try:
        listing = await asyncio.wait_for(
            asyncio.to_thread(list_folder, directory, ""), FOLDER_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        raise
    except Exception:  # noqa: BLE001 - gone meanwhile, refused: no files, not a 500
        return None
    entries = listing.get("entries") if isinstance(listing, dict) else None
    return list(entries) if isinstance(entries, list) else None


async def _read_directory(directory: Path) -> tuple[Optional[ReasonCode], List[Any]]:
    """List one folder for the map: its entries, or the typed reason it was not read.

    A missing folder is not an error - nothing was written there yet - and it
    answers an empty list, so the caller can tell "nothing there" from "could
    not look".
    """
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        return None, []
    except OSError:
        return ReasonCode.UNREADABLE, []
    if not stat.S_ISDIR(info.st_mode):
        return ReasonCode.NOT_A_FOLDER, []
    try:
        entries = await _list_folder(directory)
    except asyncio.TimeoutError:
        return ReasonCode.FILES_TIMEOUT, []
    if entries is None:
        return ReasonCode.UNREADABLE, []
    return None, entries


async def _files(space: Any, project_id: str, chats: Optional[List[str]] = None) -> dict[str, Any]:
    """The top level of the project's files: what is on disk, and where from.

    The project's own space is read first. When it holds nothing visible (or
    does not exist yet) the places its work really is are tried in turn, and
    the answer says which one it read - a person never sees "0 files" while
    the work sits in a chat's space or in the workspace.
    """
    sources = _file_sources(space, project_id, list(chats or []))
    if not sources:
        return _no_files(ReasonCode.NO_SPACE)
    # Why the project's *own* space was not read, when it was not: another
    # folder that cannot be read is not this project's answer.
    reason: Optional[ReasonCode] = None
    empty: Optional[dict[str, Any]] = None
    for source, directory, note in sources:
        code, entries = await _read_directory(directory)
        if code is not None:
            if source == SOURCE_PROJECT and reason is None:
                reason = code
            continue
        if _visible(entries):
            return _listing(entries, source=source, note=note)
        # A readable but empty folder: an honest zero, kept until a later place
        # is found to hold the work this project is doing.
        if empty is None:
            empty = _listing([], source=source, note=note)
    if reason is not None:
        return _no_files(reason)
    if empty is not None:
        return empty
    return _no_files(ReasonCode.NO_SPACE)


def _files_url(space: Any, project_id: str, chats: List[str]) -> Optional[str]:
    """Where the files page opens this project's space, when it can.

    The files page opens a chat's space by ``context`` and reaches the other
    spaces of that chat by a path's first name (``project``), so the project's
    space is reachable through one of its chats - and only when this server
    keeps a space per project.
    """
    if not chats or _project_space(space, project_id) is None:
        return None
    return f"/files?context={quote(chats[0], safe='')}&path=project"


def _detail_text(value: Any, limit: int) -> str:
    """*value* as one bounded line, or "" when it is not text."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _detail_id(value: Any) -> Optional[str]:
    """*value* as a safe id, or None: the allowlist every id of a detail meets."""
    text = value.strip() if isinstance(value, str) else ""
    return text if _DETAIL_ID.fullmatch(text) else None


def _detail_number(value: Any) -> Optional[float]:
    """A finite nonnegative number (never a bool), or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


def _detail_kind(metadata: dict[str, Any]) -> Optional[str]:
    """The public kind a stored message is tagged with, or None."""
    for candidate in (metadata.get("kind"), metadata.get("type")):
        if isinstance(candidate, str) and candidate in _DETAIL_KINDS:
            return _DETAIL_KINDS[candidate]
    return None


def _detail_message(entry: Any, position: int) -> Optional[dict[str, Any]]:
    """One stored message as the detail may show it, or None.

    Only the role, the moment, the tagged kind, the already-sanitized preview
    and whether an image is attached are read; the message's own metadata - a
    raw trace, an agent input - never leaves here as such.
    """
    if not isinstance(entry, dict):
        return None
    metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
    role = entry.get("role")
    known_role = role if role in _DETAIL_ROLES else None
    item: dict[str, Any] = {
        "id": _detail_id(metadata.get("message_id")) or f"message:{position}",
        "role": known_role or "other",
        "time": _detail_text(entry.get("timestamp"), DETAIL_TIME_LIMIT) or None,
        "kind": None,
        "preview": "",
        "has_image": False,
    }
    if known_role is None:  # a message this contract does not know: no content
        return item
    item["kind"] = _detail_kind(metadata)
    item["preview"] = _detail_text(entry.get("preview"), DETAIL_PREVIEW_LIMIT)
    item["has_image"] = bool(entry.get("has_image"))
    turn_id = _detail_id(metadata.get("turn_id"))
    if turn_id is not None:
        item["turn_id"] = turn_id
    return item


def _detail_section(items: List[dict[str, Any]], total: int, cap: int) -> dict[str, Any]:
    """The newest *cap* items of a section, with its honest total."""
    total = max(total, len(items))
    shown = items[-cap:] if cap >= 0 else list(items)
    return {"items": shown, "total": total, "truncated": total > len(shown)}


def _run_item(entry: dict[str, Any], context_id: str, ordinal: int) -> dict[str, Any]:
    """One stored run as the detail may show it.

    An explicit ``turn_id`` names the run stably; a record stored before turn
    ids existed falls back to its conversation, its ordinal and its start.
    Only a boolean says whether the run failed - never the error's text.
    """
    turn_id = _detail_id(entry.get("turn_id"))
    start = _detail_number(entry.get("start_time"))
    if turn_id is not None:
        run_id = f"turn:{turn_id}"
    else:
        stamp = "%g" % start if start is not None else "na"
        run_id = f"legacy:{context_id}:{ordinal}:{stamp}"
    end = _detail_number(entry.get("end_time"))
    duration = (
        int(round((end - start) * 1000))
        if start is not None and end is not None and end >= start
        else None
    )
    failed = bool(entry.get("has_error"))
    return {
        "id": run_id,
        "turn_id": turn_id,
        # The conversation the run belongs to: the execution's own when the
        # record names one, the chat's otherwise. Never a task: a run carries
        # none, and a task is a link of the plan, not of the run.
        "context_id": _detail_id(entry.get("context_id")) or _detail_id(context_id),
        "agent": _detail_text(entry.get("agent_name"), DETAIL_AGENT_LIMIT) or "unknown",
        "status": "failed" if failed else ("done" if end is not None else "running"),
        "start_time": start,
        "end_time": end,
        "duration_ms": duration,
        "error": failed,
    }


def _detail_runs(snapshot: dict[str, Any], context_id: str) -> tuple[List[dict[str, Any]], int]:
    """Every stored run of a chat, chronological, and how many the chat holds."""
    entries = snapshot.get("executions") if isinstance(snapshot.get("executions"), list) else []
    total = snapshot.get("count")
    if isinstance(total, bool) or not isinstance(total, int) or total < len(entries):
        total = len(entries)
    offset = total - len(entries)
    runs: List[dict[str, Any]] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        run = _run_item(entry, context_id, offset + index)
        if run["id"] in seen:  # a repeated turn id names one run only once
            continue
        seen.add(run["id"])
        runs.append(run)
    runs.sort(key=lambda run: (run["start_time"] is None, run["start_time"] or 0.0))
    return runs, total


def _trace_steps(metadata: dict[str, Any]) -> List[Any]:
    """The stored trace of a message, in its current or its pre-``Step`` form."""
    trace = metadata.get("trace")
    if isinstance(trace, list):
        return trace
    events = metadata.get("trace_events")
    return normalize_steps(events) if isinstance(events, list) else []


def _public_steps(trace: List[Any]) -> List[tuple[dict[str, Any], Any]]:
    """Each real step of *trace* as its public item and its raw parent id.

    Every step passes through :func:`public_activity` - the same strict
    projector the map's activity uses - so a title, a summary, a file ref or a
    timing here is exactly as bounded and as payload-free as there.
    """
    steps: List[tuple[dict[str, Any], Any]] = []
    for step in trace:
        if not isinstance(step, dict):
            continue
        public = public_activity([step])
        items = public.get("items") or []
        if not items:
            continue
        steps.append((items[-1], step.get("parent_id")))
    return steps


def _message_operations(metadata: dict[str, Any], execution_id: str) -> List[dict[str, Any]]:
    """The operations one assistant message's own trace records."""
    steps = _public_steps(_trace_steps(metadata))
    included = {item["id"] for item, _ in steps}
    operations: List[dict[str, Any]] = []
    seen: set[str] = set()
    for item, raw_parent in steps:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        parent_id = _detail_id(raw_parent)
        operations.append({
            "id": item["id"],
            "execution_id": execution_id,
            # A parent is named only when it is one of the steps shown here.
            "parent_id": parent_id if parent_id in included and parent_id != item["id"] else None,
            "kind": item["kind"],
            "title": item["title"],
            "status": item["status"],
            "at_ms": item["at_ms"],
            "duration_ms": item["duration_ms"],
            "files": item["files"],
            "summary": item["summary"],
        })
    return operations


def _message_run(execution_id: str, turn_id: Optional[str], metadata: dict[str, Any],
                 context_id: str) -> dict[str, Any]:
    """A run record for an assistant message whose own run is not in the window.

    A legacy trace names no turn; its message is the only honest owner of its
    operations, so the message itself becomes the run (``message:<id>``).
    """
    return {
        "id": execution_id,
        "turn_id": turn_id,
        # The chat the run belongs to, so a fallback run reads like a stored one.
        "context_id": _detail_id(context_id),
        "agent": _detail_text(metadata.get("agent"), DETAIL_AGENT_LIMIT) or "unknown",
        "status": "done",
        "start_time": None,
        "end_time": None,
        "duration_ms": None,
        "error": False,
    }


def _chat_detail(messages_snapshot: dict[str, Any], executions_snapshot: dict[str, Any],
                 context_id: str) -> dict[str, Any]:
    """The safe messages, runs and operations of one chat, each bounded.

    Operations are read from an assistant message's stored trace only, and are
    tied to a run by that message's own explicit ``turn_id`` - or, when it has
    none, by the message's own fallback run. A run is never guessed from a
    timing or a neighbour.
    """
    runs, runs_total = _detail_runs(executions_snapshot, context_id)
    runs_by_id = {run["id"]: run for run in runs}
    entries = messages_snapshot.get("messages") if isinstance(messages_snapshot.get("messages"), list) else []
    total = messages_snapshot.get("count")
    if isinstance(total, bool) or not isinstance(total, int) or total < len(entries):
        total = len(entries)
    offset = total - len(entries)

    messages: List[dict[str, Any]] = []
    operations: List[dict[str, Any]] = []
    seen_operations: set[str] = set()
    for index, entry in enumerate(entries):
        item = _detail_message(entry, offset + index)
        if item is None:
            continue
        messages.append(item)
        if item["role"] != "assistant" or not isinstance(entry, dict):
            continue
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        if not _trace_steps(metadata):
            continue
        turn_id = _detail_id(metadata.get("turn_id"))
        # Only an explicit turn id joins a message to a run; a legacy message
        # owns its trace through a run of its own, never through a guessed one.
        execution_id = f"turn:{turn_id}" if turn_id is not None else f"message:{item['id']}"
        if execution_id not in runs_by_id:
            runs_by_id[execution_id] = _message_run(execution_id, turn_id, metadata, context_id)
            runs.append(runs_by_id[execution_id])
        for operation in _message_operations(metadata, execution_id):
            if operation["id"] in seen_operations:  # one operation id, one row
                continue
            seen_operations.add(operation["id"])
            operations.append(operation)

    operations_total = len(operations)
    shown_operations = operations[-DETAIL_OPERATIONS_LIMIT:]
    kept_operations = {operation["id"] for operation in shown_operations}
    for operation in shown_operations:
        if operation["parent_id"] is not None and operation["parent_id"] not in kept_operations:
            operation["parent_id"] = None

    runs.sort(key=lambda run: (run["start_time"] is None, run["start_time"] or 0.0))
    shown_runs = runs[-DETAIL_EXECUTIONS_LIMIT:]
    shown_run_ids = {run["id"] for run in shown_runs}
    # Every operation names a run the answer holds, even one older than the window.
    for operation in shown_operations:
        run = runs_by_id.get(operation["execution_id"])
        if run is not None and run["id"] not in shown_run_ids:
            shown_runs.append(run)
            shown_run_ids.add(run["id"])
    shown_runs.sort(key=lambda run: (run["start_time"] is None, run["start_time"] or 0.0))
    runs_total = max(runs_total, len(runs))

    return {
        "messages": _detail_section(messages, total, DETAIL_MESSAGES_LIMIT),
        "executions": {
            "items": shown_runs,
            "total": runs_total,
            "truncated": runs_total > len(shown_runs),
        },
        "operations": {
            "items": shown_operations,
            "total": operations_total,
            "truncated": operations_total > len(shown_operations),
        },
    }


def register_map_routes(api: APIRouter, current_space: Any,
                        build: Optional[Callable[[], dict[str, Any]]] = None,
                        current_user: Any = None) -> None:
    """Mount the map route on *api*; it resolves the space itself.

    *build* returns the build identity the server read at startup (a dict from
    :func:`web_chat.build_info.read_build_info`); without it the map reads the
    checkout itself, once per process.

    Карта проекта — админская поверхность: с *current_user* оба маршрута
    ``/api/projects/{id}/map*`` отвечают не-админу ``403``.
    """
    read_build = build or _build_info
    target = api
    if current_user is not None:
        def require_admin(user: Any = Depends(current_user)) -> Any:
            if not getattr(user, "is_admin", False):
                raise HTTPException(status_code=403, detail="Map is available to admins only.")
            return user

        target = APIRouter(dependencies=[Depends(require_admin)])

    @target.get("/api/projects/{project_id}/map")
    async def project_map(
        project_id: str,
        space: Any = Depends(current_space),
        if_none_match: Optional[str] = Header(default=None, alias="If-None-Match"),
    ) -> Response:
        """One project as the visual GRID draws it; 404 for a project not of this space."""
        if not SPACE_ID.fullmatch(project_id) or not space.project_exists(project_id):
            raise HTTPException(status_code=404, detail="Project not found")
        store = space.project_store
        project = store.get(project_id)
        if project is None:  # deleted between the two reads
            raise HTTPException(status_code=404, detail="Project not found")
        # The chats are read first: the files section needs the project's own
        # chats to know where its work is when its own space holds nothing.
        chats = _chats(space, project_id)
        tasks, files = await asyncio.gather(
            _tasks(space, project_id),
            _files(space, project_id, [item["chat_id"] for item in chats["items"]]),
        )
        payload = {
            "project": _project_payload(project),
            "path": _ancestors(store, project),
            "children": _children(store, project_id),
            "server": _public_build(read_build()),
            "tasks": tasks.payload,
            "chats": chats,
            "files": files,
            "files_url": _files_url(space, project_id, [item["chat_id"] for item in chats["items"]]),
        }
        body = _canonical(payload)
        etag = _etag_of(body)
        # One user's map: no shared cache keeps it, and every use revalidates.
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if _matches(if_none_match, etag):
            return Response(status_code=304, headers=headers)
        return Response(content=body, media_type="application/json", headers=headers)

    @target.get("/api/projects/{project_id}/map/chats/{chat_id}")
    async def project_chat_detail(
        project_id: str,
        chat_id: str,
        space: Any = Depends(current_space),
        if_none_match: Optional[str] = Header(default=None, alias="If-None-Match"),
    ) -> Response:
        """One chat of a project: its messages, its runs and their operations.

        The map stays one lightweight read; this detail is asked for only when
        a chat is selected. A chat of another project - or of the user's other
        space - is not found at all. Nothing raw is answered: a message is a
        role, a moment, a tagged kind and a sanitized preview, a run carries no
        error text, and an operation is a bounded, payload-free trace step.
        """
        if not SPACE_ID.fullmatch(project_id) or not space.project_exists(project_id):
            raise HTTPException(status_code=404, detail="Project not found")
        manager = getattr(space, "context_manager", None)
        if manager is None:
            raise HTTPException(status_code=404, detail="Chat not found")
        manager = manager()
        try:
            views = manager.conversation_views()
        except Exception:  # noqa: BLE001 - an unreadable chat is not shown
            logger.warning("map: the chats of %s could not be listed", project_id)
            raise HTTPException(status_code=404, detail="Chat not found")
        view = next(
            (
                candidate for candidate in views or []
                if isinstance(candidate, dict)
                and candidate.get("id") == chat_id
                and (candidate.get("metadata") or {}).get("project_id") == project_id
            ),
            None,
        )
        if view is None:  # a foreign, deleted or misnamed chat is never read
            raise HTTPException(status_code=404, detail="Chat not found")
        messages = manager.get_context_messages(
            chat_id,
            limit=DETAIL_MESSAGES_LIMIT,
            preview_limit=DETAIL_PREVIEW_LIMIT,
            include_full=False,
        )
        executions = manager.get_context_executions(
            chat_id,
            limit=DETAIL_EXECUTIONS_LIMIT,
            preview_limit=0,
            include_full=False,
        )
        if not isinstance(messages, dict) or not isinstance(executions, dict):
            raise HTTPException(status_code=404, detail="Chat not found")
        try:
            title = conversation_title(view)
        except Exception:  # noqa: BLE001 - the title is never worth a failed detail
            title = (view.get("metadata") or {}).get("title") or chat_id
        payload = {
            "chat": {
                "id": chat_id,
                "title": title,
                "href": f"/?conversation={quote(str(chat_id), safe='')}",
            },
            **_chat_detail(messages, executions, chat_id),
        }
        body = _canonical(payload)
        etag = _etag_of(body)
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if _matches(if_none_match, etag):
            return Response(status_code=304, headers=headers)
        return Response(content=body, media_type="application/json", headers=headers)

    if target is not api:
        api.include_router(target)
