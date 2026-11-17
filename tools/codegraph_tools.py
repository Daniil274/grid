"""
CodeGraph tools - keep the workspace's code graph index ready.

The agents ask where a symbol is, who calls it and what breaks. The answers come
from ``core.codeindex``, an index GRID builds itself in this process: Python is
read by its own parser, other languages by a scanner, and everything lands in
one SQLite file (``.grid/codeindex.db``). Nothing is downloaded, spawned or sent
to a container.

``init_codegraph`` builds that index, or brings an existing one up to date, so an
agent's auto_run_tools can make the index usable before the model is first
asked. The tool names, their schemas and their answer shape stay the ones the
prompts and skills already know.

The default - and a directory that names the workspace itself - indexes every
space the run reaches, not only its workspace: the spaces beside it (a chat
works in its own and reaches its project's and its user's) are part of the
filesystem the agent can see, so the index covers them too.
"""

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from agents import RunContextWrapper, function_tool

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
            f"ℹ Local code index of {where} is empty: 0 files indexed, so the codegraph tools have "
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
        "Symbols, callers, callees and impact are answered by the `codeindex` MCP server "
        "(python -m core.codeindex.mcp). Python is parsed exactly; other languages are "
        "read by a scanner, so their answers are marked approximate."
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


def _report(entries: List[Tuple[Path, Any, Any]], context: Any, seconds: float) -> str:
    """What the agent is told about every indexed space, and about the ones
    another run is still writing."""
    where = [_where(project, context) for project, _report_, _status in entries]
    if len(entries) == 1:
        project, report, status = entries[0]
        if report is None:
            return (
                f"ℹ Local code index of {where[0]} is still being written by an earlier run; "
                "call init_codegraph again in a moment."
            )
        return _one(where[0], report, status, seconds)

    lines = []
    for name, (_project, report, status) in zip(where, entries):
        if status is None:
            lines.append(f"  {name} — still being written by an earlier run, call init_codegraph again")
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
            f"ℹ Local code index of {names} is still being written by an earlier run; "
            "call init_codegraph again in a moment."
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
        "Symbols, callers, callees and impact are answered by the `codeindex` MCP server "
        "(python -m core.codeindex.mcp), over every space this run reaches. Python is parsed "
        "exactly; other languages are read by a scanner, so their answers are marked approximate."
    )
    errors = [error for _project, report, _status in entries if report for error in report.errors]
    if errors:
        shown = "; ".join(errors[:5])
        text += f"\nUnreadable: {len(errors)} file(s): {shown}"
    return text


def _timed_out(budget: float, startup: bool) -> str:
    message = (
        f"❌ Local code indexing did not finish within {budget:g} s, so the index is still "
        "incomplete. Continue with grep_tool/glob_tool/file_read."
    )
    if startup:
        message += (
            " The build continues in the background and the next call resumes it;"
            " call init_codegraph explicitly to wait for the full budget."
        )
    return message


async def _build(projects: List[Path], context: Any, budget: float, startup: bool) -> str:
    """Build every space's index in a worker thread and describe what they hold."""

    def work():
        import sqlite3

        from core.codeindex import build as build_index
        from core.codeindex import query, store

        done = []
        for project in projects:
            try:
                report = build_index(project)
                with store.open_for(project) as connection:
                    status = query.status(connection)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower():
                    raise
                # Another run is still writing this space's index, and it keeps
                # building there. Answering "empty" or "failed" would both be
                # a lie; the next call says what it holds by then.
                report = status = None
            done.append((project, report, status))
        return done

    try:
        # A thread cannot be stopped, so a timeout says the truth - the index is
        # incomplete - instead of pretending the build failed: the next call
        # resumes from what this one wrote.
        started = time.monotonic()
        entries = await asyncio.wait_for(asyncio.to_thread(work), budget)
        seconds = time.monotonic() - started
    except TimeoutError:
        return _timed_out(budget, startup)
    except Exception as exc:  # the tool answers, it does not raise
        logger.warning("The built-in code index failed", exc_info=True)
        return f"❌ Local code indexing is not available: {exc}"
    return _report(entries, context, seconds)


@function_tool
async def init_codegraph(context: RunContextWrapper, directory: str = ".") -> str:
    """
    Build the CodeGraph index of the project, or update an existing one. Idempotent.

    Args:
        directory: Path to one project directory (default: ".", every space the run reaches)
    """
    try:
        project = Path(resolve_agent_path_from_ctx(directory or ".", context))
    except ValueError as exc:
        return f"❌ Error: {exc}"
    # The default - and a directory that names the workspace itself - indexes
    # every space the run reaches: the workspace and the spaces beside it, so
    # the agent starts in context of the whole filesystem it can see. Any
    # other explicit directory stays that one directory.
    factory = getattr(getattr(context, "context", None), "factory", None)
    roots = run_roots(factory)
    projects = roots if project == roots[0] else [project]
    startup = bool(getattr(context, "operator_configured", False))
    budget = CODEGRAPH_STARTUP_TIMEOUT_SECONDS if startup else CODEGRAPH_TIMEOUT_SECONDS
    return await _build(projects, context, budget, startup)


def _codeindex_problem() -> str | None:
    """Why the built-in index cannot run here - it needs nothing but Python."""
    try:
        import core.codeindex  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - a broken install is a reason, not a crash
        return f"the built-in index is unavailable: {exc}"
    return None


#: The executor of the index: GRID's own, in this process. There is no second
#: one to fall back to - no program to install, nothing to spawn, no container.
_TOOL_BACKENDS = (
    Backend(tool="init_codegraph", name="codeindex", kind="native", cost=80,
            probe=_codeindex_problem,
            note="built by GRID itself: Python parsed exactly, other languages scanned"),
)
_register_backend(*_TOOL_BACKENDS)

TOOL_REQUIREMENTS = {
    "init_codegraph": Requires(
        backends=_TOOL_BACKENDS,
        hint="Nothing to install: the built-in index is part of GRID",
    ),
}
#: Which executor this tool runs on - read by the health report.
TOOL_BACKENDS = {"init_codegraph": _TOOL_BACKENDS}

CODEGRAPH_TOOLS = {
    "init_codegraph": init_codegraph,
}

# Runs in the server process, inside the run's workspace (utils/tool_isolation).
TOOL_ISOLATION = {
    "init_codegraph": _WORKSPACE,
}

# Writes its index, .grid/codeindex.db, into the workspace (utils/tool_effects).
TOOL_EFFECTS = {
    "init_codegraph": _effects.write(),
}
