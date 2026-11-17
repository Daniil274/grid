"""The register of backends, and the one way a tool reaches one."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .contract import Backend, Resolution
from .errors import BackendUnavailable, NoBackend

#: ``GRID_TOOL_BACKEND=beads_create:sqlite,web_search:local`` - or just a name,
#: which then applies to every tool that has a backend by that name.
PREFERENCE_ENV = "GRID_TOOL_BACKEND"

#: How long a described chain is reused. Probes are cheap; this only keeps a
#: page that lists many tools from probing the same service repeatedly.
DESCRIBE_TTL_SECONDS = 60.0

_lock = threading.Lock()
_backends: Dict[str, List[Backend]] = {}
_described: Dict[str, Tuple[float, Resolution]] = {}


def register(*items: Backend) -> None:
    """Declare backends; a same-named one of the same tool is replaced."""
    with _lock:
        for backend in items:
            chain = _backends.setdefault(backend.tool, [])
            chain[:] = [old for old in chain if old.name != backend.name]
            chain.append(backend)
            chain.sort(key=lambda b: b.order)
        _described.clear()


def reset(tool: Optional[str] = None) -> None:
    """Forget registrations and cached chains: one tool's, or all (for tests)."""
    with _lock:
        if tool is None:
            _backends.clear()
        else:
            _backends.pop(tool, None)
        _described.clear()


def backends(tool: str) -> List[Backend]:
    """The declared backends of *tool*, in the order they would be tried."""
    with _lock:
        return list(_backends.get(tool, ()))


def preferred(tool: str) -> Optional[str]:
    """The backend this machine asks for, from ``GRID_TOOL_BACKEND``."""
    raw = os.environ.get(PREFERENCE_ENV, "")
    chosen = None
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            name, backend = part.split(":", 1)
            if name.strip() == tool:
                chosen = backend.strip() or chosen
        else:
            chosen = chosen or part
    return chosen


def resolve(tool: str, *, refresh: bool = False) -> Resolution:
    """Which backend carries out *tool* here, and why the others do not."""
    if not refresh:
        cached = _described.get(tool)
        if cached and time.monotonic() - cached[0] < DESCRIBE_TTL_SECONDS:
            return cached[1]
    chain = backends(tool)
    wanted = preferred(tool)
    reasons: Dict[str, str] = {}
    usable: List[Backend] = []
    for backend in chain:
        reason = backend.reason()
        if reason is None:
            usable.append(backend)
        else:
            reasons[backend.name] = reason
    chosen: Optional[Backend] = None
    if wanted:
        chosen = next((b for b in usable if b.name == wanted), None)
        if chosen is None and any(b.name == wanted for b in chain) and wanted not in reasons:
            reasons[wanted] = "not registered for this tool"
    if chosen is None and usable:
        chosen = usable[0]
    resolution = Resolution(
        tool=tool,
        chosen=chosen,
        available=tuple(b.name for b in usable),
        reasons=reasons,
        order=tuple(b.name for b in chain),
    )
    with _lock:
        _described[tool] = (time.monotonic(), resolution)
    return resolution


def describe(tool: str) -> Dict[str, Any]:
    """The chain in the shape the health report and the trace want."""
    return resolve(tool).describe()


def call(tool: str, operation: Optional[str] = None, /, *args: Any, **kwargs: Any) -> Any:
    """Carry out *tool* on the first backend that can.

    ``operation`` names a method of the backend's implementation (``"execute"``);
    without it the implementation itself is called. A backend that raises
    :class:`BackendUnavailable` hands the call to the next one; anything else is
    the caller's answer and is not retried - a write is never repeated on a
    second backend.
    """
    resolution = resolve(tool)
    if not resolution.ok:
        raise NoBackend(tool, resolution.reasons)
    tried: Dict[str, str] = dict(resolution.reasons)
    for backend in backends(tool):
        if backend.name not in resolution.available:
            continue
        implementation = backend.call
        target = implementation if operation is None else getattr(implementation, operation)
        try:
            return target(*args, **kwargs)
        except BackendUnavailable as exc:
            tried[backend.name] = exc.reason
            continue
    raise NoBackend(tool, tried)
