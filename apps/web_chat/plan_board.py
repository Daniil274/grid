"""The plan of a conversation, as one live step of the turn's trace.

A coordinator creates its plan in the task tracker (``beads_plan``) and its
agents take, update and close the tasks. The board follows those calls as the
trace sees them - arguments and results, never a query of its own - and keeps
a single ``plan`` step up to date: every task with its state and what it waits
for. The step is part of the trace, so it streams to every viewer, replays to
a page that attaches late and is stored with the answer.

A turn starts from the plan the conversation's last plan step left, so work on
tasks planned earlier shows on the board of the turn that does it. The board
appears in a turn once one of its tasks changes or a plan is created. Each task
says whether this turn touched it (``turn``) - planned, created, claimed,
updated, closed or reported on - so the card can show the request's own share
of the plan beside the whole of it.

Every task on the board carries the details the tracker holds for it: the
brief (``description``) and how to tell it is done (``acceptance``) it was
planned with, the ``notes`` its updates added, the ``close_reason`` its close
gave and the ``report`` of the orchestrate run on it - what the run did and
cost, and the text it answered with once it completed - each only when a call
the trace saw actually brought it, else its honest missing state.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from web_chat.trace import Step, StepKind, TraceRecorder

#: Task states the board shows. ``ready`` and ``waiting`` are open tasks with
#: and without unfinished dependencies.
CLOSED = "closed"
IN_PROGRESS = "in_progress"
STATES = ("ready", "waiting", IN_PROGRESS, "blocked", CLOSED)

#: Tools whose calls change the plan. ``orchestrate`` and ``Agent`` report on
#: a task their init_tools named, and carry a claim only as a typed receipt.
TRACKED_TOOLS = frozenset({
    "beads_plan", "beads_create", "beads_update", "beads_close", "beads_dep",
    "orchestrate", "Agent",
})


def _data(value: Any) -> Any:
    """A JSON tool argument or result as data; None when it is not JSON."""
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


#: What ``bd create`` prints without ``--json`` - the text beads_create returns:
#: "✓ Created issue: grid-a1b — Fix the build".
_CREATED = re.compile(r"Created issue:\s+(?P<id>[\w.-]+)(?:\s+[—–-]\s+(?P<title>[^\n]+))?")


def _created(output: Any) -> Optional[dict[str, Any]]:
    """The id and title of the task a beads_create call made; None when it says none."""
    result = _data(output)
    if isinstance(result, dict):
        return result if isinstance(result.get("id"), str) else None
    match = _CREATED.search(output) if isinstance(output, str) else None
    return {"id": match["id"], "title": (match["title"] or "").strip()} if match else None


def _failed(output: Any) -> bool:
    """Whether a tracker tool answered with an error instead of a result.

    A typed answer says so itself: ``isError`` is the contract. The ❌ prefix
    is only the legacy shape of tools that still speak plain text; it is not
    what a caller decides on when a typed payload exists.
    """
    data = _data(output)
    if isinstance(data, dict) and "isError" in data:
        return data.get("isError") is True
    if isinstance(output, str) and output.lstrip().startswith("❌"):
        return True
    return isinstance(data, dict) and bool(data.get("error"))


def claim_receipt(answer: Any) -> Optional[dict[str, Any]]:
    """The typed claim receipt the *host* holds, or None.

    A claim is ownership, so it needs a receipt, not prose: the answer must say
    ``isError: false`` explicitly and name the tracker tool, the task and the
    state it confirmed. Two shapes are read, both of them the host's own: one
    receipt the runtime holds in its hand (``{"tool": "beads_update", ...}``),
    or an answer carrying them under ``receipts`` (or a single ``receipt``).

    What this never reads is a model's text. A receipt without a tool is not
    taken either - that is anyone's JSON, and a receipt is only worth something
    when it says which tool produced it.
    """
    data = _data(answer)
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("tool"), str):
        # The runtime's own receipt, already unwrapped.
        candidates: list[Any] = [data]
    else:
        if data.get("isError") is not False:
            return None
        receipts = data.get("receipts")
        if isinstance(receipts, list):
            candidates = receipts
        else:
            single = data.get("receipt")
            candidates = [single] if isinstance(single, dict) else []
    for receipt in candidates:
        if not isinstance(receipt, dict) or receipt.get("isError") is not False:
            continue
        if receipt.get("tool") != "beads_update":
            continue
        bead_id = receipt.get("bead_id") or receipt.get("id")
        if isinstance(bead_id, str) and receipt.get("status") == IN_PROGRESS:
            return receipt
    return None


# What a report of an orchestrate run keeps: what it did and what it cost, and
# the answer of a run that completed - the plan step streams to every viewer
# on every change.
REPORT_FIELDS = ("status", "seconds", "model_calls", "tokens", "cost_usd", "model_key", "tier")

#: What ``orchestrate`` answers for a run that finished on its own: a failed or
#: timed-out one says why it stopped instead, with a partial text that is not
#: its result.
COMPLETED = "completed"


def _report(output: Any) -> Optional[dict[str, Any]]:
    """An orchestrate run's report as data; None when its result is not one.

    The run's ``final`` text counts as its result only when the run completed:
    the partial text a failed or timed-out run still hands is what it managed
    before stopping, not an answer that could pose as one.
    """
    result = _data(output)
    if not isinstance(result, dict):
        return None
    report = {name: result[name] for name in REPORT_FIELDS if name in result}
    final = result.get("final")
    if report.get("status") == COMPLETED and isinstance(final, str):
        report["final"] = final
    return report or None


def claimed_task_ids(arguments: Any) -> list[str]:
    """The task ids an orchestrate call claims through the init_tools it hands its agent."""
    args = _data(arguments)
    init_tools = _data(args.get("init_tools")) if isinstance(args, dict) else None
    ids: list[str] = []
    for call in init_tools if isinstance(init_tools, list) else []:
        params = call.get("parameters") if isinstance(call, dict) else None
        if not isinstance(params, dict) or call.get("name") != "beads_update":
            continue
        if params.get("claim") or params.get("status") == IN_PROGRESS:
            bead_id = params.get("bead_id")
            if isinstance(bead_id, str):
                ids.append(bead_id)
    return ids


def _text(value: Any) -> str:
    """A tracker text field as a string; empty when the call brought none."""
    return value if isinstance(value, str) else ""


def _details(source: dict[str, Any]) -> dict[str, Any]:
    """The details a task carries, from a source that may hold none of them.

    A source without a field (a task of an old plan step, a call whose
    arguments bring none) leaves it at its honest missing state: empty texts,
    ``None`` for a close reason or a report that was never seen.
    """
    close_reason = source.get("close_reason")
    report = source.get("report")
    return {
        "description": _text(source.get("description")),
        "acceptance": _text(source.get("acceptance")),
        "notes": _text(source.get("notes")),
        "priority": source.get("priority") if isinstance(source.get("priority"), int) else None,
        "type": _text(source.get("type")) or None,
        "close_reason": close_reason if isinstance(close_reason, str) and close_reason else None,
        "report": report if isinstance(report, dict) else None,
    }


def latest_plan(stored_messages: Iterable[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The newest plan snapshot among *stored_messages*; None when there is none.

    What a conversation's turns left in their messages' traces: the same plan
    a new turn continues (``PlanBoard.continuing``) and the chat's plan API
    (web_chat.server) answers with.
    """
    for message in reversed(list(stored_messages)):
        trace = (message.get("metadata") or {}).get("trace") or []
        plans = [step for step in trace if isinstance(step, dict) and step.get("kind") == StepKind.PLAN.value]
        if plans:
            return (plans[-1].get("plan") or {}) or None
    return None


def all_plans(stored_messages: Iterable[dict[str, Any]]) -> List[dict[str, Any]]:
    """Every plan snapshot among *stored_messages*, oldest first.

    A chat plans in rounds: a later snapshot continues the earlier ones but a
    task dropped from the newest snapshot was still planned by this chat.
    Naming a task's source chat therefore takes every snapshot, not just the
    newest (:func:`latest_plan` stays the board a new turn continues).
    """
    plans: List[dict[str, Any]] = []
    for message in stored_messages:
        if not isinstance(message, dict):
            continue
        trace = (message.get("metadata") or {}).get("trace") or []
        for step in trace:
            if isinstance(step, dict) and step.get("kind") == StepKind.PLAN.value:
                plan = step.get("plan") or {}
                if isinstance(plan, dict) and plan.get("tasks"):
                    plans.append(plan)
    return plans


def plan_task_ids(stored_messages: Iterable[dict[str, Any]]) -> tuple:
    """The ids every plan snapshot among *stored_messages* ever named, first-seen order."""
    seen: set[str] = set()
    task_ids: List[str] = []
    for plan in all_plans(stored_messages):
        for task in plan.get("tasks") or []:
            task_id = task.get("id") if isinstance(task, dict) else None
            if isinstance(task_id, str) and task_id not in seen:
                seen.add(task_id)
                task_ids.append(task_id)
    return tuple(task_ids)


class PlanBoard:
    """The tasks a conversation planned, kept as the turn's ``plan`` step."""

    def __init__(self, recorder: TraceRecorder, tasks: Iterable[dict[str, Any]] = ()) -> None:
        self._recorder = recorder
        self._step: Optional[Step] = None
        # By task id, in the order they were planned.
        self._tasks: dict[str, dict[str, Any]] = {}
        # The tasks this turn touched; a continued plan starts with none.
        self._turn: set[str] = set()
        for task in tasks:
            if isinstance(task, dict) and isinstance(task.get("id"), str):
                self._tasks[task["id"]] = {
                    "id": task["id"],
                    "key": task.get("key") or "",
                    "title": task.get("title") or task["id"],
                    "status": task.get("status") if task.get("status") in (IN_PROGRESS, "blocked", CLOSED) else "open",
                    "depends_on": [dep for dep in task.get("depends_on") or [] if isinstance(dep, str)],
                    **_details(task),
                }

    @classmethod
    def continuing(cls, recorder: TraceRecorder, stored_messages: Iterable[dict[str, Any]]) -> "PlanBoard":
        """A board that starts from the newest plan step among *stored_messages*."""
        plan = latest_plan(stored_messages)
        return cls(recorder, (plan or {}).get("tasks") or [])

    # -- what the trace saw ----------------------------------------------------
    def called(self, tool: str, arguments: Any) -> None:
        """A call started: nothing is shown yet.

        A claim in an ``orchestrate``'s init_tools is an *intent*, and an
        intent is not ownership: the executor may never start (its preparation
        can fail, its policy can refuse it), and a board that showed the task
        as in progress would report work nobody took. Ownership lands on the
        board only through :meth:`apply_receipt`, which accepts a typed claim
        receipt - never the prose of a completed agent.
        """
        return

    def finished(self, tool: str, arguments: Any, output: Any) -> None:
        """A tracker call answered: the board takes in what it changed."""
        if tool not in TRACKED_TOOLS or _failed(output):
            return
        args = _data(arguments)
        args = args if isinstance(args, dict) else {}
        changed = False
        if tool == "beads_plan":
            changed = self._planned(args, _data(output))
        elif tool in ("orchestrate", "Agent"):
            # A completed agent's answer is a report and its prose - the
            # model's, not the host's - so nothing in it proves a claim ran.
            # Only the report lands here; ownership arrives through
            # apply_receipt, called by the runtime that executed its own claim.
            changed = self._reported(arguments, output)
        elif tool == "beads_create":
            result = _created(output)
            if result is not None:
                self._tasks[result["id"]] = {
                    "id": result["id"], "key": "", "title": result.get("title") or args.get("title") or result["id"],
                    "status": "open", "depends_on": [],
                    **_details(args),
                }
                self._touch(result["id"])
                changed = True
        elif tool == "beads_update":
            changed = self._updated(args)
        elif tool == "beads_close":
            changed = self._closed(args)
        elif tool == "beads_dep":
            task = self._tasks.get(args.get("child_id"))
            parent = args.get("parent_id")
            if task is not None and isinstance(parent, str):
                if args.get("action") == "add" and parent not in task["depends_on"]:
                    task["depends_on"].append(parent)
                    changed = self._touch(task["id"]) or True
                elif args.get("action") == "remove" and parent in task["depends_on"]:
                    task["depends_on"].remove(parent)
                    changed = self._touch(task["id"]) or True
        if changed:
            self._publish()

    def _planned(self, args: dict[str, Any], result: Any) -> bool:
        ids = result.get("ids") if isinstance(result, dict) else None
        if not isinstance(ids, dict):
            return False
        for task in args.get("tasks") or []:
            if not isinstance(task, dict) or task.get("key") not in ids:
                continue
            key = task["key"]
            self._tasks[ids[key]] = {
                "id": ids[key],
                "key": key,
                "title": task.get("title") or key,
                "status": "open",
                # A key of this plan becomes its task's id; an id stays as it is.
                "depends_on": [ids.get(dep, dep) for dep in task.get("depends_on") or []],
                **_details(task),
            }
            self._touch(ids[key])
        return True

    def _updated(self, args: dict[str, Any]) -> bool:
        """A beads_update that answered: the state it set and the details it wrote."""
        task = self._tasks.get(args.get("bead_id")) if isinstance(args.get("bead_id"), str) else None
        if task is None:
            return False
        status = IN_PROGRESS if args.get("claim") else args.get("status")
        changed = self._set(args.get("bead_id"), status) | self._touch(task["id"])
        description = args.get("description")
        if isinstance(description, str) and description:
            # The tracker replaces the description a call brings; so does the board.
            task["description"] = description
            changed = True
        notes = args.get("notes")
        if isinstance(notes, str) and notes:
            # Notes add to what earlier updates noted, as the tracker keeps them.
            task["notes"] = f"{task['notes']}\n{notes}" if task["notes"] else notes
            changed = True
        return changed

    def _closed(self, args: dict[str, Any]) -> bool:
        """A beads_close that answered: the task is closed, with the reason given."""
        task = self._tasks.get(args.get("bead_id")) if isinstance(args.get("bead_id"), str) else None
        if task is None:
            return False
        reason = args.get("reason")
        changed = self._touch(task["id"])
        if isinstance(reason, str) and reason and task["close_reason"] != reason:
            task["close_reason"] = reason
            changed = True
        return self._set(args.get("bead_id"), CLOSED) or changed

    def _reported(self, arguments: Any, output: Any) -> bool:
        """An orchestrate that answered: its report lands on the one task its
        init_tools claim by id - a run over several tasks has one common report
        that is no single task's own, and lands on none of them. The free-text
        task is never searched for one."""
        report = _report(output)
        claimed = set(claimed_task_ids(arguments))
        if report is None or len(claimed) != 1:
            return False
        (bead_id,) = claimed
        task = self._tasks.get(bead_id)
        if task is None or task["report"] == report:
            return self._touch(bead_id) if task is not None else False
        task["report"] = report
        self._touch(bead_id)
        return True

    def apply_receipt(self, receipt: Any) -> bool:
        """Show a claim only when the *host* confirms it with a typed receipt.

        The entrypoint for a runtime that executed its own claim: it passes the
        receipt it holds - one receipt, or an answer carrying ``receipts`` (see
        :func:`claim_receipt`) - and the board takes the task as in progress.
        Nothing on the trace path reaches this: an ``Agent`` run's answer is
        prose and a report, and JSON a model wrote is not a receipt. An intent
        in ``init_tools``, however plausible, is not called here either.
        """
        receipt = claim_receipt(receipt)
        if receipt is None:
            return False
        bead_id = receipt.get("bead_id") or receipt.get("id")
        # Taking up a task already in progress still makes it this turn's.
        changed = self._set(bead_id, IN_PROGRESS) | self._touch(bead_id)
        if changed:
            self._publish()
        return changed

    def _touch(self, bead_id: Any) -> bool:
        """Count a known task as this turn's; True when it was not yet."""
        if not isinstance(bead_id, str) or bead_id not in self._tasks or bead_id in self._turn:
            return False
        self._turn.add(bead_id)
        return True

    def _set(self, bead_id: Any, status: Any) -> bool:
        task = self._tasks.get(bead_id) if isinstance(bead_id, str) else None
        if task is None or not isinstance(status, str) or task["status"] == status:
            return False
        task["status"] = status if status in (IN_PROGRESS, "blocked", CLOSED) else "open"
        return True

    # -- the step --------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """Every task with the state it shows, and the counts."""
        titles = {task_id: task["key"] or task["title"] for task_id, task in self._tasks.items()}
        tasks = []
        for task in self._tasks.values():
            waits_for = [dep for dep in task["depends_on"] if self._tasks.get(dep, {}).get("status") != CLOSED]
            state = task["status"]
            if state == "open":
                state = "waiting" if waits_for else "ready"
            tasks.append({
                **{name: task[name] for name in (
                    "id", "key", "title", "status", "depends_on",
                    "description", "acceptance", "notes", "priority", "type",
                    "close_reason", "report",
                )},
                "state": state,
                "waits_for": [titles.get(dep, dep) for dep in waits_for],
                "turn": task["id"] in self._turn,
            })
        counts = {state: sum(task["state"] == state for task in tasks) for state in STATES}
        return {"tasks": tasks, "counts": counts, "total": len(tasks)}

    def _publish(self) -> None:
        plan = self.snapshot()
        done, total = plan["counts"][CLOSED], plan["total"]
        fields = {
            "title": f"Plan · {done}/{total} done",
            "subtitle": f"{plan['counts'][IN_PROGRESS]} in progress · {plan['counts']['ready']} ready",
            "tone": "positive" if total and done == total else "neutral",
            "plan": plan,
        }
        if self._step is None:
            self._step = self._recorder.note(StepKind.PLAN, **fields)
        else:
            self._recorder.update(self._step, **fields)
