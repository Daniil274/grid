"""The server's own copy of a remote device's code, so an index can read it.

A device's files are not paths of this server: a node on another machine can be
walked only by asking it (``fs_glob``/``fs_list_dirs`` + ``fs_read``, the node's
system methods, ``core.devices.execution``). CodeGraph still has to answer for
that code - the agent's questions are about the files it is editing - so the
sources are copied into one folder of this server per device and working folder:

    ~/.grid/device-codeindex/<user>/<device id>/<sha1(workdir)[:16]>/

The copy is deliberately a *source* mirror, not a working directory:

* only files of a language the index reads (``core.codeindex.languages``) are
  brought over, and never a file bigger than ``MAX_FILE_BYTES``;
* ``SKIP_DIRS`` (``.git``, ``node_modules``, ``.grid``, ...) and dot-folders are
  never entered, so the mirror's own ``.grid/codeindex.db`` is never indexed;
* a file is rewritten only when its content changed, so ``indexer.build`` stays
  incremental: an unchanged sync costs a hash per file and nothing else;
* a file that vanished from the device is removed from the mirror, and the
  index drops it on the next build.

``.grid/device_mirror.json`` says when the mirror was taken and from where; it
is what ``init_codegraph`` and the ``codeindex`` MCP server quote to the agent
instead of the server's own path.

The mirror is written by ``init_codegraph`` (it has the run's device lease); the
index server only reads it, because it has no socket to the node.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

from core.codeindex.indexer import SKIP_DIRS, iter_source_files
from core.codeindex.languages import MAX_FILE_BYTES, language_of
from utils.grid_paths import get_grid_home

logger = logging.getLogger("grid.devices")

#: Where the mirrors live; a deployment (and a test) may put them elsewhere.
MIRROR_ROOT_ENV = "GRID_DEVICE_MIRROR_ROOT"
#: The folder inside a mirror that holds its own bookkeeping, as everywhere else.
MIRROR_DIR = ".grid"
#: What the mirror says about itself: device, folder, when it was taken.
MIRROR_META = "device_mirror.json"

#: A file read in pages: the node caps one answer's characters, so a long file
#: arrives in several. More pages than this is not source anyone reads.
MAX_PAGES = 40

#: The node's own words for "there is more of this file".
_PAGE_MARK = re.compile(r"\[truncated at \d+ characters; read on with offset=(\d+)\]")
#: The node's words for a file it will not hand over as text.
_BINARY_MARK = "base64 of the first"
_NO_LINES = "no lines at offset"
#: A glob's answer: a header line, then one relative path per line.
_NO_MATCH = "No files matched"

_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


class MirrorUnavailable(RuntimeError):
    """The device cannot hand its files over: no reading method, or none that lists."""


# -- where a mirror lives -----------------------------------------------------------------
def mirror_root() -> Path:
    """The folder every device's mirror lives under (``GRID_DEVICE_MIRROR_ROOT`` or ~/.grid)."""
    configured = (os.environ.get(MIRROR_ROOT_ENV) or "").strip()
    return Path(configured).expanduser() if configured else get_grid_home() / "device-codeindex"


def _safe(value: Any, fallback: str) -> str:
    """One path element a device or a user named, safe to join to a server path."""
    text = _SAFE.sub("_", str(value or "").strip()).strip("._-")
    return (text or fallback)[:64]


def relative_parts(value: Any) -> List[str]:
    """The path elements of a device-relative directory, with ``.``/``..`` dropped.

    The mirror is a server folder: a device path never decides where inside it a
    file lands, so both kinds of dot element are collapsed rather than honoured.
    """
    text = str(value or "").strip().replace("\\", "/")
    return [part for part in PurePosixPath(text).parts if part not in ("", ".", "/", "..")]


def mirror_path(user: str, device_id: str, workdir: str, subdirectory: str = "") -> Path:
    """The server folder that mirrors *workdir* of a device, optionally a folder inside it.

    One folder per (user, device, working folder), so two devices with the same
    path on them never share an index, and a device that changes its working
    folder gets another one instead of a stale mix of both.
    """
    digest = hashlib.sha1(str(workdir or "").encode("utf-8")).hexdigest()[:16]
    root = mirror_root() / _safe(user, "local") / _safe(device_id, "device") / digest
    parts = relative_parts(subdirectory)
    return root.joinpath(*parts) if parts else root


def read_meta(mirror: str | Path) -> Dict[str, Any]:
    """What a mirror says about itself: ``{}`` when it has never been synced."""
    path = Path(mirror) / MIRROR_DIR / MIRROR_META
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# -- what one sync did --------------------------------------------------------------------
@dataclass
class MirrorReport:
    """One sync of a device's working folder, in the terms a person asks about."""

    root: Path
    files: int = 0
    bytes: int = 0
    written: int = 0
    unchanged: int = 0
    removed: int = 0
    skipped_large: int = 0
    errors: List[str] = field(default_factory=list)
    synced_at: str = ""
    incomplete: bool = False
    prefix: str = ""

    def text(self) -> str:
        parts = [f"{self.files} files"]
        if self.written:
            parts.append(f"{self.written} changed")
        if self.unchanged:
            parts.append(f"{self.unchanged} unchanged")
        if self.removed:
            parts.append(f"{self.removed} removed")
        if self.skipped_large:
            parts.append(f"{self.skipped_large} too large")
        if self.errors:
            parts.append(f"{len(self.errors)} unreadable")
        if self.incomplete:
            parts.append("incomplete: the limit was reached")
        return ", ".join(parts)


# -- asking the node ----------------------------------------------------------------------
def _tools(target: Any) -> set:
    """The methods the device's node offers."""
    try:
        from core.devices import execution

        device = execution.hub().get(target.user, target.device_id)
        return set(getattr(device, "tools", None) or {})
    except Exception:  # noqa: BLE001 - a node that cannot be asked answers nothing
        return set()


def _join(directory: str, name: str) -> str:
    """*name* inside *directory*, relative to the device's working folder, posix style."""
    base = str(directory or "").strip().strip("/")
    return name if base in ("", ".") else f"{base}/{name}"


async def _entries(target: Any, directory: str) -> Optional[Tuple[List[Dict[str, Any]], bool]]:
    """One folder's items as the node lists them; None when it cannot describe them.

    ``entries`` is the newer field of ``fs_list_dirs`` (size and children for
    every item, hidden ones included; ``entries_truncated`` when the folder held
    more than the limit). A node without it answers None, and the caller falls
    back to a glob: old nodes keep working, they just cost more calls.
    """
    from core.devices import execution

    try:
        answer = await execution.call_in_device(
            target, "fs_list_dirs", {"path": directory or ".", "entries": True, "max_entries": 1000}
        )
        payload = json.loads(answer)
    except Exception:  # noqa: BLE001 - an unreadable listing is no listing
        return None
    if not isinstance(payload, dict) or "entries" not in payload:
        return None
    entries = payload.get("entries")
    items = [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []
    return items, bool(payload.get("entries_truncated"))


def _indexable(name: str, size: Optional[int]) -> bool:
    """Whether one item of a folder is a source file the index would read."""
    if language_of(Path(name)) is None:
        return False
    return size is None or size <= MAX_FILE_BYTES


async def _tree(target: Any, start: str, max_files: int) -> Optional[Tuple[List[Tuple[str, Optional[int]]], bool]]:
    """Every source file under *start* with its size when known; None without ``entries``."""
    found: List[Tuple[str, Optional[int]]] = []
    queue: deque[str] = deque([start or "."])
    visited: set = set()
    described = False
    truncated = False
    while queue:
        directory = queue.popleft()
        if directory in visited:
            continue
        visited.add(directory)
        listing = await _entries(target, directory)
        if listing is None:
            if not described:
                return None
            # A folder this node describes nothing about is empty (its `entries`
            # is omitted when empty), not a reason to walk the tree another way.
            listing = ([], False)
        entries, over = listing
        described = True
        truncated = truncated or over
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            kind = str(entry.get("kind") or ("dir" if entry.get("children") is not None else "file"))
            if kind == "dir":
                if name in SKIP_DIRS or name.startswith(".") or entry.get("unreadable"):
                    continue
                queue.append(_join(directory, name))
                continue
            size = entry.get("size")
            bytes_ = int(size) if isinstance(size, (int, float)) and not isinstance(size, bool) else None
            if not _indexable(name, bytes_):
                continue
            found.append((_join(directory, name), bytes_))
            if len(found) >= max_files:
                return found, True
    return found, truncated


async def _glob(target: Any, start: str, max_files: int) -> Tuple[List[Tuple[str, Optional[int]]], bool]:
    """Every source file under *start* by a glob - the way a node without ``entries`` answers."""
    from core.devices import execution

    answer = await execution.call_in_device(
        target,
        "fs_glob",
        {"pattern": "**/*", "directory": start or ".", "max_results": min(max_files + 1, 5000)},
    )
    if _NO_MATCH in answer:
        return [], False
    prefix = "" if (start or ".") in ("", ".") else str(start).strip("/")
    found: List[Tuple[str, Optional[int]]] = []
    lines = [line.strip() for line in answer.splitlines()]
    # The node opens its answer with "N match(es) for ... :": that line is not a path.
    if lines and "match(es) for" in lines[0]:
        lines = lines[1:]
    for name in lines:
        if not name or name.startswith("…"):
            continue
        parts = PurePosixPath(name).parts
        if any(part in SKIP_DIRS or part.startswith(".") for part in parts[:-1]):
            continue
        if not _indexable(name, None):
            continue
        found.append((_join(prefix, name), None))
        if len(found) > max_files:
            return found[:max_files], True
    return found, False


async def _read_source(target: Any, relative: str) -> Tuple[Optional[str], str]:
    """One source file's text, in as many pages as the node's own cap needs.

    Two shapes are the node's: the whole file at once (grid-node), and a page
    ending in its own "read on with offset=N" marker when the file is longer
    than one answer. Both are read the same way here, so a long file is mirrored
    whole instead of being indexed as its first page.
    """
    from core.devices import execution

    parts: List[str] = []
    offset = 0
    for _page in range(MAX_PAGES):
        arguments: Dict[str, Any] = {"filepath": relative, "limit_lines": 0}
        if offset:
            arguments["offset"] = offset
        try:
            answer = await execution.call_in_device(target, "fs_read", arguments)
        except Exception as exc:  # noqa: BLE001 - one unreadable file is not a failed sync
            return None, f"{relative}: {exc}"
        if _BINARY_MARK in answer:
            return None, f"{relative}: the device hands back a binary file"
        match = _PAGE_MARK.search(answer)
        if match:
            parts.append(answer[: match.start()].rstrip("\n"))
            offset = int(match.group(1))
            continue
        if answer.startswith(_NO_LINES) or _NO_LINES in answer:
            break
        parts.append(answer)
        break
    else:
        return None, f"{relative}: the device's file is longer than {MAX_PAGES} pages"
    return "\n".join(parts), ""


# -- writing the mirror -------------------------------------------------------------------
def _store(root: Path, relative: str, data: bytes) -> bool:
    """Write one file of the mirror; False when it already holds exactly this."""
    destination = root / relative
    digest = hashlib.sha1(data).hexdigest()
    try:
        if destination.is_file() and hashlib.sha1(destination.read_bytes()).hexdigest() == digest:
            # Untouched: the index's own (mtime, size) shortcut keeps this file
            # out of the next build, which is what makes a resync cheap.
            return False
    except OSError:
        pass
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(destination.parent), prefix=".mirror-", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return True


def _sweep(root: Path, seen: set, prefix: str) -> int:
    """Remove mirrored files the device no longer has (``.grid`` is never touched)."""
    removed = 0
    for path in iter_source_files(root):
        relative = path.relative_to(root).as_posix()
        if prefix and not (relative == prefix or relative.startswith(prefix + "/")):
            continue
        if relative in seen:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
        parent = path.parent
        while parent != root and parent.is_dir() and not any(parent.iterdir()):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    return removed


def _write_meta(root: Path, report: MirrorReport, target: Any) -> None:
    meta = {
        "device_id": str(getattr(target, "device_id", "")),
        "device_name": str(getattr(target, "name", "")),
        "workdir": str(getattr(target, "workdir", "")),
        "platform": str(getattr(target, "platform", "")),
        "synced_at": report.synced_at,
        "files": report.files,
        "bytes": report.bytes,
        "incomplete": report.incomplete,
        "prefix": report.prefix,
    }
    folder = root / MIRROR_DIR
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / MIRROR_META).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:  # a mirror without its note still indexes
        logger.warning("The mirror note of %s could not be written: %s", root, exc)


async def mirror_device_folder(
    target: Any,
    directory: str = ".",
    *,
    max_files: int = 5000,
    concurrency: int = 6,
) -> MirrorReport:
    """Copy the device's source files into the server's mirror of its working folder.

    *directory* is the device path to sync (``"."`` - its working folder); the
    files keep their path relative to that folder, so ``src/app.py`` on the
    device is ``<mirror>/src/app.py`` here and the index's answers name
    ``src/app.py``, exactly as the device's own tools do.

    Raises :class:`MirrorUnavailable` when the node offers no way to list and
    read its files: that is a device that cannot be indexed, not an empty one.
    """
    tools = _tools(target)
    if "fs_read" not in tools:
        raise MirrorUnavailable(f"the node of device {getattr(target, 'name', '?')} offers no fs_read")
    if "fs_list_dirs" not in tools and "fs_glob" not in tools:
        raise MirrorUnavailable(f"the node of device {getattr(target, 'name', '?')} lists no files")

    start = str(directory or ".").strip() or "."
    listed: Optional[Tuple[List[Tuple[str, Optional[int]]], bool]] = None
    if "fs_list_dirs" in tools:
        listed = await _tree(target, start, max_files)
    if listed is None:
        if "fs_glob" not in tools:
            raise MirrorUnavailable("the node lists no folders it can also read")
        listed = await _glob(target, start, max_files)
    wanted, truncated = listed

    root = mirror_path(target.user, target.device_id, target.workdir)
    report = MirrorReport(root=root, incomplete=truncated)
    report.prefix = "" if start in (".", "") else start.strip("/")
    try:
        (root / MIRROR_DIR).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise MirrorUnavailable(f"the mirror {root} cannot be written: {exc}") from exc

    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def one(relative: str, size: Optional[int]) -> Optional[int]:
        if size is not None and size > MAX_FILE_BYTES:
            report.skipped_large += 1
            return None
        async with semaphore:
            text, problem = await _read_source(target, relative)
        if text is None:
            report.errors.append(problem)
            return None
        data = text.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            report.skipped_large += 1
            return None
        if _store(root, relative, data):
            report.written += 1
        else:
            report.unchanged += 1
        return len(data)

    sizes = await asyncio.gather(*(one(relative, size) for relative, size in wanted))
    report.files = len(wanted) - report.skipped_large - len(report.errors)
    report.bytes = sum(size for size in sizes if size)
    report.synced_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    if not truncated:
        report.removed = await asyncio.to_thread(
            _sweep, root, {relative for relative, _size in wanted}, report.prefix
        )
    _write_meta(root, report, target)
    logger.info("Mirrored %s of device %s (%s): %s", start, target.name, report.root, report.text())
    return report
