"""Keeping a device's node current: the server offers, the node replaces itself.

A node already knows how to replace its own binary (``grid_node_go/internal/
selfupdate``) and accepts one control message to do it. What was missing is the
*offer*: nobody told it when its build was older than the server's. So a device
kept whatever it was installed with, forever - a fix shipped today reached a
laptop only if its owner reinstalled by hand.

This module builds that offer from what the server already serves: the binary
at ``/node/bin/<target>``, its sha256, and the version written next to it by
``grid_node_go/build.sh``. On every hello the hub compares the node's version
with that file and, when the server's is newer, sends one update message.

Nothing here fails a connection: no binary, no version file or no server URL
means no offer, and the device keeps working as it did.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from core.paths import project_root

#: ``<goos> <goarch>`` as a node reports it in its hello, to the name we serve.
TARGETS: Dict[str, str] = {
    "linux amd64": "grid-node-linux-amd64",
    "linux arm64": "grid-node-linux-arm64",
    "android arm64": "grid-node-android-arm64",
    "windows amd64": "grid-node-windows-amd64.exe",
}

#: Where the build writes its binaries, in the order they are looked for.
#: ``apps/node/grid_node/bin`` — исходный checkout, ``grid_node/bin`` — wheel.
DEFAULT_ROOTS = ("dist/grid-node", "apps/node/grid_node/bin", "grid_node/bin")

_VERSION = re.compile(r"\d+(?:\.\d+)*")


def binary_roots() -> List[Path]:
    """Directories a compiled node may be in, from this checkout or a deployment."""
    roots: List[Path] = []
    override = os.environ.get("GRID_NODE_BIN_DIR")
    if override:
        roots.append(Path(override))
    base = project_root(__file__)
    roots.extend(base / name for name in DEFAULT_ROOTS)
    return roots


def target_for(platform: str) -> Optional[str]:
    """The served binary for a node's platform, e.g. ``linux amd64``."""
    key = " ".join(str(platform or "").replace("/", " ").replace("_", " ").split()).lower()
    return TARGETS.get(key)


def find_binary(target: str, roots: Optional[Iterable[Path]] = None) -> Optional[Path]:
    for root in roots if roots is not None else binary_roots():
        candidate = Path(root) / target
        if candidate.is_file():
            return candidate
    return None


def version(roots: Optional[Iterable[Path]] = None) -> str:
    """The version of the builds this server hands out; empty when it is not written.

    ``grid_node_go/build.sh`` writes it next to the binaries. Without it there is
    no honest answer to "is this device behind", so no update is offered.
    """
    for root in roots if roots is not None else binary_roots():
        marker = Path(root) / "VERSION"
        try:
            text = marker.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    return ""


def _key(value: str) -> tuple:
    """``0.3.0-go`` -> ``(0, 3, 0)``: comparable, and tolerant of a suffix."""
    match = _VERSION.search(value or "")
    return tuple(int(part) for part in match.group(0).split(".")) if match else ()


def is_older(current: str, wanted: str) -> bool:
    """Whether the device's build is behind the server's.

    An unreadable or equal version is never "older": a downgrade is not an
    update, and a node whose version cannot be read keeps working.
    """
    left, right = _key(current), _key(wanted)
    if not left or not right or left == right:
        return False
    return left < right


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def update_message(hello: Dict[str, Any], *, server: str,
                   roots: Optional[Iterable[Path]] = None) -> Optional[Dict[str, Any]]:
    """The ctl message that updates this device, or None when it is current.

    ``server`` is the address the device reached the server on: the update URL
    is built from it, so the node downloads from where it already is.
    """
    base = (server or "").strip().rstrip("/")
    if not base:
        return None
    wanted = version(roots)
    current = str(hello.get("node") or "")
    if not wanted or not is_older(current, wanted):
        return None
    target = target_for(str(hello.get("platform") or ""))
    if target is None:
        return None
    binary = find_binary(target, roots)
    if binary is None:
        return None
    try:
        digest = sha256(binary)
    except OSError:
        return None
    return {"type": "update", "url": f"{base}/node/bin/{target}", "sha256": digest}
