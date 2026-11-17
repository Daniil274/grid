"""What a backend is, and what resolving one comes to."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

#: Kinds in the order they are tried: what runs here beats what runs elsewhere.
KINDS: Tuple[str, ...] = ("native", "platform", "external", "remote")

_PLATFORM_NAMES = {"win32": "Windows", "linux": "Linux", "darwin": "macOS"}


@dataclass(frozen=True)
class Backend:
    """One way to carry out a tool.

    ``probe`` answers None when this backend can work here and now, else a short
    reason a person can act on. It is called at startup for the health report,
    so it stays offline and fast. ``call`` is the implementation: a callable, or
    any object whose attribute the caller names in :func:`core.tool_backends.call`.
    """

    tool: str
    name: str
    kind: str = "native"
    probe: Optional[Callable[[], Optional[str]]] = None
    call: Any = None
    #: Lower is tried first overall: it overrides the kind order. Use it when a
    #: tool's external executor is measurably better than the built-in one -
    #: codegraph's real parsers beat a scanner, so codegraph goes first there.
    tier: int = 0
    #: Higher is tried first inside one kind; use it for an exact-but-slow backend.
    cost: int = 50
    #: ``sys.platform`` prefixes this backend works on; empty means anywhere.
    platforms: Tuple[str, ...] = ()
    #: What is lost compared with the native one - shown in the health report.
    note: str = ""

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown backend kind {self.kind!r}: expected one of {', '.join(KINDS)}")

    def reason(self) -> Optional[str]:
        """Why this backend cannot work here, or None. Never raises."""
        if self.platforms and not any(sys.platform.startswith(p) for p in self.platforms):
            wanted = ", ".join(_PLATFORM_NAMES.get(p, p) for p in self.platforms)
            current = _PLATFORM_NAMES.get(sys.platform, sys.platform)
            return f"works only on {wanted}, this is {current}"
        if self.probe is None:
            return None
        try:
            return self.probe()
        except Exception as exc:  # a broken probe is itself a reason
            return f"availability check failed: {exc}"

    @property
    def order(self) -> Tuple[int, int, int]:
        return (self.tier, KINDS.index(self.kind), self.cost)


@dataclass(frozen=True)
class Resolution:
    """What the chain came to for one tool: the chosen backend and the rest."""

    tool: str
    chosen: Optional[Backend]
    available: Tuple[str, ...] = ()
    reasons: Dict[str, str] = field(default_factory=dict)
    order: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.chosen is not None

    def describe(self) -> Dict[str, Any]:
        return {
            "tool": self.tool,
            "chosen": self.chosen.name if self.chosen else None,
            "kind": self.chosen.kind if self.chosen else None,
            "available": list(self.available),
            "order": list(self.order),
            "reasons": dict(self.reasons),
        }
