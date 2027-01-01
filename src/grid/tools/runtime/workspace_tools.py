"""
Workspace tools - what a directory holds, stated as a fact.

An empty CodeGraph index says only that there is no source code to index; it
says nothing about the other files of the directory. workspace_overview lists
the directory itself, so an agent never has to infer its contents.
"""

import json
import os
import sys
from itertools import islice
from pathlib import Path
from typing import Any, List, Optional, Tuple

# Корень checkout (pyproject.toml + src/grid) или site-packages в wheel.
_GRID_ROOT = Path(__file__).resolve()
for _parent in _GRID_ROOT.parents:
    if (_parent / "pyproject.toml").is_file() and (_parent / "src" / "grid").is_dir():
        _GRID_ROOT = _parent
        break
else:
    _GRID_ROOT = _GRID_ROOT.parents[2]
sys.path.insert(0, str(_GRID_ROOT))

from agents import RunContextWrapper, function_tool
from utils import tool_effects as _effects
from utils.path_utils import display_agent_path_from_ctx, extra_roots, resolve_agent_path_from_ctx
from utils.tool_isolation import WORKSPACE as _WORKSPACE

#: Entries listed per directory; the rest is counted.
MAX_ENTRIES = 60
#: Children counted per listed directory before it reads "N+".
COUNT_LIMIT = 1000
#: Paths one device scan reads before it stops: enough to know a folder by sight.
DEVICE_SCAN_LIMIT = 1000
#: Names that tools and the framework create, not the user.
SERVICE_NAMES = {
    ".git", ".gitignore", ".beads", ".beads.gate.lock", ".codegraph", ".grid",
    "__pycache__", "node_modules", ".venv", "venv",
}


def _human_size(size: int) -> str:
    """A size in bytes as a person reads it: ``512 B``, ``1.2 KB``, ``3.4 MB``."""
    value = float(max(int(size), 0))
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _children_text(count: int) -> str:
    """How many entries a folder holds, capped; -1 is a folder it cannot read."""
    if count < 0:
        return "unreadable"
    return f"{COUNT_LIMIT}+ items" if count > COUNT_LIMIT else f"{count} items"


def _children(path: Path) -> str:
    """How many entries a directory holds, capped."""
    try:
        with os.scandir(path) as it:
            count = sum(1 for _ in islice(it, COUNT_LIMIT + 1))
    except OSError:
        return "unreadable"
    return _children_text(count)


def _entry_lines(label: str, rows: List[Tuple[str, str, str]]) -> List[str]:
    """One folder as lines: its summary first, then dirs, then files.

    ``rows`` are ``(name, kind, detail)``: kind is ``"dir"`` or ``"file"`` and
    detail is what the parentheses say - a size for a file, an item count for a
    folder. The device's own folder is rendered by this too, so an agent reads
    the same text whichever machine its work happens on.
    """
    user = [row for row in rows if row[0] not in SERVICE_NAMES]
    summary = f"{label}: {len(rows)} entries, {len(user)} of them not service entries"
    if not user:
        summary += " - no user files"
    lines = [summary]
    for name, kind, detail in rows[:MAX_ENTRIES]:
        mark = "  [service]" if name in SERVICE_NAMES else ""
        if kind == "dir":
            lines.append(f"  {name}/  ({detail}){mark}" if detail else f"  {name}/{mark}")
        else:
            lines.append(f"  {name}  ({detail}){mark}")
    if len(rows) > MAX_ENTRIES:
        lines.append(f"  ... and {len(rows) - MAX_ENTRIES} more")
    return lines


def _listing(path: Path, label: str) -> List[str]:
    """One directory as lines: its summary first, then dirs, then files."""
    try:
        entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        return [f"{label}: unreadable ({exc.strerror or exc})"]
    rows: List[Tuple[str, str, str]] = []
    for entry in entries:
        if entry.is_dir():
            rows.append((entry.name, "dir", _children(entry)))
            continue
        try:
            rows.append((entry.name, "file", _human_size(entry.stat().st_size)))
        except OSError:
            rows.append((entry.name, "file", "unreadable"))
    return _entry_lines(label, rows)


def _device_target():
    """(target, error) where this run's files live: the chat's device, or here.

    ``target`` is None when the work is on the server; ``error`` is what the
    agent is told when the chat is pointed at a device that is not connected -
    an overview of the server's disk would be the wrong folder entirely.
    """
    try:
        from core.devices import execution
    except Exception:  # pragma: no cover - a deployment without devices
        return None, None
    try:
        return execution.chosen(), None
    except execution.DeviceError as exc:
        return None, f"❌ Overview error: {exc}"


def _device_label(target: Any, directory: str) -> str:
    """The folder this overview is of, as the device itself names it."""
    relative = (directory or ".").strip() or "."
    root = str(getattr(target, "workdir", "") or "").rstrip("\\/")
    absolute = relative[:1] in ("/", "\\") or (len(relative) > 1 and relative[1] == ":")
    if absolute:
        return relative
    if relative in (".", "./", ".\\"):
        return root or "."
    separator = "\\" if getattr(target, "windows", False) else "/"
    return f"{root}{separator}{relative}" if root else relative


def _device_has(target: Any, method: str) -> bool:
    """Whether the device's node brings *method*: skip what it does not have."""
    try:
        from core.devices.hub import hub

        tools = getattr(hub().get(target.user, target.device_id), "tools", None)
    except Exception:  # noqa: BLE001 - an unknown node answers the call with its own error
        return True
    return not isinstance(tools, dict) or method in tools


def _node_paths(answer: str) -> List[str]:
    """The paths a node's ``fs_glob`` answered, slash separated."""
    lines = [line.strip() for line in (answer or "").splitlines() if line.strip()]
    if not lines or lines[0].casefold().startswith(("no files matched", "no matches")):
        return []
    paths: List[str] = []
    for line in lines[1:]:
        # A note a node may append; a path of its own may well start with "(".
        if line == "(limit reached)" or line.startswith("... "):
            continue
        paths.append(line.replace("\\", "/"))
    return paths


def _device_entries(listing: Any) -> Optional[List[Tuple[str, str, str]]]:
    """A node's ``entries`` of a folder as (name, kind, detail) rows.

    None when the answer has no ``entries``: an older node lists only the
    subfolders for its picker, and the scan below names what else it has.
    """
    raw = listing.get("entries") if isinstance(listing, dict) else None
    if not isinstance(raw, list):
        return None
    rows: List[Tuple[str, str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        kind = item.get("kind")
        if kind not in ("dir", "file"):
            kind = "dir" if "children" in item else "file"
        if item.get("unreadable"):
            detail = "unreadable"
        elif kind == "dir":
            detail = _children_text(int(item.get("children") or 0))
        else:
            detail = _human_size(int(item.get("size") or 0))
        rows.append((name, kind, detail))
    # Folders first, then files, each by name: the server's listing's order.
    rows.sort(key=lambda row: (row[1] != "dir", row[0].lower()))
    return rows


def _device_listing(target: Any, directory: str) -> List[str]:
    """One folder of the device as lines, exactly as the server's own folder is.

    A node that brings ``entries`` (``fs_list_dirs``) says every item of the
    folder with its size and, for a folder, how many items it holds - hidden
    service ones included. An older node is scanned with ``fs_glob``, which
    names what is there but not how big it is.
    """
    from core.devices import execution

    label = _device_label(target, directory)
    relative = (directory or ".").strip() or "."
    folders: List[str] = []
    files: List[str] = []
    failures: List[str] = []

    # A folder picker knows the subfolders, hidden service folders aside.
    listing: Any = None
    if _device_has(target, "fs_list_dirs"):
        try:
            listing = json.loads(execution.call(target, "fs_list_dirs", {"path": relative}) or "null")
        except Exception:  # noqa: BLE001 - no JSON from the picker: the scan below names folders
            listing = None
    rows = _device_entries(listing)
    if rows is not None:
        lines = _entry_lines(label, rows)
        if isinstance(listing, dict) and listing.get("entries_truncated"):
            lines.append("  (the node listed the first entries only)")
        return lines
    if isinstance(listing, dict):
        for item in listing.get("dirs") or []:
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name:
                folders.append(name)

    # The scan names the files of the folder, and the folders it walks into.
    try:
        answer = execution.call(
            target,
            "fs_glob",
            {"pattern": "*", "directory": relative, "max_results": DEVICE_SCAN_LIMIT},
        )
    except Exception as exc:  # noqa: BLE001 - the node's failure is the agent's to read
        answer, failures = "", [str(exc)]
    for path in _node_paths(answer):
        if "/" in path:
            folders.append(path.split("/", 1)[0])
        else:
            files.append(path)

    folders = sorted({name for name in folders if name not in ("", ".", "..")}, key=str.lower)
    files = sorted(set(files), key=str.lower)
    scanned: List[Tuple[str, str, str]] = [(name, "dir", "") for name in folders]
    scanned += [(name, "file", "file") for name in files]
    if not scanned and failures:
        return [f"{label}: unreadable ({failures[0]})"]
    lines = _entry_lines(label, scanned)
    for failure in failures:
        lines.append(f"  (files could not be listed: {failure})")
    return lines


@function_tool
def workspace_overview(context: RunContextWrapper, directory: str = ".") -> str:
    """
    Lists what a directory and the other spaces of the run (such as /user) hold.

    When the chat works on the user's device (execution_target), it lists that
    folder of the device instead, and nothing of the server.

    Args:
        directory: Directory to list (default: the workspace)
    """
    target, failure = _device_target()
    if failure:
        return failure
    if target is not None:
        name = str(getattr(target, "name", "") or getattr(target, "device_id", ""))
        try:
            from core.devices import execution

            platform_label = execution.platform_label(target.platform)
        except Exception:  # pragma: no cover - the node's platform is cosmetic
            platform_label = str(getattr(target, "platform", "") or "")
        header = f"🖥 {name} ({platform_label}), working folder {target.workdir or '.'}"
        return "\n".join([header, *_device_listing(target, directory)])
    try:
        base = Path(resolve_agent_path_from_ctx(directory or ".", context))
    except ValueError as exc:
        return f"❌ Error: {exc}"
    shown = display_agent_path_from_ctx(directory or ".", context)
    if not base.is_dir():
        return f"❌ Not a directory: {shown}"
    lines = _listing(base, shown)
    factory: Any = getattr(getattr(context, "context", None), "factory", None)
    for prefix, host in extra_roots(factory):
        if host != base.resolve():
            lines.append("")
            lines.extend(_listing(host, prefix))
    return "\n".join(lines)


# Where this tool acts (utils.tool_isolation): the server, inside the run's spaces;
# with a device target it reads that device's working folder, as the file tools do
TOOL_ISOLATION = {
    "workspace_overview": _WORKSPACE,
}

# What this tool does (utils.tool_effects), for the action policy
TOOL_EFFECTS = {
    "workspace_overview": _effects.read("directory"),
}

#: This tool works where the code is: on the chat's device when it has one, so
#: an auto-run ``${working_directory}`` of it means the device's own folder
#: (core.factory.auto_run reads this, as it reads TOOL_ISOLATION).
TOOL_EXECUTES_ON_DEVICE = {
    "workspace_overview": True,
}
