"""The bd command surface, answered in this process.

The tools above speak one language: they build a ``bd`` argv and read a JSON
answer (:mod:`tools.beads_tools`). That language is a stable contract - quoting,
markers, ``--json``, the read-back checks - so the native backend implements it
rather than asking every tool to learn a second API. Nothing above this file
knows which executor answered.

Only the commands GRID actually issues are here: ``init``, ``ready``, ``list``,
``show``, ``create`` (and ``create --graph``), ``update``, ``close``, ``dep``,
``sync``, ``version``, ``search``. bd's ``mol``/``wisp``/``pour``/``agent`` are
declared in the tools' JSON command list but issued nowhere, so they are not
invented here: an unknown command is refused, not guessed.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import store
from .issues import Tracker

#: Flags that carry no value. Everything else after ``--`` is a value.
_SWITCHES = frozenset({
    "json", "all", "brief", "reverse", "claim", "init-if-missing",
    "non-interactive", "skip-agents", "skip-hooks", "setup-exclude",
})

#: Flags bd accepts more than once; their values are kept in order, not merged.
_REPEATABLE = frozenset({"set-metadata"})


@dataclass
class Result:
    """What one command did, shaped like the gateway's result the tools read."""

    success: bool
    output: str = ""
    error: str = ""
    exit_code: int = 0
    timed_out: bool = False
    missing_executable: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {"success": self.success, "output": self.output, "error": self.error,
                "exit_code": self.exit_code}


class CommandError(Exception):
    """A refusal with a machine-readable answer; the tool turns it into a receipt."""


def _parse(argv: Sequence[str]) -> tuple:
    """(command, positionals, flags) - ``--flag=value`` and ``--flag value`` alike.

    Everything after ``--`` is positional text (a title may start with a dash).
    """
    args = list(argv)
    if not args:
        raise CommandError("no command given")
    command = args.pop(0)
    flags: Dict[str, Any] = {}
    positional: List[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            positional.extend(args[index + 1:])
            break
        if token.startswith("--"):
            body = token[2:]
            if "=" in body:
                name, value = body.split("=", 1)
            elif body in _SWITCHES:
                name, value = body, True
            elif index + 1 < len(args):
                name, value = body, args[index + 1]
                index += 1
            else:
                name, value = body, ""
            if name in _REPEATABLE:
                flags.setdefault(name, []).append(value)
            else:
                flags[name] = value
        else:
            positional.append(token)
        index += 1
    return command, positional, flags


def _flag(flags: Dict[str, Any], name: str, default: Optional[str] = None) -> Optional[str]:
    value = flags.get(name)
    return default if value is None or value is True else str(value)


def _limit(flags: Dict[str, Any]) -> Optional[int]:
    """bd's ``--limit 0`` means "no limit"; without the flag bd applies its own."""
    raw = flags.get("limit")
    if raw is None:
        return None
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        raise CommandError(f"--limit is not a number: {raw!r}")
    return value or None


def _json(flags: Dict[str, Any]) -> bool:
    return bool(flags.get("json"))


def _emit(flags: Dict[str, Any], payload: Any, text: str) -> Result:
    if _json(flags):
        return Result(True, output=json.dumps(payload, ensure_ascii=False))
    return Result(True, output=text)


#: Commands that ask a question and must never start a tracker by being asked.
READ_COMMANDS = frozenset({"ready", "list", "show", "search"})


def _not_started(command: str, positional: List[str], flags: Dict[str, Any],
                 directory: Path) -> Result:
    """A question about a project that has no tracker yet: empty, and no file made.

    Reading must not create the database. A tracker made by a question would be
    one nobody asked for, and it would make the directory look like a tracker of
    its own to the next write - which is how a read turns into a scope refusal
    about a database that was never there.
    """
    if command == "show":
        wanted = positional[0] if positional else ""
        return Result(False, error=(
            f"no tracker in {directory} yet; run init to start one"
            + (f" ({wanted!r} cannot be shown without it)" if wanted else "")), exit_code=1)
    return _emit(flags, [], "No tracker here yet; run init to start one.")


def execute(argv: Sequence[str], directory: str | Path, *,
            actor: Optional[str] = None) -> Result:
    """Run one tracker command against *directory*'s native tracker."""
    command, positional, flags = _parse(argv)
    handler = _HANDLERS.get(command)
    if handler is None:
        raise CommandError(f"the native tracker does not implement 'bd {command}'")
    directory = Path(directory)
    if command in READ_COMMANDS and not store.is_native(directory):
        return _not_started(command, positional, flags, directory)
    return handler(directory, positional, flags, actor or os.environ.get("BEADS_ACTOR") or "unknown")


# ── commands ───────────────────────────────────────────────────────────────
def _init(directory: Path, positional: List[str], flags: Dict[str, Any],
          actor: str) -> Result:
    prefix = _flag(flags, "prefix") or directory.name
    tracker = Tracker(directory, prefix=prefix, actor=actor)
    try:
        counts = tracker.counts()
        total = sum(counts.values())
    finally:
        tracker.disconnect()
    path = store.db_path(directory)
    return Result(True, output=(
        f"✓ Tracker ready: {path} (grid tracker, native sqlite)\n"
        f"  tasks: {total}" ))


def _version(directory: Path, positional: List[str], flags: Dict[str, Any],
             actor: str) -> Result:
    return Result(True, output="grid-tracker 0.1.0 (native sqlite)")


def _ready(directory: Path, positional: List[str], flags: Dict[str, Any],
           actor: str) -> Result:
    tracker = Tracker(directory, actor=actor)
    try:
        rows = tracker.ready(limit=_limit(flags), brief=bool(flags.get("brief")))
    finally:
        tracker.disconnect()
    text = "\n".join(
        f"◐ {row['id']} [● P{row.get('priority')}] [{row.get('issue_type')}] - {row['title']}"
        for row in rows) or "No ready issues."
    return _emit(flags, rows, text)


def _list(directory: Path, positional: List[str], flags: Dict[str, Any],
          actor: str) -> Result:
    tracker = Tracker(directory, actor=actor)
    try:
        rows = tracker.list(
            all_=bool(flags.get("all")),
            status=_flag(flags, "status"),
            limit=_limit(flags),
            sort=_flag(flags, "sort", "updated") or "updated",
            reverse=bool(flags.get("reverse")),
            external_ref=_flag(flags, "external-ref"),
            external_contains=_flag(flags, "external-contains"),
        )
    finally:
        tracker.disconnect()
    text = "\n".join(f"{row['id']} [{row['status']}] {row['title']}" for row in rows) or "No issues."
    return _emit(flags, rows, text)


def _show(directory: Path, positional: List[str], flags: Dict[str, Any],
          actor: str) -> Result:
    if not positional:
        raise CommandError("show needs an issue id")
    tracker = Tracker(directory, actor=actor)
    try:
        issue = tracker.show(positional[0])
    except LookupError as exc:
        return Result(False, error=str(exc), exit_code=1)
    finally:
        tracker.disconnect()
    # One task, in a one-element list: every caller of `show --json` reads the
    # answer as a list of tasks, and an answer that is sometimes an object and
    # sometimes a list is the kind of difference that hides for months.
    return _emit(flags, [issue], json.dumps(issue, ensure_ascii=False, indent=1))


def _create(directory: Path, positional: List[str], flags: Dict[str, Any],
            actor: str) -> Result:
    graph = _flag(flags, "graph")
    tracker = Tracker(directory, actor=actor)
    try:
        if graph:
            path = Path(graph)
            if not path.is_absolute():
                path = directory / path
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                return Result(False, error=f"the plan graph could not be read: {exc}", exit_code=1)
            nodes = payload.get("nodes") or []
            edges = payload.get("edges") or []
            try:
                planned = tracker.plan(nodes, edges)
            except ValueError as exc:
                return Result(False, error=str(exc), exit_code=1)
            return _emit(flags, planned, json.dumps(planned, ensure_ascii=False))
        title = _flag(flags, "title")
        if not title and positional:
            # bd's spelling: the title is the last argument after `--`.
            title = positional[-1]
        if not title or not str(title).strip():
            raise CommandError("create needs a title: a last argument after '--', or --title")
        deps = [dep for dep in (_flag(flags, "deps") or "").split(",") if dep.strip()]
        try:
            issue = tracker.create(
                title,
                priority=int(_flag(flags, "priority", "2") or 2),
                issue_type=_flag(flags, "type", "task") or "task",
                description=_flag(flags, "description", "") or "",
                acceptance=_flag(flags, "acceptance"),
                assignee=_flag(flags, "assignee"),
                depends_on=deps,
                external_ref=_flag(flags, "external-ref"),
            )
        except (LookupError, ValueError) as exc:
            return Result(False, error=str(exc), exit_code=1)
    finally:
        tracker.disconnect()
    return _emit(flags, issue, f"✓ Created issue: {issue['id']} - {issue['title']}")


def _update(directory: Path, positional: List[str], flags: Dict[str, Any],
            actor: str) -> Result:
    if not positional:
        raise CommandError("update needs an issue id")
    issue_id = positional[0]
    metadata: Dict[str, Any] = {}
    raw_metadata = flags.get("set-metadata")
    parts = raw_metadata if isinstance(raw_metadata, list) else [raw_metadata]
    for entry in parts:
        if entry in (None, True, ""):
            continue
        for part in str(entry).split(","):
            if "=" in part:
                key, value = part.split("=", 1)
                metadata[key.strip()] = value.strip()
    status = _flag(flags, "status")
    assignee = _flag(flags, "assignee")
    if flags.get("claim"):
        status = status or "in_progress"
        assignee = assignee or actor
    tracker = Tracker(directory, actor=actor)
    try:
        priority = _flag(flags, "priority")
        issue = tracker.update(
            issue_id,
            status=status,
            title=_flag(flags, "title"),
            description=_flag(flags, "description"),
            notes=_flag(flags, "notes"),
            acceptance=_flag(flags, "acceptance"),
            priority=int(priority) if priority not in (None, "") else None,
            issue_type=_flag(flags, "type"),
            assignee=assignee,
            metadata=metadata or None,
        )
    except LookupError as exc:
        return Result(False, error=str(exc), exit_code=1)
    except ValueError as exc:
        return Result(False, error=str(exc), exit_code=1)
    finally:
        tracker.disconnect()
    return _emit(flags, issue, f"✓ Updated {issue['id']}")


def _close(directory: Path, positional: List[str], flags: Dict[str, Any],
           actor: str) -> Result:
    if not positional:
        raise CommandError("close needs an issue id")
    reason = _flag(flags, "reason", "Completed") or "Completed"
    tracker = Tracker(directory, actor=actor)
    try:
        issue = tracker.close(positional[0], reason)
    except LookupError as exc:
        return Result(False, error=str(exc), exit_code=1)
    finally:
        tracker.disconnect()
    return _emit(flags, issue, f"✓ Closed {issue['id']}")


def _dep(directory: Path, positional: List[str], flags: Dict[str, Any],
         actor: str) -> Result:
    if len(positional) < 3:
        raise CommandError("dep needs an action and two issue ids")
    action, child, parent = positional[0], positional[1], positional[2]
    tracker = Tracker(directory, actor=actor)
    try:
        tracker.dep(action, child, parent)
    except LookupError as exc:
        return Result(False, error=str(exc), exit_code=1)
    except ValueError as exc:
        return Result(False, error=str(exc), exit_code=1)
    finally:
        tracker.disconnect()
    word = "Added" if action == "add" else "Removed"
    return Result(True, output=f"✓ {word} dependency: {child} -> {parent}")


def _search(directory: Path, positional: List[str], flags: Dict[str, Any],
            actor: str) -> Result:
    query = " ".join(positional).strip()
    if not query:
        raise CommandError("search needs a query")
    tracker = Tracker(directory, actor=actor)
    try:
        rows = tracker.search(query, limit=_limit(flags) or 20)
    finally:
        tracker.disconnect()
    return _emit(flags, rows, "\n".join(f"{row['id']} {row['title']}" for row in rows))


def _sync(directory: Path, positional: List[str], flags: Dict[str, Any],
          actor: str) -> Result:
    """Export the tracker to JSONL and, in a git repository, commit it.

    bd's ``sync`` pulls and pushes a git-backed store. The native tracker keeps
    the database as the working copy and the JSONL as the diffable mirror, so
    "sync" is "write the mirror, commit it" - and says plainly what it skipped.
    """
    from .export import export_jsonl

    tracker = Tracker(directory, actor=actor)
    try:
        written = export_jsonl(tracker, store.export_path(directory))
    finally:
        tracker.disconnect()
    lines = [f"✓ Exported {written} tasks to {store.export_path(directory)}"]
    if not (directory / ".git").exists():
        lines.append("  git: not a repository, nothing committed")
        return Result(True, output="\n".join(lines))
    try:
        subprocess.run(["git", "add", str(store.TRACKER_DIR)], cwd=str(directory),
                       check=True, capture_output=True, timeout=60)
        done = subprocess.run(
            ["git", "commit", "-m", "tracker: sync", "--", str(store.TRACKER_DIR)],
            cwd=str(directory), capture_output=True, timeout=60)
        if done.returncode == 0:
            lines.append("  git: committed the export")
        else:
            lines.append("  git: nothing new to commit")
    except (OSError, subprocess.SubprocessError) as exc:
        lines.append(f"  git: skipped ({exc})")
    return Result(True, output="\n".join(lines))


_HANDLERS = {
    "init": _init,
    "version": _version,
    "ready": _ready,
    "list": _list,
    "show": _show,
    "create": _create,
    "update": _update,
    "close": _close,
    "dep": _dep,
    "search": _search,
    "sync": _sync,
}
