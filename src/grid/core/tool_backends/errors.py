"""The two ways a backend can say no."""

from __future__ import annotations


class BackendUnavailable(Exception):
    """This backend cannot carry out this call; the next one may.

    It is not a refusal to the caller: :func:`core.tool_backends.call` moves on
    to the next backend. A backend raises it *before* doing anything it would
    have to undo - never after a write.
    """

    def __init__(self, backend: str, reason: str) -> None:
        super().__init__(f"{backend}: {reason}")
        self.backend = backend
        self.reason = reason


class NoBackend(Exception):
    """No backend of this tool can work here; the answer lists every reason."""

    def __init__(self, tool: str, reasons: dict) -> None:
        detail = "; ".join(f"{name} ({reason})" for name, reason in sorted(reasons.items()))
        super().__init__(f"no backend for {tool} works here: {detail}" if detail
                         else f"no backend is registered for {tool}")
        self.tool = tool
        self.reasons = dict(reasons)
