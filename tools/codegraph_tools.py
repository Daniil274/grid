"""
CodeGraph tools - the code graph of a run, asked in this very process.

The agents ask where a symbol is, who calls it and what breaks: nine questions -
``codegraph_search``, ``_context``, ``_callers``, ``_callees``, ``_impact``,
``_node``, ``_files``, ``_status``, ``_reindex`` - answered by
``core.codeindex.answers`` over an index GRID builds itself: Python is read by
its own parser, other languages by a scanner, and everything lands in one SQLite
file (``.grid/codeindex.db``). Nothing is downloaded, spawned or sent to a
container.

The tools are ordinary function tools of the run, so a config names them like
any other (or names the whole group, ``codegraph``: ``TOOL_GROUPS``). A config
written for the old MCP server - ``codegraph: {type: mcp, server_command: ...}`` -
keeps working and gets these same tools: ``core.codeindex.native`` recognises
the declaration and ``core.factory`` answers it in process, because a child
started in the agent's container has no ``core`` module to run. The MCP server
still exists for clients outside Grid (``core.codeindex.mcp``), and gives the
same answers: both ask ``core.codeindex.answers``.

``init_codegraph`` builds that index, or brings an existing one up to date, so an
agent's auto_run_tools can make the index usable before the model is first
asked. The tool names, their schemas and their answer shape stay the ones the
prompts and skills already know.

The default - and a directory that names the workspace itself - indexes every
space the run reaches, not only its workspace: the spaces beside it (a chat
works in its own and reaches its project's and its user's) are part of the
filesystem the agent can see, so the index covers them too.

On a device (``execution_target`` of the chat, core.devices.execution) none of
that holds. The files are the device's, the server's ``.``/``/project``/``/user``
are somebody else's code, and an index that named them would answer questions
about files the agent never touched. So a device run indexes one folder - the
device's working folder - and nothing else. When that folder is a path this very
host can read *and* the device says it holds what the host sees there, the index
is built over it directly. When the device is on another machine, its source
files are mirrored into this server's own cache of that folder
(``core.devices.mirror``) and the index is built over the mirror, so the whole
code graph - search, callers, impact, node, files - answers for the device's
code, naming paths of the device's folder. Only a node that cannot hand its
files over at all gets an honest "no index here".
"""

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agents import RunContextWrapper, function_tool

from core.codeindex import answers, native, shared
from core.tool_backends import Backend
from core.tool_backends import register as _register_backend
from utils import tool_effects as _effects
from utils.path_utils import (
    resolve_agent_path_from_ctx,
    run_roots,
    sanitize_text_for_agent_from_ctx,
)
from utils.tool_isolation import WORKSPACE as _WORKSPACE
from utils.tool_requirements import Requires

logger = logging.getLogger(__name__)

#: An explicit tool call gets the full budget; a build that outgrows it is
#: resumed by the next call, which reads only what the previous one changed.
CODEGRAPH_TIMEOUT_SECONDS = 600

# Startup is optional preparation, so a large index must not delay the first
# model response for minutes. An explicit tool call retains the full budget.
CODEGRAPH_STARTUP_TIMEOUT_SECONDS = 20


def _where(project: Path, context: Any) -> str:
    """The project as the agent may see it: never a directory above its workspace."""
    return sanitize_text_for_agent_from_ctx(str(project), context)


def _one(where: str, report: Any, status: dict, seconds: float) -> str:
    """What the agent is told about one space: ready only when its index holds
    code, else what is true instead."""
    if not status["files"]:
        return (
            f"ℹ Local code index of {where} is empty: 0 files indexed — no source code indexed, so the codegraph tools have "
            "nothing to answer with. The index covers source code only; it says nothing about the "
            "other files of the directory. Use grep_tool/glob_tool/file_read here, and call "
            "init_codegraph again once source files exist, or pass directory to index one "
            "project of your own."
        )
    languages = ", ".join(f"{name} {count}" for name, count in status["languages"].items())
    text = (
        f"✅ Local code index of {where} is ready: {status['files']} files "
        f"({status['exact_files']} parsed, {status['approximate_files']} scanned), "
        f"{status['symbols']} symbols, {status['edges']} edges in {report.seconds:.2f}s.\n"
        f"Languages: {languages or 'none'}.\n"
        "Symbols, callers, callees and impact are answered by the `codegraph_*` tools of "
        "this session over this index. Python is parsed exactly; other languages are read "
        "by a scanner, so their answers are marked approximate."
    )
    if report.errors:
        shown = "; ".join(report.errors[:5])
        text += f"\nUnreadable: {len(report.errors)} file(s): {shown}"
    return text


def _totals(statuses: List[dict]) -> Tuple[dict, Dict[str, int]]:
    """What every space's index holds together, and per language."""
    total = {"files": 0, "exact_files": 0, "approximate_files": 0, "symbols": 0, "edges": 0}
    languages: Dict[str, int] = {}
    for status in statuses:
        for key in total:
            total[key] += status[key]
        for language, count in status["languages"].items():
            languages[language] = languages.get(language, 0) + count
    return total, languages


def _report(
    entries: List[Tuple[Path, Any, Any]], context: Any, seconds: float, scope: Optional[str] = None
) -> str:
    """What the agent is told about every indexed space, and about the ones
    whose index's write lock another writer holds.

    *scope* names the space in the report instead of its host path - a device's
    working folder is named as the device's, never as a server directory."""
    where = [scope or _where(project, context) for project, _report_, _status in entries]
    if len(entries) == 1:
        project, report, status = entries[0]
        if report is None:
            return (
                f"ℹ Local code index of {where[0]} is locked by another writer (another run "
                "here, or another process); call init_codegraph again in a moment."
            )
        return _one(where[0], report, status, seconds)

    lines = []
    for name, (_project, report, status) in zip(where, entries):
        if status is None:
            lines.append(
                f"  {name} — locked by another writer (another run here, or another "
                "process), call init_codegraph again"
            )
        elif status["files"]:
            lines.append(
                f"  {name} — {status['files']} files ({status['exact_files']} parsed, "
                f"{status['approximate_files']} scanned), {status['symbols']} symbols, "
                f"{status['edges']} edges"
            )
        else:
            lines.append(f"  {name} — 0 files: no source code indexed")
    ready = [(report, status) for _project, report, status in entries if status is not None]
    if not ready:
        names = ", ".join(where)
        return (
            f"ℹ Local code index of {names} is locked by another writer (another run "
            "here, or another process); call init_codegraph again in a moment."
        )
    total, languages = _totals([status for _report_, status in ready])
    if not total["files"]:
        names = ", ".join(where)
        return (
            f"ℹ Local code index is empty: 0 files indexed in {len(entries)} spaces ({names}), so the "
            "codegraph tools have nothing to answer with. The index covers source code only; it says "
            "nothing about the other files of those spaces. Use grep_tool/glob_tool/file_read, and call "
            "init_codegraph again once source files exist, or pass directory to index one project of your own."
        )
    language_text = ", ".join(f"{name} {count}" for name, count in languages.items())
    text = (
        f"✅ Local code index is ready: {len(entries)} spaces, {total['files']} files "
        f"({total['exact_files']} parsed, {total['approximate_files']} scanned), "
        f"{total['symbols']} symbols, {total['edges']} edges in {seconds:.2f}s.\n"
        + "\n".join(lines)
        + f"\nLanguages: {language_text or 'none'}.\n"
        "Symbols, callers, callees and impact are answered by the `codegraph_*` tools of "
        "this session, over every space this run reaches. Python is parsed exactly; other "
        "languages are read by a scanner, so their answers are marked approximate."
    )
    errors = [error for _project, report, _status in entries if report for error in report.errors]
    if errors:
        shown = "; ".join(errors[:5])
        text += f"\nUnreadable: {len(errors)} file(s): {shown}"
    return text


def _timed_out(
    budget: float,
    startup: bool,
    where: Optional[str] = None,
    stage: Optional[str] = None,
    finished: int = 0,
    total: int = 1,
) -> str:
    """What a budget that ended says: which space, what it was doing, what is next.

    The first line is the one an auto-run's failure report and its log line
    carry, so it names the space and the stage on its own; the rest explains
    what still works and what to call.
    """
    first = f"❌ Local code indexing did not finish within {budget:g} s"
    if where:
        first += f" — {where} was {stage or 'still being built'}"
        if total > 1:
            first += f" ({finished} of {total} spaces finished first)"
    first += ", so the index is still incomplete."
    message = f"{first} Continue with grep_tool/glob_tool/file_read."
    if stage == shared.BUSY:
        message += (
            " The index's write lock was held by another writer - another process or another"
            " connection; that is what SQLite reported or a probe saw at that moment. This"
            " run waits no longer than SQLite's own timeout and cannot join, take over or"
            " break that build."
        )
    if startup:
        message += (
            " The build continues in the background and the next call resumes it;"
            " call init_codegraph explicitly to wait for the full budget."
        )
    return message


# -- a run on a device --------------------------------------------------------------------
def _device_target(factory: Any) -> Tuple[Any, Optional[str]]:
    """(target, problem) where this run's files are: a device, or None for the cloud.

    A chat pointed at a device that is not connected is a problem, never a reason
    to index the server's code: a device run does not fall back to the cloud.
    """
    try:
        from core.devices import execution
    except Exception:  # pragma: no cover - a deployment without devices
        return None, None
    try:
        return execution.chosen(factory), None
    except execution.DeviceError as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 - a broken target is not a reason to index here
        logger.warning("The execution target could not be read: %s", exc, exc_info=True)
        return None, f"the execution target of this chat could not be read ({exc})"


def _device_fields(target: Any) -> Tuple[str, str]:
    """(name, working folder) of the device, as a report may name them."""
    name = str(getattr(target, "name", "") or getattr(target, "device_id", "") or "device")
    workdir = str(getattr(target, "workdir", "") or "").strip()
    return name, workdir


def _device_scope(target: Any) -> str:
    """The one space a device run indexes, as the agent is told about it."""
    name, workdir = _device_fields(target)
    return f"the working folder of device {name} ({workdir or 'no folder named'})"


def _device_tools(target: Any) -> set:
    """The methods the device's node offers - what can be asked of it."""
    try:
        from core.devices import execution

        device = execution.hub().get(target.user, target.device_id)
        return set(getattr(device, "tools", None) or {})
    except Exception:  # noqa: BLE001 - a node that cannot be asked answers nothing
        return set()


def _device_relative(directory: str, target: Any) -> Tuple[Optional[str], str]:
    """The folder *directory* names inside the device's working folder.

    ``""`` is the working folder itself, a relative path names a folder inside
    it, and a path above it is refused (None): nothing outside the device's own
    folder is ever opened, let alone mirrored into this server.
    """
    from core.devices import execution

    _name, workdir = _device_fields(target)
    text = str(directory or "").strip()
    if not workdir:
        if text in ("", "."):
            return "", ""
        return None, "the device has not named a working folder"
    try:
        relative = execution.locate_within(text or ".", workdir, target.platform)
    except Exception:  # noqa: BLE001 - a path that cannot be read is not a path
        return None, f"{directory!r} is not a path on the device"
    if relative is None:
        return None, f"{directory!r} is outside the device's working folder"
    return ("" if relative in ("", ".") else relative), ""


def _device_folder(directory: str, target: Any) -> Tuple[Optional[Path], str]:
    """The folder *directory* names on the device, while this host can read it.

    Paths follow the device's own rules (core.devices.execution): a relative path
    starts in its working folder, an absolute one is inside it or refused, and
    nothing above it is ever opened.
    """
    _name, workdir = _device_fields(target)
    if not workdir:
        return None, "the device has not named a working folder"
    relative, reason = _device_relative(directory, target)
    if relative is None:
        return None, reason
    root = Path(workdir)
    folder = root if not relative else root / relative
    if not folder.is_dir():
        return None, "the device's folder is not a directory this server can read"
    return folder, ""


async def _same_folder(target: Any, folder: Path) -> Tuple[bool, str]:
    """Whether *folder* is what the device itself sees there.

    A server path may read like the device's and hold other files: an index over
    it would answer for code the agent never touched. While the node can list its
    folders, its top-level names must agree before anything is indexed.
    """
    if "fs_list_dirs" not in _device_tools(target):
        return True, ""
    try:
        from core.devices import execution

        answer = await execution.call_in_device(target, "fs_list_dirs", {"path": "."})
        listing = json.loads(answer)
    except Exception as exc:  # noqa: BLE001 - an unclear answer is not a proof
        return False, f"the device did not list its folders ({exc})"
    if not isinstance(listing, dict):
        return False, "the device's folders could not be read"
    named = {
        str(item.get("name", ""))
        for item in listing.get("dirs") or []
        if isinstance(item, dict) and item.get("name")
    }
    here = {path.name for path in folder.iterdir() if path.is_dir() and not path.name.startswith(".")}
    if named != here:
        return False, "this path holds different folders on the device"
    return True, ""


def _device_only(target: Any, directory: str, reason: str) -> str:
    """Why a device run gets no index here, and what it can use instead."""
    name, workdir = _device_fields(target)
    asked = "" if (directory or ".") in (".", "", workdir) else f" for {directory!r}"
    return (
        f"ℹ No code index was built{asked}: this run works on device {name}, and its files are not "
        "paths of this server. The server's own spaces are never indexed while a chat works on a "
        "device, so no server code is mistaken for the device's.\n"
        f"Working folder on {name}: {workdir or 'not named by the device'}.\n"
        f"Why no index: {reason}.\n"
        "Use the tools that run on the device itself: file_read, grep_tool and glob_tool (and "
        "bash_tool/shell) read its files directly. Symbol, caller and impact questions need a "
        "node that can hand its files over (fs_glob/fs_list_dirs + fs_read): with one, "
        "init_codegraph mirrors the device's folder here and indexes it."
    )


async def _build(
    projects: List[Path],
    context: Any,
    budget: float,
    startup: bool,
    scope: Optional[str] = None,
) -> str:
    """Build every space's index and describe what they hold.

    One build per index (``core.codeindex.shared``): a caller whose spaces
    overlap another caller's joins the builds already running here and starts
    only the rest, so two runs preparing at the same time do not write the same
    index twice. The budget covers this whole call; a build it waited for is
    not cancelled by it - the thread runs to the end, and the next call reads
    what it wrote. A build held by *another process* cannot be joined at all:
    its write lock is all this process sees, and SQLite either refuses at once
    or makes the build wait; the answer says which of the two happened.
    """
    started = time.monotonic()
    deadline = started + budget
    entries = []
    for project in projects:
        try:
            job = shared.start(project)
        except Exception as exc:  # the tool answers, it does not raise
            logger.warning("The built-in code index could not be started", exc_info=True)
            return f"❌ Local code indexing is not available: {exc}"
        remaining = max(0.0, deadline - time.monotonic())
        try:
            report, status = await shared.result_within(job, remaining)
        except TimeoutError:
            # The index is incomplete, not failed: the thread cannot be stopped
            # and keeps building, so the next call resumes from what it wrote.
            logger.warning(
                "CodeGraph: the index of %s did not finish within %g s (%s); it continues in "
                "the background", project, budget, job.describe(),
            )
            # Where the time went, as the last observation there is: the stage
            # the build reported, or - a probe at this instant - a write lock
            # some connection holds. The probe is named as what was seen; it
            # proves neither who holds the lock nor that a build is running.
            stage = shared.BUSY if shared.write_locked(project) else job.stage
            return _timed_out(
                budget, startup,
                where=_where(project, context), stage=stage,
                finished=len(entries), total=len(projects),
            )
        except Exception as exc:  # the tool answers, it does not raise
            logger.warning("The built-in code index failed", exc_info=True)
            return f"❌ Local code indexing is not available: {exc}"
        entries.append((project, report, status))
    return _report(entries, context, time.monotonic() - started, scope)


@function_tool
async def init_codegraph(context: RunContextWrapper, directory: str = ".") -> str:
    """
    Build the CodeGraph index of the project, or update an existing one. Idempotent.

    On a device it indexes that device's working folder only, and only while the
    folder is readable from here; the server's spaces are never indexed for a
    device run, whose files are the device's.

    Args:
        directory: Path to one project directory (default: ".", every space the run reaches)
    """
    factory = getattr(getattr(context, "context", None), "factory", None)
    target, problem = _device_target(factory)
    if problem:
        return f"❌ CodeGraph: {problem}"
    if target is not None:
        return await _device(directory or ".", target, context)
    try:
        project = Path(resolve_agent_path_from_ctx(directory or ".", context))
    except ValueError as exc:
        return f"❌ Error: {exc}"
    # The default - and a directory that names the workspace itself - indexes
    # every space the run reaches: the workspace and the spaces beside it, so
    # the agent starts in context of the whole filesystem it can see. Any
    # other explicit directory stays that one directory.
    roots = run_roots(factory)
    projects = roots if project == roots[0] else [project]
    startup = bool(getattr(context, "operator_configured", False))
    budget = CODEGRAPH_STARTUP_TIMEOUT_SECONDS if startup else CODEGRAPH_TIMEOUT_SECONDS
    return await _build(projects, context, budget, startup)


async def _device(directory: str, target: Any, context: Any) -> str:
    """Index the working folder of the device this run acts on - and nothing else.

    Two ways to the same code. When the folder is a path of this very host (a node
    on this machine) and the device lists the same folders there, the index is
    built over it in place. Any other device - another machine, a phone, a
    browser - is mirrored first: its source files are copied into this server's
    cache of that folder and the index is built over the copy, so every code
    question about the device has a real graph to answer from.
    """
    request = _device_request(directory, context)
    startup = bool(getattr(context, "operator_configured", False))
    budget = CODEGRAPH_STARTUP_TIMEOUT_SECONDS if startup else CODEGRAPH_TIMEOUT_SECONDS
    relative, why = _device_relative(request, target)
    if relative is None:
        return _device_only(target, request, why)
    folder, reason = _device_folder(request, target)
    if folder is not None:
        same, why_same = await _same_folder(target, folder)
        if same:
            return await _build([folder], context, budget, startup, scope=_device_scope(target))
        reason = why_same
    return await _device_mirrored(relative, target, context, budget, startup, reason)


async def _device_mirrored(
    relative: str, target: Any, context: Any, budget: float, startup: bool, reason: str
) -> str:
    """Index a copy of the device's own files: the node is not on this machine.

    The copy is refreshed first (``core.devices.mirror``) - only the files whose
    content changed are rewritten - and then indexed like any other project, so
    the answers name the device's own relative paths.
    """
    try:
        from core.devices import mirror as mirror_module
    except Exception as exc:  # noqa: BLE001 - a deployment without devices
        return _device_only(target, relative, f"the device's files cannot be mirrored here ({exc})")
    try:
        report = await mirror_module.mirror_device_folder(target, directory=relative or ".")
    except mirror_module.MirrorUnavailable as exc:
        return _device_only(target, relative, str(exc) or reason)
    except Exception as exc:  # noqa: BLE001 - the tool answers, it does not raise
        logger.warning("Mirroring the device's files failed", exc_info=True)
        return _device_only(target, relative, f"the device's files could not be read ({exc})")
    answer = await _build([report.root], context, budget, startup, scope=_device_scope(target))
    return f"{answer}\n{_mirror_note(target, report)}"


def _mirror_note(target: Any, report: Any) -> str:
    """What the mirrored copy cost, and that its answers are paths of the device."""
    name, workdir = _device_fields(target)
    return (
        f"Sources were mirrored from device {name} ({workdir or 'its working folder'}) at "
        f"{report.synced_at}: {report.text()}. The index and every answer built on it name paths "
        "of that folder on the device, so file_read, file_edit and grep_tool open the same files there."
    )


def _device_request(directory: str, context: Any) -> str:
    """The device path the agent asked for.

    An auto_run passes the run's own working directory, which is the server's
    path: on a device that means the place its tools start - its working folder -
    not a server directory of the same name.
    """
    try:
        project = Path(resolve_agent_path_from_ctx(directory or ".", context))
        factory = getattr(getattr(context, "context", None), "factory", None)
        roots = run_roots(factory)
        if roots and project == roots[0]:
            return "."
    except Exception:  # noqa: BLE001 - a device path is not a server path
        pass
    return directory or "."


def _codeindex_problem() -> str | None:
    """Why the built-in index cannot run here - it needs nothing but Python."""
    try:
        import core.codeindex  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - a broken install is a reason, not a crash
        return f"the built-in index is unavailable: {exc}"
    return None


# -- the nine questions, asked inside this process ----------------------------------------
# The graph is asked, never spawned: these tools call core.codeindex.answers in this
# process, over the very indexes init_codegraph built. The answers are the ones the
# ``codegraph`` MCP server gives a client outside Grid (core.codeindex.mcp) - the same
# JSON, naming each file as this run's file tools open it - so a config that used the
# old server and one that names these tools see one graph, not two.


def _indexed(root: Optional[Path]) -> bool:
    """Whether *root* holds an index somebody already built."""
    if root is None:
        return False
    try:
        from core.codeindex import store

        return store.is_indexed(root)
    except Exception:  # noqa: BLE001 - no index is no index
        return False


def _device_mirror(target: Any, factory: Any) -> Optional[Path]:
    """The server's own copy of the device's folder (core.devices.mirror), if any.

    Only ``init_codegraph`` writes that copy - it holds the run's lease on the
    node - so a question only ever reads it.
    """
    workdir = str(getattr(target, "workdir", "") or "").strip()
    if not workdir:
        return None
    try:
        from core.devices import execution
        from core.devices.mirror import mirror_path

        return mirror_path(execution.user_of(factory), target.device_id, workdir)
    except Exception:  # noqa: BLE001 - a deployment without devices or mirrors
        logger.debug("No mirror of device %s", getattr(target, "device_id", "?"), exc_info=True)
        return None


def _device_not_indexed(target: Any) -> str:
    """Why a device run has nothing to ask yet, and what to do about it."""
    name, workdir = _device_fields(target)
    return (
        f"ℹ No code index of the working folder of device {name} "
        f"({workdir or 'no working folder named'}) yet: call init_codegraph first - it mirrors "
        "the device's sources here and builds the index every question reads. Until then the "
        "device's own tools answer: file_read, grep_tool and glob_tool (and bash_tool) read its "
        "files directly."
    )


def _device_graph(target: Any, factory: Any) -> Tuple[Optional[Any], str]:
    """The one folder a device run may ask about, as this process can read it.

    The device's folder itself when it is a path of this host and init_codegraph
    indexed it there; otherwise the mirror init_codegraph wrote for it. Never a
    space of the server's: those hold other code, and an answer that named them
    would describe files the agent never touched.
    """
    _name, workdir = _device_fields(target)
    shown = workdir or "its working folder"
    folder, _why = _device_folder(".", target)
    root = folder if _indexed(folder) else None
    if root is None:
        mirror = _device_mirror(target, factory)
        root = mirror if _indexed(mirror) else None
    if root is None:
        return None, _device_not_indexed(target)
    try:
        from core.devices.mirror import read_meta

        meta = read_meta(root)
    except Exception:  # noqa: BLE001 - a mirror note is a convenience
        meta = {}
    note = (
        f"answered over the working folder of the device ({shown}); "
        "the server's own spaces are not indexed for a device"
    )
    if meta.get("synced_at"):
        note += f"; the sources were mirrored from the device at {meta['synced_at']}"
        if meta.get("incomplete"):
            note += " (incomplete: the file limit was reached)"
    return (
        answers.Graph(
            roots=[root],
            home=root,
            names={root: shown},
            # The index is the one init_codegraph wrote: a question never starts
            # a build over a path it only guessed, and holds no socket to refresh.
            build=False,
            note=note,
            mirror=meta,
        ),
        "",
    )


def _run_graph(context: Any) -> Any:
    """What this run may ask the graph about - never a space it may not ask about.

    Here: every space the run reaches, its workspace first, as init_codegraph
    indexed them (a space without an index is built on the first question).
    On a device: that device's own working folder and nothing else.

    A run with nothing to ask - an offline device, a device whose folder was
    never indexed - still gets a graph, one with no roots and a note saying why:
    every answer is the same JSON whatever happens, and the note is where the
    reason is told, rather than a sentence where an answer was expected.
    """
    factory = getattr(getattr(context, "context", None), "factory", None)
    target, problem = _device_target(factory)
    if problem:
        return answers.Graph(roots=[], note=f"CodeGraph: {problem}")
    if target is not None:
        graph, why = _device_graph(target, factory)
        return graph if graph is not None else answers.Graph(roots=[], note=why)
    roots = run_roots(factory)
    return answers.Graph(roots=roots, home=roots[0] if roots else None)


def _answer_now(graph: Any, ask: Any) -> Any:
    """One question, asked and answered: the indexes open, the answer, the indexes shut."""
    with graph.open() as scope:
        return ask(scope)


async def _ask(context: Any, ask: Any) -> str:
    """Answer one graph question for this run, or say why there is nothing to ask.

    The work runs in a worker thread (``core.tool_threads``): reading an index,
    and building one that is missing, is file work, and the server's event loop
    drives every conversation at once.
    """
    graph = _run_graph(context)
    value = await asyncio.to_thread(_answer_now, graph, ask)
    return sanitize_text_for_agent_from_ctx(answers.as_json(value), context)


@function_tool
async def codegraph_search(context: RunContextWrapper, query: str, limit: int = 20, kind: str = "") -> str:
    """Find symbols (classes, functions, methods) by name, across every space this run reaches.

    Exact matches come first, then names that start with the query, then names
    that contain it. A file the scanner read (any language but Python) is marked
    ``approximate``. The answer is the index's own JSON - the same one the
    ``codegraph`` server gives a client outside Grid.

    Args:
        query: A symbol name, or part of one.
        limit: How many symbols to return at most.
        kind: Only symbols of this kind (``function``, ``class``, ``method``); empty for all.
    """
    return await _ask(context, lambda scope: answers.search(scope, query, limit=limit, kind=kind or None))


@function_tool
async def codegraph_context(context: RunContextWrapper, query: str, limit: int = 8) -> str:
    """The shape of a subsystem: the symbols a phrase names, their callers and callees, their files.

    A cheap stand-in for "explain how this works": start from these symbols
    instead of guessing, then read the files it names. Across every space this
    run reaches.

    Args:
        query: Words from the code - a module, a subsystem, a name you saw (`store index build`).
        limit: How many symbols to describe at most.
    """
    return await _ask(context, lambda scope: answers.context(scope, query, limit=limit))


@function_tool
async def codegraph_callers(context: RunContextWrapper, name: str, limit: int = 30) -> str:
    """Who calls a symbol: file, line and the calling symbol, from the first space that has it.

    A name that fits several symbols answers with their qualified names instead
    of an empty list - ask again with one of them.

    Args:
        name: A symbol name, preferably its qualified name (`module.Class.method`).
        limit: How many calls to list at most.
    """
    return await _ask(context, lambda scope: answers.callers(scope, name, limit=limit))


@function_tool
async def codegraph_callees(context: RunContextWrapper, name: str, limit: int = 30) -> str:
    """What a symbol calls; a call whose target is not in the index is listed as unresolved.

    Args:
        name: A symbol name, preferably its qualified name (`module.Class.method`).
        limit: How many calls to list at most.
    """
    return await _ask(context, lambda scope: answers.callees(scope, name, limit=limit))


@function_tool
async def codegraph_impact(context: RunContextWrapper, name: str, depth: int = 2) -> str:
    """What breaks if this symbol changes: its callers, then their callers, by distance.

    The question to ask before changing a signature, a default or a return type.

    Args:
        name: A symbol name, preferably its qualified name (`module.Class.method`).
        depth: How many steps of callers to follow, 1 to 5.
    """
    return await _ask(context, lambda scope: answers.impact(scope, name, depth=depth))


@function_tool
async def codegraph_node(context: RunContextWrapper, name: str, snippet: bool = True) -> str:
    """One symbol in full: where it is, its signature, its doc, its callers, callees and source.

    Args:
        name: A symbol name, preferably its qualified name (`module.Class.method`).
        snippet: Include up to 40 lines of its source.
    """
    return await _ask(context, lambda scope: answers.node(scope, name, snippet=snippet))


@function_tool
async def codegraph_files(context: RunContextWrapper, prefix: str = "", limit: int = 200) -> str:
    """Files in the index, each with its language, how it was read, and how many symbols it holds.

    Use it to see what the index covers before trusting a "no symbol named ..."
    answer, or to find the files of one directory.

    Args:
        prefix: Only files whose path starts with this (`tools/`, `core/codeindex/`); empty for all.
        limit: How many files to list at most.
    """
    return await _ask(context, lambda scope: answers.files(scope, prefix, limit=limit))


@function_tool
async def codegraph_status(context: RunContextWrapper) -> str:
    """What the index of every space holds: files, symbols, edges, languages, and when it was built."""
    return await _ask(context, answers.status)


@function_tool
async def codegraph_reindex(context: RunContextWrapper, force: bool = False) -> str:
    """Build or update the index of every space this run reaches; ``force`` re-reads every file.

    ``init_codegraph`` already does this at the start of a run, incrementally. Ask
    for a reindex after a large change the agent made itself and wants to see in
    the graph. On a device it rebuilds over the copy init_codegraph mirrored:
    newer files are brought over by init_codegraph, which holds the node's socket.

    Args:
        force: Re-read every file instead of only the ones that changed.
    """
    value = await asyncio.to_thread(_run_graph(context).reindex, force)
    return sanitize_text_for_agent_from_ctx(answers.as_json(value), context)


#: The executor of the index: GRID's own, in this process. There is no second
#: one to fall back to - no program to install, nothing to spawn, no container.
_INDEX_BACKENDS = {
    name: (
        Backend(tool=name, name="codeindex", kind="native", cost=80,
                probe=_codeindex_problem,
                note="built by GRID itself: Python parsed exactly, other languages scanned"),
    )
    for name in ("init_codegraph", *native.TOOL_NAMES)
}
_register_backend(*(chain[0] for chain in _INDEX_BACKENDS.values()))

TOOL_REQUIREMENTS = {
    name: Requires(backends=chain, hint="Nothing to install: the built-in index is part of GRID")
    for name, chain in _INDEX_BACKENDS.items()
}
#: Which executor each tool runs on - read by the health report.
TOOL_BACKENDS = dict(_INDEX_BACKENDS)

CODEGRAPH_TOOLS = {
    "init_codegraph": init_codegraph,
    "codegraph_search": codegraph_search,
    "codegraph_context": codegraph_context,
    "codegraph_callers": codegraph_callers,
    "codegraph_callees": codegraph_callees,
    "codegraph_impact": codegraph_impact,
    "codegraph_node": codegraph_node,
    "codegraph_files": codegraph_files,
    "codegraph_status": codegraph_status,
    "codegraph_reindex": codegraph_reindex,
}

#: The config key that stands for the nine questions as one entry in ``tools:``
#: (``tools.function_tools`` resolves a group into its tools, so a config may name
#: the graph honestly, as function tools, instead of an MCP server).
TOOL_GROUPS = {native.GROUP_KEY: native.TOOL_NAMES}

# Runs in the server process, inside the run's workspace (utils/tool_isolation).
# On a device the index it reads is the server's mirror of the device's folder.
TOOL_ISOLATION = {name: _WORKSPACE for name in CODEGRAPH_TOOLS}

#: These tools read the code of the chat's own machine: on a device run what they
#: answer for is the device's working folder, not a server path
#: (core.factory.auto_run, tools.function_tools.tool_executes_on_device).
TOOL_EXECUTES_ON_DEVICE = {name: True for name in CODEGRAPH_TOOLS}

#: init_codegraph writes its index, .grid/codeindex.db, into the workspace
#: (utils.tool_effects). On a device that is the server's mirror of the device's
#: folder (~/.grid), never the device itself: the index lives where the agent
#: that reads it runs. The questions only read it.
TOOL_EFFECTS = {
    "init_codegraph": _effects.write(),
    "codegraph_reindex": _effects.write(),
    **{name: _effects.read() for name in native.TOOL_NAMES if name != "codegraph_reindex"},
}
