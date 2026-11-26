"""What the review agents may write and read in a workbench.

``propose_change`` records one concrete change: a JSON file in the workbench's
``proposals/`` directory. ``save_triage_report`` records the preliminary
report an admin reads first: the kind of report, how bad it is and what the
cause is. ``read_recent_logs`` reads the server's log tail (scrubbed) when the
case alone does not say what broke.

The review page (web_chat.review.agents) collects both files after the run and
stores them with the review. The fields are checked here, so what reaches the
admins is well formed: a known cause and kind, evidence, and a diff whose
paths stay inside ``source/``.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import List

from agents import function_tool

from utils import confined_fs
from utils.path_utils import resolve_agent_path_auto

PROPOSALS_DIR = "proposals"
REPORT_JSON = "report.json"
REPORT_MD = "report.md"
#: Where the server keeps the review agents' logs, seen from a workbench root.
LOG_DIRS = ("../logs", "logs", "../../logs")
#: The browser-side report, when no server log is at hand.
CLIENT_CASE = "case/client.json"
CAUSES = (
    "routing",
    "prompt",
    "tool_description",
    "tool_bug",
    "missing_tool",
    "context",
    "model",
    "policy",
    "framework_bug",
    "user_expectation",
)
CONFIDENCE = ("high", "medium", "low")
#: What a report can be about: a defect, an idea, a confusing interface, a question.
KINDS = ("bug", "idea", "ux", "question")
SEVERITIES = ("critical", "high", "medium", "low", "info")
#: Kind spellings the agent may reach for, mapped to the kind they mean.
KIND_ALIASES = {
    "defect": "bug", "error": "bug", "issue": "bug", "crash": "bug",
    "feature": "idea", "improvement": "idea", "suggestion": "idea", "enhancement": "idea",
    "design": "ux", "usability": "ux", "ui": "ux",
    "ask": "question", "help": "question", "howto": "question",
}
MAX_TEXT = 40_000
#: Most log lines one call returns, and how much of a file it looks through.
MAX_LOG_LINES = 500
MAX_LOG_SCAN = 4000

# "--- a/path" and "+++ b/path" (or /dev/null) of a unified diff.
_DIFF_PATH = re.compile(r"^(?:---|\+\+\+) (\S+)", re.MULTILINE)


def _diff_problems(change: str) -> list[str]:
    """Why *change* is not a unified diff of files under source/; empty when it is."""
    paths = _DIFF_PATH.findall(change)
    if not paths:
        return ["change must be a unified diff with --- a/<path> and +++ b/<path> lines"]
    problems = []
    for path in paths:
        if path == "/dev/null":
            continue
        if not path.startswith(("a/", "b/")):
            problems.append(f"diff path {path!r} must start with a/ or b/")
            continue
        relative = Path(path[2:])
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            problems.append(f"diff path {path!r} must stay inside source/")
    return problems


@function_tool
def propose_change(
    title: str,
    cause: str,
    summary: str,
    evidence: List[str],
    change: str = "",
    scenario: str = "",
    confidence: str = "medium",
) -> str:
    """Record one proposal for the admins: a cause, its evidence and, if you have one, the fix.

    Args:
        title: One line: what to fix.
        cause: One of routing, prompt, tool_description, tool_bug, missing_tool,
            context, model, policy, framework_bug, user_expectation.
        summary: What happened and why, in a few sentences.
        evidence: References such as "steps#4", "session#12",
            "source:examples/coder/config.yaml:120".
        change: A unified diff against source/ (paths a/<path> and b/<path>);
            empty when there is no code or config change.
        scenario: How to check the fix: the user's request and what the answer
            must do differently.
        confidence: high, medium or low.
    """
    problems = []
    if not title.strip():
        problems.append("title is empty")
    if cause not in CAUSES:
        problems.append(f"cause must be one of {', '.join(CAUSES)}")
    if not summary.strip():
        problems.append("summary is empty")
    if not [ref for ref in evidence if ref.strip()]:
        problems.append("evidence needs at least one reference")
    if confidence not in CONFIDENCE:
        problems.append(f"confidence must be one of {', '.join(CONFIDENCE)}")
    if change.strip():
        problems.extend(_diff_problems(change))
    if any(len(text) > MAX_TEXT for text in (summary, change, scenario)):
        problems.append(f"summary, change and scenario must each be at most {MAX_TEXT} characters")
    if problems:
        return "❌ Proposal not recorded: " + "; ".join(problems)

    proposal = {
        "title": title.strip()[:300],
        "cause": cause,
        "summary": summary.strip(),
        "evidence": [ref.strip() for ref in evidence if ref.strip()],
        "change": change.strip(),
        "scenario": scenario.strip(),
        "confidence": confidence,
        "created_at": time.time(),
    }
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.json"
    path = Path(resolve_agent_path_auto(f"{PROPOSALS_DIR}/{name}"))
    confined_fs.make_dirs(path.parent)
    confined_fs.write_text(path, json.dumps(proposal, ensure_ascii=False, indent=2))
    return f"✅ Proposal recorded: {proposal['title']}"


@function_tool
def save_triage_report(
    kind: str,
    severity: str,
    title: str,
    summary: str,
    root_cause: str,
    affected_files: List[str] = [],  # noqa: B006 - read, never changed
    recommendation: str = "",
    draft_patch: str = "",
) -> str:
    """Record the preliminary report the admins read before the full analysis.

    Call it once per review, before you answer: it is what the admin sees as
    the badges and summary of the review, and what the downloaded report begins
    with. When you also have a concrete code or config change, record it with
    propose_change as well.

    Args:
        kind: What the report is - bug, idea, ux or question.
        severity: How bad it is - critical, high, medium, low or info.
        title: One line naming the report.
        summary: What the user met, in a few sentences.
        root_cause: The cause you established, or what is still unknown.
        affected_files: Paths of source/ (or of Grid) the report touches; an
            empty list when the report names none.
        recommendation: What should be done, in a sentence or two.
        draft_patch: A unified diff against source/, when you already have one.
    """
    kind = (kind or "").strip().lower()
    kind = kind if kind in KINDS else KIND_ALIASES.get(kind, "bug")
    severity = (severity or "").strip().lower()
    if severity not in SEVERITIES:
        severity = "medium"
    title = (title or "").strip()
    if not title:
        return "❌ Report not recorded: title is empty"
    if not (summary or "").strip():
        return "❌ Report not recorded: summary is empty"
    files = [str(part).strip() for part in affected_files if str(part).strip()]
    report = {
        "kind": kind,
        "severity": severity,
        "title": title[:300],
        "summary": summary.strip(),
        "root_cause": (root_cause or "").strip(),
        "affected_files": files[:50],
        "recommendation": (recommendation or "").strip(),
        "draft_patch": (draft_patch or "").strip(),
        "created_at": time.time(),
    }
    if any(len(report[field]) > MAX_TEXT for field in ("summary", "root_cause", "recommendation", "draft_patch")):
        return f"❌ Report not recorded: summary, root_cause, recommendation and draft_patch must each be at most {MAX_TEXT} characters"
    json_path = Path(resolve_agent_path_auto(REPORT_JSON))
    confined_fs.make_dirs(json_path.parent)
    confined_fs.write_text(json_path, json.dumps(report, ensure_ascii=False, indent=2))
    confined_fs.write_text(Path(resolve_agent_path_auto(REPORT_MD)), _report_markdown(report))
    return f"✅ Report recorded: [{kind} / {severity}] {report['title']}"


def _report_markdown(report: dict) -> str:
    """The same report as a Markdown an admin reads without the JSON."""
    lines = [
        f"# {report['title']}",
        "",
        f"- Kind: {report['kind']}",
        f"- Severity: {report['severity']}",
    ]
    if report["affected_files"]:
        lines.append(f"- Affected files: {', '.join(report['affected_files'])}")
    lines += ["", "## Summary", "", report["summary"], ""]
    if report["root_cause"]:
        lines += ["## Root cause", "", report["root_cause"], ""]
    if report["recommendation"]:
        lines += ["## Recommendation", "", report["recommendation"], ""]
    if report["draft_patch"]:
        lines += ["## Draft patch", "", "```diff", report["draft_patch"], "```", ""]
    return "\n".join(lines)


@function_tool
def read_recent_logs(lines: int = 120, query: str = "") -> str:
    """Read the tail of the server's logs, with secrets scrubbed.

    Use it when the case does not show what actually failed (an error the agent
    only reported, a crash outside the conversation). When there is no server
    log here, the browser-side report (case/client.json) is shown instead.

    Args:
        lines: How many of the newest matching lines to return, 1-500.
        query: Return only lines containing this text (case-insensitive).

    Read-only: it is declared as such in ``TOOL_EFFECTS`` below, which is what
    the action policy reads (``@function_tool`` takes no ``read_only``).
    """
    from web_chat.review.redact import redact_text

    try:
        wanted = max(1, min(int(lines or 120), MAX_LOG_LINES))
    except (TypeError, ValueError):
        wanted = 120
    query = (query or "").strip()
    base = Path(os.path.abspath(resolve_agent_path_auto(".")))
    files = _log_files(base)
    if not files:
        return _client_report(base, redact_text)
    shown: list[str] = []
    for path in files:
        try:
            tail = confined_fs.read_text(path).splitlines()[-MAX_LOG_SCAN:]
        except (OSError, ValueError) as exc:
            shown.append(f"# {path.name}: unreadable ({exc})")
            continue
        if query:
            tail = [line for line in tail if query.lower() in line.lower()]
        if not tail:
            continue
        shown.append(f"# {path.name} - last {min(len(tail), wanted)} of {len(tail)} lines")
        shown.extend(tail[-wanted:])
        break
    if not shown:
        return f"No log line matches {query!r}." if query else "The logs beside the workbench are empty."
    body = redact_text("\n".join(shown))
    return body[:MAX_TEXT] + ("\n…[more lines left out]" if len(body) > MAX_TEXT else "")


def _log_files(base: Path) -> list[Path]:
    """The newest server log files beside a workbench, if any."""
    for part in LOG_DIRS:
        directory = Path(os.path.abspath(base / part))
        if not directory.is_dir():
            continue
        found = sorted(
            (path for path in directory.glob("*.log") if path.is_file()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        if found:
            return found[:3]
    return []


def _client_report(base: Path, redact_text) -> str:
    """What the browser recorded, when no server log is at hand."""
    path = base / CLIENT_CASE
    try:
        text = confined_fs.read_text(path)
    except (OSError, ValueError):
        return (
            "No server log is kept beside the workbench and no browser report "
            "(case/client.json) was frozen. Read case/ instead."
        )
    return redact_text("# no server log; the browser report case/client.json\n\n" + text)[:MAX_TEXT]


# Where these tools act (utils.tool_isolation): in the server, inside the run's workspace
from utils.tool_isolation import WORKSPACE as _WORKSPACE  # noqa: E402

TOOL_ISOLATION = {
    "propose_change": _WORKSPACE,
    "save_triage_report": _WORKSPACE,
    "read_recent_logs": _WORKSPACE,
}

# What these tools do (utils.tool_effects), for the action policy
from utils import tool_effects as _effects  # noqa: E402

TOOL_EFFECTS = {
    "propose_change": _effects.write(),
    "save_triage_report": _effects.write(),
    "read_recent_logs": _effects.read(),
}
