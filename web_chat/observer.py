"""Translate Agents SDK stream events into the web chat's trace protocol.

The one rule that shapes this module: *reasoning is not the answer*. Providers
interleave ``response.reasoning_text.delta`` with ``response.output_text.delta``
on the same stream, so a naive observer splices the model's private thinking
into the visible reply. Here the two are separated at the source - thinking goes
to the trace, output goes to the answer - which is what lets the UI show a
step-by-step reasoning timeline alongside a clean response.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Callable, Iterable, Optional, Sequence

from core.action_policy import is_policy_block, policy_block_payload
from core.context import is_tool_result
from core.interruption import COMPACTED_TYPE, CONTINUATION_TYPE, INTERRUPTED_TYPE
from core.run_stream import (
    REASONING_DELTA_EVENTS,
    field_of,
    is_output_delta,
    tool_event_info,
)
from web_chat.payload import normalize_payload
from web_chat.plan_board import TRACKED_TOOLS, PlanBoard, claimed_task_ids
from web_chat.media.ui_state import UiSink
from web_chat.tool_summaries import tool_subtitle, tool_title
from web_chat.trace import (
    Step,
    StepKind,
    StepStatus,
    TraceRecorder,
    clip,
    context_refs,
    normalize_steps,
    redundant_with_payload,
    summarize,
)

logger = logging.getLogger("grid.web_chat.observer")


# -- typed communication events --------------------------------------------
#
# The timeline says what an agent *did*; these events say what it *said*, and
# who may read it. Three kinds: a ``message`` is meant for people, a ``status``
# is the short "what is happening" line around it, and a ``report`` is an
# internal work product - thinking, a sub-agent's result, a tool's output.
# Visibility is an explicit field, never inferred at the edge: an internal
# event stays internal even when it is serialized, and ``public_events`` is the
# one gate the wire and the history API pass through. That is what keeps a
# reasoning body or a tool payload from leaking by being labelled otherwise.
#
# The events are durable with the conversation: a turn that stores an explicit
# list keeps it on its assistant message (``metadata["events"]``), and a turn
# from before the contract derives the same events from its stored trace and
# message body. Replay and history therefore stay compatible without a second
# copy having to exist. Ids are derived from the kind, the step (or role) and the
# text, which is what a live frame and a later replay of the same turn share.

EVENTS_KEY = "events"
EVENT_VERSION = 1
MAX_EVENT_CHARS = 20_000
MAX_STATUS_CHARS = 500
USER_AUTHOR = "user"
SYSTEM_AUTHOR = "system"

#: What a provider calls a message that is intermediate commentary for people
#: rather than the agent's answer (the Responses API's ``ResponseOutputMessage
#: .phase``). It is the one explicit signal a sub-agent can give that its words
#: are meant to be read, so it opens the public channel below - and nothing else
#: does. A provider that marks no phase publishes nothing from inside a run.
COMMENTARY_PHASE = "commentary"


class EventKind(str, Enum):
    """What a communication is; ``kind`` alone does not decide visibility."""

    MESSAGE = "message"
    STATUS = "status"
    REPORT = "report"


class EventVisibility(str, Enum):
    """Who may read an event: everyone in the chat, or nobody outside the server."""

    PUBLIC = "public"
    INTERNAL = "internal"


def _event_text(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _failure_line(failure: Any) -> str:
    """One failed attempt: its model, the key when it has a name, and why.

    Two keys of one provider share a model key, so the key label is what keeps
    their diagnostics apart. ``kind`` is the compact verdict - a refused
    credential versus a spent quota - while the provider's own words stay in
    the body for whoever reads the details.
    """
    who = failure.key
    label = getattr(failure, "label", "")
    if label:
        who = f"{failure.key} [{label}]"
    kind = getattr(failure, "kind", "")
    tag = f" ({kind})" if kind else ""
    return f"- {who}{tag}: {failure.reason}"


def _failure_body(failures: Sequence[Any]) -> str:
    """One line per distinct attempt, an identical repeat counted beside it.

    A key that meets the same refusal on every request of a turn is one fact,
    not three: the line says it once with ``×n``. Different reasons keep their
    own lines, so nothing a reader has to act on is folded away.
    """
    seen: dict[str, int] = {}
    for failure in failures:
        line = _failure_line(failure)
        seen[line] = seen.get(line, 0) + 1
    return "\n".join(
        line if count == 1 else f"{line} (×{count})" for line, count in seen.items()
    )


def stable_event_id(kind: EventKind | str, origin: Any, content: Any = "") -> str:
    """A short id that is the same for the same event on every replay.

    It is built from what identifies the event at its source - its kind, the
    step or role that produced it, and its text - never from a counter that a
    reload would reset differently.
    """
    kind = kind.value if isinstance(kind, EventKind) else str(kind)
    raw = "|".join((kind, str(origin or "event"), _event_text(content, 256)))
    return "ev-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class CommunicationEvent:
    """One typed communication; immutable so a stored copy cannot be mutated."""

    id: str
    kind: EventKind
    author: str
    content: str
    visibility: EventVisibility = EventVisibility.PUBLIC
    author_key: str = ""
    status: str = "done"
    at: Optional[str] = None
    at_ms: int = 0
    turn_id: Optional[str] = None
    message_id: Optional[str] = None
    step_id: Optional[str] = None
    parent_id: Optional[str] = None
    version: int = EVENT_VERSION

    @property
    def is_public(self) -> bool:
        return self.visibility is EventVisibility.PUBLIC

    def as_dict(self) -> dict[str, Any]:
        """The wire/storage form. Keeps ``visibility``, so a reader cannot guess wrong."""
        return {
            "v": self.version,
            "id": self.id,
            "kind": self.kind.value,
            "visibility": self.visibility.value,
            "author": self.author,
            "author_key": self.author_key,
            "content": self.content,
            "status": self.status,
            "at": self.at,
            "at_ms": self.at_ms,
            "turn_id": self.turn_id,
            "message_id": self.message_id,
            "step_id": self.step_id,
            "parent_id": self.parent_id,
        }

    def public_dict(self) -> Optional[dict[str, Any]]:
        """The event as a reader may see it; None for an internal one."""
        return self.as_dict() if self.is_public else None

    @classmethod
    def from_dict(cls, data: Any) -> Optional["CommunicationEvent"]:
        """Read one stored event, tolerating an unknown or damaged field."""
        if not isinstance(data, dict):
            return None
        try:
            version = int(data.get("v") or EVENT_VERSION)
            kind = EventKind(str(data.get("kind") or ""))
        except (TypeError, ValueError):
            return None
        if version != EVENT_VERSION:
            return None
        try:
            visibility = EventVisibility(str(data.get("visibility") or EventVisibility.INTERNAL.value))
        except ValueError:
            visibility = EventVisibility.INTERNAL
        event_id = data.get("id")
        if not isinstance(event_id, str) or not event_id:
            return None
        return cls(
            id=event_id,
            kind=kind,
            author=str(data.get("author") or ""),
            content=_event_text(data.get("content"), MAX_EVENT_CHARS),
            visibility=visibility,
            author_key=str(data.get("author_key") or ""),
            status=str(data.get("status") or "done"),
            at=data.get("at") if isinstance(data.get("at"), str) else None,
            at_ms=data.get("at_ms") if isinstance(data.get("at_ms"), int) else 0,
            turn_id=data.get("turn_id") if isinstance(data.get("turn_id"), str) else None,
            message_id=data.get("message_id") if isinstance(data.get("message_id"), str) else None,
            step_id=data.get("step_id") if isinstance(data.get("step_id"), str) else None,
            parent_id=data.get("parent_id") if isinstance(data.get("parent_id"), str) else None,
            version=version,
        )


def serialize_events(events: Iterable[CommunicationEvent], *, public_only: bool = False) -> list[dict[str, Any]]:
    """The stored/wire form; ``public_only`` applies the visibility gate."""
    return [event.as_dict() for event in events if not public_only or event.is_public]


def deserialize_events(raw: Any) -> list[CommunicationEvent]:
    """Read a stored event list, dropping what cannot be trusted."""
    if not isinstance(raw, list):
        return []
    return [event for item in raw if (event := CommunicationEvent.from_dict(item)) is not None]


def public_events(events: Iterable[CommunicationEvent]) -> list[CommunicationEvent]:
    """The one gate public surfaces use: internal events never pass it."""
    return [event for event in events if event.is_public]


class EventLog:
    """The public events of one turn, in order and safe to store.

    Only public events belong here by default: what the agent said to people
    and the statuses around it. ``author`` and ``author_key`` may be callables
    because a turn learns which agent runs it after the log exists.
    """

    def __init__(
        self,
        *,
        turn_id: Optional[str] = None,
        message_id: Optional[str] = None,
        author: str | Callable[[], str] = "",
        author_key: str | Callable[[], str] = "",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.turn_id = turn_id
        self.message_id = message_id
        self._author = author
        self._author_key = author_key
        self._clock = clock
        self._events: list[CommunicationEvent] = []
        self._by_id: dict[str, CommunicationEvent] = {}

    def _resolve(self, value: str | Callable[[], str]) -> str:
        try:
            return value() if callable(value) else str(value or "")
        except Exception:  # noqa: BLE001 - a label lookup must never cost the turn
            return ""

    @property
    def events(self) -> list[CommunicationEvent]:
        return list(self._events)

    def add(
        self,
        kind: EventKind | str,
        content: Any,
        *,
        visibility: EventVisibility | str = EventVisibility.PUBLIC,
        status: str = "done",
        author: Optional[str] = None,
        author_key: Optional[str] = None,
        message_id: Optional[str] = None,
        step_id: Optional[str] = None,
        parent_id: Optional[str] = None,
        at: Optional[str] = None,
        at_ms: int = 0,
        event_id: Optional[str] = None,
        limit: int = MAX_EVENT_CHARS,
    ) -> CommunicationEvent:
        """Record one event; the same id twice records it once."""
        kind = kind if isinstance(kind, EventKind) else EventKind(kind)
        visibility = visibility if isinstance(visibility, EventVisibility) else EventVisibility(visibility)
        bounded = _event_text(content, limit)
        origin = step_id or f"{kind.value}:{len(self._events)}"
        event_id = event_id or stable_event_id(kind, origin, bounded)
        existing = self._by_id.get(event_id)
        if existing is not None:
            return existing
        event = CommunicationEvent(
            id=event_id,
            kind=kind,
            # Unknown stays unknown: attributing a replica to ``system`` (or,
            # downstream, to the Grid label) when no run has named itself is
            # exactly the misattribution the chat must not make.
            author=author if author is not None else self._resolve(self._author),
            author_key=author_key if author_key is not None else self._resolve(self._author_key),
            content=bounded,
            visibility=visibility,
            status=status,
            at=at,
            at_ms=at_ms,
            turn_id=self.turn_id,
            message_id=message_id or self.message_id,
            step_id=step_id,
            parent_id=parent_id,
            version=EVENT_VERSION,
        )
        self._events.append(event)
        self._by_id[event_id] = event
        return event

    def message(self, content: Any, **fields: Any) -> CommunicationEvent:
        """What the agent says to people."""
        return self.add(EventKind.MESSAGE, content, **fields)

    def status(self, content: Any, **fields: Any) -> CommunicationEvent:
        """What happens around the words; kept short."""
        fields.setdefault("limit", MAX_STATUS_CHARS)
        return self.add(EventKind.STATUS, content, **fields)

    def report(self, content: Any, **fields: Any) -> CommunicationEvent:
        """An internal work product; internal unless a caller says otherwise."""
        fields.setdefault("visibility", EventVisibility.INTERNAL)
        return self.add(EventKind.REPORT, content, **fields)

    def snapshot(self, *, public_only: bool = False) -> list[dict[str, Any]]:
        return serialize_events(self._events, public_only=public_only)


#: Steps whose title is a status a person may read. Their body is not.
PUBLIC_STATUS_STEP_KINDS = frozenset(
    {
        StepKind.PREPARE.value,
        StepKind.ROUTING.value,
        StepKind.TOOL.value,
        StepKind.COMPACT.value,
        StepKind.PLAN.value,
        StepKind.HANDOFF.value,
        StepKind.MCP.value,
    }
)


def _step_field(step: Any, name: str) -> Any:
    return step.get(name) if isinstance(step, dict) else getattr(step, name, None)


def _payload_text(step: Any) -> str:
    """A report's text from a step, without ever spreading a whole payload."""
    body = _step_field(step, "body")
    if isinstance(body, str) and body.strip():
        return body
    for name in ("result_payload", "input_payload"):
        payload = _step_field(step, name)
        if isinstance(payload, dict):
            raw = payload.get("raw_text")
            if isinstance(raw, str) and raw:
                return raw
    return ""


def event_from_step(
    step: Any,
    *,
    turn_id: Optional[str] = None,
    message_id: Optional[str] = None,
    author: str = "",
    author_key: str = "",
    at: Optional[str] = None,
) -> Optional[CommunicationEvent]:
    """One typed event for a stored timeline step, or None for a silent step.

    This mapping is the privacy boundary: only top-level narration becomes a
    public message; thinking and everything a sub-agent does is an internal
    report; a tool step becomes a public status that carries its title, never
    its arguments or output.
    """
    kind = str(_step_field(step, "kind") or "")
    step_id = _step_field(step, "id")
    parent_id = _step_field(step, "parent_id")
    at_ms = _step_field(step, "at_ms")
    at_ms = at_ms if isinstance(at_ms, int) else 0
    status = str(_step_field(step, "status") or StepStatus.DONE.value)
    title = str(_step_field(step, "title") or "")
    subtitle = str(_step_field(step, "subtitle") or "")
    nested = bool(parent_id)
    if nested:
        # A step inside a sub-agent block is that sub-agent's words, never
        # the main agent's: trace derivation must not lend it the turn
        # author merely for sharing the turn.
        author, author_key = "", ""

    def make(
        event_kind: EventKind,
        content: str,
        *,
        visibility: EventVisibility = EventVisibility.PUBLIC,
        event_status: str = status,
        limit: int = MAX_EVENT_CHARS,
    ) -> CommunicationEvent:
        bounded = _event_text(content, limit)
        origin = step_id or title or "step"
        return CommunicationEvent(
            id=stable_event_id(event_kind, origin, bounded),
            kind=event_kind,
            author=author or "",
            author_key=author_key,
            content=bounded,
            visibility=visibility,
            status=event_status,
            at=at,
            at_ms=at_ms,
            turn_id=turn_id,
            message_id=message_id,
            step_id=step_id if isinstance(step_id, str) else None,
            parent_id=parent_id if isinstance(parent_id, str) else None,
            version=EVENT_VERSION,
        )

    if kind == StepKind.MESSAGE.value:
        content = _step_field(step, "body") or subtitle
        if nested:
            return make(
                EventKind.REPORT,
                content,
                visibility=EventVisibility.INTERNAL,
                limit=MAX_STATUS_CHARS,
            )
        return make(EventKind.MESSAGE, content)

    if kind == StepKind.REASONING.value:
        return make(
            EventKind.REPORT,
            _step_field(step, "body") or subtitle,
            visibility=EventVisibility.INTERNAL,
            event_status=StepStatus.DONE.value,
            limit=MAX_STATUS_CHARS,
        )

    if kind == StepKind.AGENT.value:
        return make(
            EventKind.REPORT,
            _payload_text(step) or subtitle or title,
            visibility=EventVisibility.INTERNAL,
            limit=MAX_STATUS_CHARS,
        )

    if kind == StepKind.ERROR.value:
        return make(
            EventKind.STATUS,
            _payload_text(step) or title,
            visibility=EventVisibility.INTERNAL if nested else EventVisibility.PUBLIC,
            event_status=StepStatus.ERROR.value,
            limit=MAX_STATUS_CHARS,
        )

    if kind in PUBLIC_STATUS_STEP_KINDS:
        if nested:
            return make(
                EventKind.REPORT,
                _payload_text(step) or title,
                visibility=EventVisibility.INTERNAL,
                limit=MAX_STATUS_CHARS,
            )
        content = f"{title} · {subtitle}" if subtitle and subtitle not in title else title
        return make(EventKind.STATUS, content, event_status=status, limit=MAX_STATUS_CHARS)

    return None


def events_from_trace(
    steps: Any,
    *,
    turn_id: Optional[str] = None,
    message_id: Optional[str] = None,
    author: str = "",
    author_key: str = "",
    at: Optional[str] = None,
) -> list[CommunicationEvent]:
    """Typed events for a stored trace (current steps or the legacy flat form)."""
    events: list[CommunicationEvent] = []
    for step in normalize_steps(steps or []) if steps else []:
        event = event_from_step(
            step,
            turn_id=turn_id,
            message_id=message_id,
            author=author,
            author_key=author_key,
            at=at,
        )
        if event is not None:
            events.append(event)
    return events


def event_key(event: CommunicationEvent) -> tuple[str, str, str]:
    """The identity a live event and its stored twin share.

    Mirrors ``communicationKey`` in web_chat/js/ui/activity.js: the step a
    communication happened on, else its id, else its words.
    """
    if event.step_id:
        return (event.kind.value, "step", event.step_id)
    if event.id:
        return (event.kind.value, "id", event.id)
    return (event.kind.value, "text", event.content)


def _chronological_position(events: list[CommunicationEvent], at_ms: int) -> int:
    """Where an event stamped *at_ms* belongs in a list already in that order."""
    for position, event in enumerate(events):
        if event.at_ms > at_ms:
            return position
    return len(events)


def merge_trace_statuses(
    stored: Iterable[CommunicationEvent], derived: Iterable[CommunicationEvent]
) -> list[CommunicationEvent]:
    """*stored* events, plus the public statuses only the trace still holds.

    A turn stores what it said (its narration) beside the answer, while the
    work around those words - a tool call, preparation, a failure - lives in
    the trace as a step. The live page draws both from the step frames, so a
    replay that took only the stored list would forget the work and show a
    different timeline after a reload.

    Stored events stay the authority: their content, author and id are kept,
    and a derived twin of one is not added (identity is :func:`event_key`, the
    same rule the page dedupes live and replay by). A stored status still marked
    ``running`` takes the terminal status its step settled on, because that is
    what the live page last showed. Only missing public statuses are inserted,
    in the order their steps happened; a derived message would be a second copy
    of words the store already has, so messages are never added.
    """
    merged = list(stored)
    index_of = {event_key(event): position for position, event in enumerate(merged)}
    for event in derived:
        if event.kind is not EventKind.STATUS or not event.is_public:
            continue
        key = event_key(event)
        position = index_of.get(key)
        if position is None:
            position = _chronological_position(merged, event.at_ms)
            merged.insert(position, event)
            index_of = {event_key(item): index for index, item in enumerate(merged)}
            continue
        known = merged[position]
        if known.status == StepStatus.RUNNING.value and event.status != known.status:
            merged[position] = replace(known, status=event.status)
    return merged


def _message_text(message: Any) -> str:
    getter = getattr(message, "get_text_content", None)
    if callable(getter):
        try:
            return str(getter() or "")
        except Exception:  # noqa: BLE001 - a broken getter must not hide the message
            return ""
    content = getattr(message, "content", "")
    return content if isinstance(content, str) else ""


def _message_meta(message: Any) -> dict[str, Any]:
    metadata = getattr(message, "metadata", None)
    return metadata if isinstance(metadata, dict) else {}


def _message_event(
    kind: EventKind,
    origin: str,
    content: Any,
    *,
    status: str = "done",
    visibility: EventVisibility = EventVisibility.PUBLIC,
    author: str,
    author_key: str,
    at: Optional[str],
    turn_id: Optional[str],
    message_id: Optional[str],
    limit: int = MAX_EVENT_CHARS,
) -> CommunicationEvent:
    text = _event_text(content, limit)
    return CommunicationEvent(
        id=stable_event_id(kind, origin, text),
        kind=kind,
        author=author,
        author_key=author_key,
        content=text,
        visibility=visibility,
        status=status,
        at=at,
        turn_id=turn_id,
        message_id=message_id,
        version=EVENT_VERSION,
    )


_ROLE_AUTHOR_WORDS = frozenset({"assistant", "system", "user", "grid"})
_TRUE_ROLE_WORDS = frozenset({"assistant", "system", "user"})
_PREPARED_TITLE = re.compile(r"^(?:Prepared|Runtime ready|Runtime warmed) · (.+)$")
_PREPARED_STEP_PREFIXES = (
    "Preparing the runtime",
    "Warming the runtime",
    "Runtime ready",
    "Runtime warmed",
    "Prepared",
)
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _role_word(value: str) -> bool:
    return (value or "").strip().lower() in _TRUE_ROLE_WORDS


def _author_unattributed(author: str, author_key: str) -> bool:
    """Whether an (author, author_key) pair names nobody.

    A role word with no key, or with the very same word as its key, is the
    old fallback ("assistant"/"system"), not an executor: the turn that
    wrote it was still unrouted. A real name without a key is attributed
    (the badge simply has no colour), and a role word paired with its real
    ``system/agent`` key calls the identity, just not the display name,
    into question.
    """
    word = (author or "").strip().lower()
    key = (author_key or "").strip()
    if not key:
        return not word or word in _ROLE_AUTHOR_WORDS
    return key.lower() == word and word in _ROLE_AUTHOR_WORDS


def stamp_top_author(
    events: Iterable[dict[str, Any]], author: str, author_key: str
) -> list[dict[str, Any]]:
    """Repair unattributed top-level events at persist time.

    Events recorded before the turn learned its executor keep the empty
    author they were frozen with. The turn's own identity belongs on its
    top-level words only: a child's replica is never re-attributed to the
    main agent, however empty its author is.
    """
    stamped: list[dict[str, Any]] = []
    for event in events:
        event = dict(event)
        if (
            event.get("kind") == "message"
            and event.get("parent_id") is None
            and _author_unattributed(str(event.get("author") or ""), str(event.get("author_key") or ""))
        ):
            if author:
                event["author"] = author
            if author_key:
                event["author_key"] = author_key
        elif (
            author
            and author_key
            and str(event.get("author_key") or "") == author_key
            and _role_word(str(event.get("author") or ""))
        ):
            event["author"] = author
        stamped.append(event)
    return stamped


def _prepared_identity(trace: Any) -> tuple[str, str]:
    """The (label, system/agent) the turn's own trace says it prepared.

    The prepare steps are written by the routing turn itself onto the very
    message being read, with the label in the title and the pair in a
    child subtitle. Both halves must be unambiguous in that trace.
    """
    labels: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    pending = list(trace or [])
    while pending:
        step = pending.pop()
        if not isinstance(step, dict):
            continue
        pending.extend(step.get("children") or ())
        title = str(step.get("title") or "")
        match = _PREPARED_TITLE.match(title)
        if match and match.group(1).strip():
            labels.add(match.group(1).strip())
        if title.startswith(_PREPARED_STEP_PREFIXES):
            parts = str(step.get("subtitle") or "").split(" · ")
            if len(parts) == 2:
                system, agent = (part.strip() for part in parts)
                if _SLUG.fullmatch(system) and _SLUG.fullmatch(agent):
                    pairs.add((system, agent))
    if len(labels) != 1 or len(pairs) != 1:
        return "", ""
    system, agent = next(iter(pairs))
    return next(iter(labels)), f"{system}/{agent}"


def turn_author(message: Any, trace: Any = None) -> tuple[str, str]:
    """The (display name, stable key) of the executor that wrote a message.

    One derivation for live replay and history, from data stored on this
    very message, strongest first: the identity stamped at persist time;
    the legacy factory stamp, qualified by ``agent_system`` or by the
    same-message prepared pair; the message's own stored top-level events
    when they agree on one key (a prepared label only where it agrees
    with that key); finally the unique prepared identity in its trace.

    A child's words never supply the turn author, and the conversation's
    last routed pair is never consulted: it names the most recent turn,
    a different turn's author for every older message.
    """
    metadata = getattr(message, "metadata", None) or {}
    system = str(metadata.get("agent_system") or "").strip()
    key = str(
        metadata.get("author_key") or metadata.get("agent") or metadata.get("agent_key") or ""
    ).strip()
    name = str(metadata.get("author_name") or metadata.get("agent_name") or "").strip()
    if trace is None:
        trace = normalize_steps(metadata.get("trace") or metadata.get("trace_events"))
    prepared_name, prepared_key = _prepared_identity(trace)
    if key:
        if "/" not in key:
            if prepared_key and prepared_key.rsplit("/", 1)[-1] == key:
                key = prepared_key
            elif system:
                key = f"{system}/{key}"
        if (not name or _role_word(name)) and prepared_key == key and prepared_name:
            name = prepared_name
        if not name or _role_word(name):
            name = key.rsplit("/", 1)[-1]
        return name, key
    if name and not _role_word(name):
        if prepared_key and prepared_name == name:
            return name, prepared_key
        return name, ""
    stored = deserialize_events(metadata.get(EVENTS_KEY))
    keyed = {
        (str(event.author or "").strip(), str(event.author_key or "").strip())
        for event in stored
        if event.parent_id is None
        and str(event.author_key or "").strip()
        and not _author_unattributed(str(event.author or ""), str(event.author_key or ""))
    }
    keys = {item_key for _, item_key in keyed}
    if len(keys) == 1:
        event_key = next(iter(keys))
        if prepared_key == event_key and prepared_name:
            return prepared_name, event_key
        names = {
            item_author
            for item_author, item_key in keyed
            if item_key == event_key and item_author and not _role_word(item_author)
        }
        if len(names) == 1:
            return next(iter(names)), event_key
        return event_key.rsplit("/", 1)[-1], event_key
    if prepared_name and prepared_key:
        return prepared_name, prepared_key
    return "", ""

def message_events(
    message: Any,
    *,
    author_label: Optional[str] = None,
    public_only: bool = False,
) -> list[CommunicationEvent]:
    """Every typed event a stored message carries, derived when it stored none.

    Stored events are authoritative for what was said (an explicitly empty list
    means none of it). The trace still supplies the public statuses a stored
    turn never kept - the work around the words - and never repeats one it did
    (:func:`merge_trace_statuses`). An old message with no stored events is read
    through its trace; a sub-agent report message becomes one internal report
    and nothing else. ``public_only`` applies the gate at the end, so a caller
    cannot accidentally surface an internal event.
    """
    metadata = _message_meta(message)
    message_id = metadata.get("message_id")
    message_id = message_id if isinstance(message_id, str) else None
    turn_id = metadata.get("turn_id")
    turn_id = turn_id if isinstance(turn_id, str) else None
    # The turn's own executor identity, derived from this message alone
    # (see turn_author): stamped identity, legacy factory stamp, its own
    # top-level events, its prepared trace. No identity stays empty here:
    # "assistant" was a role word downstream, and inventing one would name
    # a replica nobody owned.
    derived_author, author_key = turn_author(message)
    author = author_label or derived_author
    at = getattr(message, "timestamp", None)
    at = at if isinstance(at, str) else None

    if EVENTS_KEY in metadata:
        stored = deserialize_events(metadata.get(EVENTS_KEY))
        if stored or metadata.get(EVENTS_KEY) == []:
            events = merge_trace_statuses(
                stored,
                events_from_trace(
                    metadata.get("trace") or metadata.get("trace_events"),
                    turn_id=turn_id,
                    message_id=message_id,
                    author=author,
                    author_key=author_key,
                    at=at,
                ),
            )
            if author:
                # A stored event recorded before the turn learned its
                # author, or by a build that kept a role fallback and no
                # key, is still this turn's own words when it is top-level:
                # backfill the identity the message itself carries. A
                # child's words are never re-attributed to the main agent.
                def _backfilled(event: CommunicationEvent) -> CommunicationEvent:
                    unattributed = _author_unattributed(event.author, event.author_key)
                    if unattributed:
                        if event.parent_id is None:
                            return with_author(event, author, author_key)
                        return event
                    if (
                        author_key
                        and event.author_key == author_key
                        and _role_word(event.author)
                    ):
                        return replace(event, author=author)
                    return event

                events = [_backfilled(event) for event in events]
            return public_events(events) if public_only else events

    role = str(getattr(message, "role", "") or "")
    message_type = str(metadata.get("type") or "")
    text = _message_text(message)

    if is_tool_result(message):
        events = [
            _message_event(
                EventKind.REPORT, "tool-result", text,
                visibility=EventVisibility.INTERNAL,
                author=author, author_key=author_key, at=at,
                turn_id=turn_id, message_id=message_id, limit=MAX_STATUS_CHARS,
            )
        ]
    elif message_type == CONTINUATION_TYPE:
        events = [
            _message_event(
                EventKind.STATUS, "continuation", text or "Continued", status="continued",
                author=USER_AUTHOR, author_key=USER_AUTHOR, at=at,
                turn_id=turn_id, message_id=message_id, limit=MAX_STATUS_CHARS,
            )
        ]
    elif message_type == COMPACTED_TYPE:
        events = [
            _message_event(
                EventKind.STATUS, "compacted", "Context compacted",
                author=SYSTEM_AUTHOR, author_key=SYSTEM_AUTHOR, at=at,
                turn_id=turn_id, message_id=message_id, limit=MAX_STATUS_CHARS,
            )
        ]
    elif role == "user":
        events = [
            _message_event(
                EventKind.MESSAGE, "user", text,
                author=USER_AUTHOR, author_key=USER_AUTHOR, at=at,
                turn_id=turn_id, message_id=message_id,
            )
        ]
    elif role != "assistant":
        events = []
    else:
        events = events_from_trace(
            metadata.get("trace") or metadata.get("trace_events"),
            turn_id=turn_id,
            message_id=message_id,
            author=author,
            author_key=author_key,
            at=at,
        )
        if message_type == INTERRUPTED_TYPE:
            if text:
                events.append(
                    _message_event(
                        EventKind.STATUS, "interrupted", text, status="interrupted",
                        author=author, author_key=author_key, at=at,
                        turn_id=turn_id, message_id=message_id, limit=MAX_STATUS_CHARS,
                    )
                )
        elif text:
            # The answer itself is the last public message of the turn.
            events.append(
                _message_event(
                    EventKind.MESSAGE, "final", text,
                    author=author, author_key=author_key, at=at,
                    turn_id=turn_id, message_id=message_id,
                )
            )
    return public_events(events) if public_only else events


def public_message_events(message: Any, *, author_label: Optional[str] = None) -> list[dict[str, Any]]:
    """The public events of one history entry, ready for the wire."""
    return serialize_events(
        message_events(message, author_label=author_label, public_only=True),
        public_only=True,
    )


def with_author(event: CommunicationEvent, author: str, author_key: str = "") -> CommunicationEvent:
    """A copy of *event* under another display author (the registry knows the label)."""
    return replace(event, author=author or event.author, author_key=author_key or event.author_key)


def _tokens(count: Any) -> str:
    """~9.8k, ~812: an estimate, so rounded."""
    value = int(count or 0)
    return f"~{value / 1000:.1f}k" if value >= 1000 else f"~{value}"


def _tool_display_name(info: dict[str, Any]) -> str:
    name = info.get("tool_name") or "tool"
    server = info.get("server_label")
    return f"{server}.{name}" if server else str(name)


def _delta_text(event: Any) -> tuple[Optional[str], Optional[str]]:
    """Return ``(text, data_type)`` for a raw response event.

    Mirrors ``ConsoleStreamObserver``: the payload hides under a different
    attribute depending on the provider, so every plausible shape is probed.
    """
    for attr in ("content", "delta", "text"):
        value = getattr(event, attr, None)
        if value:
            return value, None
    data = getattr(event, "data", None)
    if not data:
        return None, None
    data_type = field_of(data, "type")
    if isinstance(data, dict):
        return data.get("content") or data.get("delta") or data.get("text"), data_type
    for attr in ("delta", "content", "text"):
        value = getattr(data, attr, None)
        if value:
            return value, data_type
    return None, data_type


def _message_phase(item: Any) -> Optional[str]:
    """The provider's explicit label on an output message, if it has one."""
    raw = getattr(item, "raw_item", item)
    phase = getattr(raw, "phase", None)
    if phase is None and isinstance(raw, dict):
        phase = raw.get("phase")
    return phase if isinstance(phase, str) else None


def _message_output_text(item: Any) -> str:
    """The prose of a ``message_output_created`` item, never its structure."""
    raw = getattr(item, "raw_item", item)
    getter = getattr(raw, "get_text_content", None)
    if callable(getter):
        try:
            text = getter()
            if isinstance(text, str):
                return text
        except Exception:  # noqa: BLE001 - a broken getter must not cost the turn
            pass
    content = getattr(raw, "content", None)
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for part in content or []:
        text = getattr(part, "text", None)
        if text is None and isinstance(part, dict):
            text = part.get("text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


#: Who decided a call, as the policy badge says it (core.action_policy sources).
_POLICY_SOURCES = {
    "filter": "decided by the filter",
    "validator": "policy model",
    "user": "your answer",
    "user_grant": "allowed for this turn",
    "host_approval": "approved",
    "no_answer": "no answer in time",
}

#: Terminal policy refusals: events with these rules close a call, and the
#: trace still has to say why (rule=review_timeout is "Not answered", not
#: just an empty error row).
_TERMINAL_POLICY_LABELS = {
    "review_timeout": "Not answered",
    "declined": "Declined by you",
    "policy_review": "Policy: review",
    "policy_unavailable": "Policy unavailable",
    "policy_filter": "Blocked by filter",
    "run_stopped": "Run stopped",
    "invalid_call": "Invalid call",
    "missing_trusted_task": "Missing trusted task",
    "action_size_limit": "Action too large",
    "attempt_limit": "Attempt limit",
    "turn_attempt_limit": "Turn attempt limit",
    "delegation_depth": "Delegation depth",
    "mcp_effect_not_configured": "Effect not configured",
}


def _terminal_policy_label(rule: str, source: str, decision: str) -> str:
    """The short badge text for a refused call, by rule and source."""
    if rule == "review_timeout" or source == "no_answer":
        return "Not answered"
    if source == "user" and decision != "allow":
        return "Declined by you"
    if source == "filter" and rule == "policy_filter":
        return "Blocked by filter"
    return _TERMINAL_POLICY_LABELS.get(rule, "Policy: deny" if decision == "deny" else "Policy unavailable")


def _terminal_policy_badge(
    tool: str,
    rule: str,
    decision: str,
    *,
    source: str = "",
    reasons: Any = None,
    filter_name: Any = None,
) -> dict[str, Any]:
    """Badge fields for a terminal refusal (no approval buttons on it)."""
    if rule == "policy_unavailable":
        decision = "unavailable"
    tone = "warning" if rule == "policy_review" else "critical"
    title_parts = [tool or "tool"]
    if filter_name:
        title_parts.append(f"filter: {filter_name}")
    if rule:
        title_parts.append(f"rule: {rule}")
    if source:
        title_parts.append(_POLICY_SOURCES.get(source, source))
    if isinstance(reasons, list) and reasons:
        title_parts.append(", ".join(str(reason) for reason in reasons))
    policy: dict[str, Any] = {
        "decision": decision,
        "label": _terminal_policy_label(rule, source, decision),
        "title": " · ".join(title_parts),
        "rule": rule,
    }
    return {"tone": tone, "policy": policy}


def _blocked_result_badge(tool: str, payload: Optional[dict]) -> Optional[dict[str, Any]]:
    """Badge for a blocked tool result when no policy event reached the row."""
    if not isinstance(payload, dict) or payload.get("status") != "blocked":
        return None
    rule = str(payload.get("rule") or "policy_block")
    decision = "unavailable" if rule == "policy_unavailable" else "deny"
    return _terminal_policy_badge(tool, rule, decision)


class WebStreamObserver:
    """Feed a :class:`TraceRecorder` and an answer-token sink from one stream."""

    def __init__(
        self,
        recorder: TraceRecorder,
        *,
        emit_token: Callable[[str], None],
        reset_answer: Optional[Callable[[], None]] = None,
        emit_image: Optional[Callable[[str], None]] = None,
        agent_label: str = "",
        author_key: str = "",
        plan: Optional[PlanBoard] = None,
        ui: Optional[UiSink] = None,
        emit_event: Optional[Callable[[dict[str, Any]], None]] = None,
        events: Optional[EventLog] = None,
        turn_id: Optional[str] = None,
    ) -> None:
        #: Which executor's words these are, when the view is not the turn's own
        #: - and, for the turn itself, the stable identity the badge colour is
        #: hashed from (a ``system/agent`` pair, never the display name).
        self._author_key = author_key or ""
        self._recorder = recorder
        self._emit_token = emit_token
        self._reset_answer = reset_answer
        self._emit_image = emit_image
        self._emit_event = emit_event
        # Text streamed since the last action. If another action follows, it was
        # narration ("let me check the diff"), not the answer, and moves to the trace.
        self._narration = ""
        self.agent_label = agent_label
        # Typed public events of this run. A sub-agent's view gets None: what it
        # says is a report for its caller, never a message to the user.
        self.events: Optional[EventLog] = (
            events
            if events is not None
            else EventLog(
                turn_id=turn_id,
                author=lambda: self.agent_label or "",
                author_key=lambda: self._author_key,
            )
        )
        # The turn's event log a *sub-agent* may speak into, and only through
        # ``record_commentary``: a separate channel from ``events``, so a
        # child's narration, thinking and output stay internal while a message
        # the provider explicitly marked as commentary still reaches people.
        # ``nested`` hands the child the turn's own log; None means no channel.
        self._commentary_log: Optional[EventLog] = None
        #: Commentary messages seen in this view, for an id that survives a replay.
        self._commentary_seq = 0
        self._calls_by_id: dict[str, Step] = {}
        self._calls_in_order: deque[Step] = deque()
        # The validator judges a call while it executes, which can be before the
        # SDK streams its ``tool_called`` item. Such verdicts wait here - by call
        # id when the gate knows it, otherwise per tool name in call order.
        self._pending_by_call: dict[str, dict[str, Any]] = {}
        self._pending_policies: dict[str, deque[dict[str, Any]]] = {}
        # Bare tool name per open call row, for verdicts that carry no call id.
        self._tool_names: dict[str, str] = {}
        # The ``agent`` step this observer's steps nest under; None at the top.
        self._parent_id: Optional[str] = None
        self._block: Optional[Step] = None
        # The one step of this run that says how many tool outputs were left out.
        self._cleared: Optional[Step] = None
        self._cleared_count = 0
        # Calls the policy held in this turn, sub-agents included: one counter,
        # shared by the nested views (web_chat.system_activity).
        self._held = [0]
        # The conversation's plan (web_chat.plan_board), fed by the tracker
        # calls of this turn and of its sub-agents; the calls it waits on, by id.
        self._plan = plan if plan is not None else PlanBoard(recorder)
        # The interfaces this turn presented (web_chat.ui_state): one sink,
        # shared with every nested view, so a sub-agent's block is the turn's.
        self._ui = ui if ui is not None else UiSink()
        self._plan_calls: dict[str, tuple[str, Any]] = {}
        # Rows of tool calls the model is still writing, with the characters
        # written so far. A call with long arguments takes minutes to write;
        # without its row the run looks stalled until the call is complete.
        # Keyed by the model response, the output item id and its index: over
        # Chat Completions every call of a response has the same item id
        # (the SDK's fake one) and only the index tells them apart.
        self._writing: dict[tuple, Step] = {}
        self._written_chars: dict[tuple, int] = {}
        self._response_seq = 0
        # The generation (model response) this stream is writing, minted at the
        # provider's ``response.created`` - the one boundary the trace trusts.
        # None between responses and whenever the boundary was never confirmed.
        self._response_generation: Optional[str] = None
        # A response completed: the next one must confirm itself with
        # ``response.created``, or its steps keep ``generation_id = None``.
        self._generation_stale = False
        self._model_key: Optional[str] = None
        # The model the turn started on: the ``from`` of its answer's chip when
        # the answer came from another key.
        self._first_model_key: Optional[str] = None
        # Фактическая атрибуция потока хода (провайдер/метка ключа/усилие):
        # пишется там же, где _model_key, читается снимком ответа.
        self._model_provider: str = ""
        self._model_label: str = ""
        self._model_effort: Optional[str] = None
        # A nested view (``nested``) narrates a sub-agent: its model is never
        # the answer's, so it names no chip and keeps no answer model of its
        # own - it reads the turn's.
        self._nested = False
        self._answer_view = self
        # Rows of tools the host ran itself (auto_run_tools, init_tools), oldest first per tool.
        self._host_calls: dict[str, deque[Step]] = {}
        # The same rows by call id: a policy verdict for one init_tool must
        # land on its own row, not on a same-named call beside it.
        self._host_calls_by_id: dict[str, Step] = {}

    @property
    def policy_blocks(self) -> int:
        return self._held[0]

    def plan_snapshot(self) -> dict[str, Any]:
        """The conversation's plan as its board holds it now, as public data.

        The live twin of ``plan_board.latest_plan`` for a running turn: every
        task with its state, and whether this turn touched it (``turn``). A
        reader outside this module (the map, web_chat.map_api) asks this
        instead of reaching into the board's private fields.
        """
        return self._plan.snapshot()

    # -- presented interfaces ----------------------------------------------
    def present_ui(self, document: Any) -> dict[str, Any]:
        """Validate *document*, keep its block and show it in the answer now.

        The one entry point for ``tools.ui_tools.present_ui``. Validation
        happens here, not in the tool, so a block that reaches the wire or the
        stored message has always passed the same check. Raises
        :class:`web_chat.ui_document.UiDocumentError` for a bad document.
        """
        block = self._ui.present(document)
        if self._emit_event is not None:
            self._emit_event({"type": "ui", "ui": block})
        return block

    def ui_blocks(self) -> list[dict[str, Any]]:
        """The interfaces this turn presented, in order, ready to store."""
        return [dict(block) for block in self._ui.blocks]

    # -- typed public events ----------------------------------------------
    def _publish_event(self, event: Optional[CommunicationEvent]) -> None:
        """Hand a public event to the transport; an internal one never leaves."""
        if event is None or not event.is_public or self._emit_event is None:
            return
        frame = event.public_dict()
        if frame is not None:
            self._emit_event({"type": "event", "event": frame})

    def record_message(
        self, text: Any, *, step_id: Optional[str] = None, at_ms: int = 0, status: str = "done"
    ) -> Optional[CommunicationEvent]:
        """Say something to people, now and in the stored record."""
        if self.events is None:
            return None
        event = self.events.message(text, step_id=step_id, at_ms=at_ms, status=status)
        self._publish_event(event)
        return event

    def record_commentary(
        self,
        text: Any,
        *,
        origin: Optional[str] = None,
        at_ms: int = 0,
        status: str = "done",
    ) -> Optional[CommunicationEvent]:
        """An explicit public remark by a *sub-agent*, in the turn's own log.

        A sub-agent's output is a tool result for its caller, so its view has no
        ``events`` of its own. The one exception is a message the provider
        labelled ``commentary``: that is the child speaking to people, and it
        goes into the turn's public log (and out as a live frame) under the
        child's own author and block. Everything else stays internal.
        """
        log = self._commentary_log
        if log is None:
            return None
        text = text if isinstance(text, str) else ("" if text is None else str(text))
        if not text.strip():
            return None
        author = self.agent_label or ""
        # Identity is never derived from the display name: without a key the
        # badge stays neutral, however well the name reads.
        key = self._author_key
        if origin is None:
            # A call the run made itself (``say_public``): the same words twice
            # are two messages, so the id is the call's own, not its text.
            self._commentary_seq += 1
            origin = f"call-{self._commentary_seq}"
        event_id = stable_event_id(EventKind.MESSAGE, f"{key}:{origin or text}", text)
        for known in log.events:
            if known.id == event_id:
                return known
        step = self._recorder.note(
            StepKind.MESSAGE,
            "Message",
            subtitle=clip(text, 120),
            body=text,
            parent_id=self._parent_id,
        )
        event = log.add(
            EventKind.MESSAGE,
            text,
            visibility=EventVisibility.PUBLIC,
            status=status,
            author=author,
            author_key=key,
            step_id=step.id,
            parent_id=self._parent_id,
            at_ms=at_ms or step.at_ms,
            event_id=event_id,
        )
        self._publish_event(event)
        return event

    def record_public_message(
        self, text: Any, *, at_ms: int = 0
    ) -> Optional[CommunicationEvent]:
        """A message this run sent to people through its ``say_public`` tool.

        A run at the top of a turn speaks into its own public log, as its
        narration does; a sub-agent has no log of its own, so the same call
        goes into the turn's log under the child's author and block
        (:meth:`record_commentary`). ``tools.message_tools`` is the only
        caller: a tool call is the explicit signal, where a model's prose
        carries none.
        """
        if self.events is None:
            return self.record_commentary(text, at_ms=at_ms)
        text = text if isinstance(text, str) else ("" if text is None else str(text))
        if not text.strip():
            return None
        step = self._recorder.note(
            StepKind.MESSAGE,
            "Message",
            subtitle=clip(text, 120),
            body=text,
            parent_id=self._parent_id,
        )
        return self.record_message(text, step_id=step.id, at_ms=at_ms or step.at_ms)

    def record_status(
        self,
        text: Any,
        *,
        step_id: Optional[str] = None,
        at_ms: int = 0,
        status: str = "done",
        author: Optional[str] = None,
    ) -> Optional[CommunicationEvent]:
        """Record a short public status around the agent's words."""
        if self.events is None:
            return None
        event = self.events.status(text, step_id=step_id, at_ms=at_ms, status=status, author=author)
        self._publish_event(event)
        return event

    def record_report(self, text: Any, **fields: Any) -> Optional[CommunicationEvent]:
        """Keep an internal work product; it is never published."""
        if self.events is None:
            return None
        return self.events.report(text, **fields)

    def turn_events(self, *, public_only: bool = True) -> list[dict[str, Any]]:
        """The events of this run so far, ready to store or replay."""
        if self.events is None:
            return []
        return self.events.snapshot(public_only=public_only)

    def nested(
        self,
        agent_label: str,
        call_id: Optional[str] = None,
        *,
        author_key: Optional[str] = None,
        author_label: Optional[str] = None,
        tool_name: Optional[str] = None,
    ) -> "WebStreamObserver":
        """A view for a sub-agent run inside this turn.

        The run becomes an ``agent`` step - the very row of the call that
        started it, found by ``call_id`` - and everything the sub-agent does
        nests under it. The call registry is shared, so policy verdicts for the
        sub-agent's actions find their rows. Its output text is the tool result
        the caller receives, never the user-facing answer.

        ``agent_label`` titles the block. ``author_label`` is who speaks in
        it, and stays unset unless the caller says: a container view (a
        parallel batch) titles its block without becoming an author. The
        ``author_key`` is the executor's stable identity - the colour the
        badge is hashed from - never a title, a model, or a run id. It is
        not defaulted from ``agent_label``: a caller that does not know the
        identity leaves it empty, and the badge shows no colour for it.

        Execution can hand the tool a different call id than the one the
        stream showed for the call. When ``call_id`` finds no row, the sole
        running tool row of the same ``tool_name`` under the same parent is
        adopted instead (see below); without that, the streamed row would
        stay running forever beside a second, orphan block.
        """
        child = WebStreamObserver(
            self._recorder,
            emit_token=lambda _text: None,
            agent_label=agent_label if author_label is None else author_label,
            author_key=author_key if author_key is not None else "",
        )
        # A sub-agent narrates for its caller: its words become part of the
        # internal report, never a public message of this turn.
        child.events = None
        # The turn's own public log is the one channel a child may speak into,
        # and only through an explicitly labelled commentary message. A
        # grandchild inherits the same log, so any real child reaches the same
        # live UI and history.
        child._commentary_log = self.events if self.events is not None else self._commentary_log
        child._emit_event = self._emit_event
        child._nested = True
        child._answer_view = self._answer_view
        child._calls_by_id = self._calls_by_id
        child._calls_in_order = self._calls_in_order
        child._pending_by_call = self._pending_by_call
        child._pending_policies = self._pending_policies
        child._tool_names = self._tool_names
        child._host_calls = self._host_calls
        child._host_calls_by_id = self._host_calls_by_id
        child._held = self._held
        child._plan = self._plan
        child._plan_calls = self._plan_calls
        child._ui = self._ui
        block = self._calls_by_id.get(call_id) if call_id else None
        if block is None:
            # Adopt the caller's call row only when it is unambiguous. Without
            # an id, any sole running tool row under this parent qualifies.
            # With an id the stream never registered, only the sole running
            # row of the same tool under this parent does: adopting any other
            # single row could steal a different call's block.
            candidates = [
                step
                for step in self._calls_in_order
                if step.status is StepStatus.RUNNING
                and step.kind is StepKind.TOOL
                and step.parent_id == self._parent_id
            ]
            if tool_name:
                candidates = [
                    step
                    for step in candidates
                    if self._tool_names.get(step.id) == tool_name
                    or getattr(step, "tool", None) == tool_name
                ]
                block = candidates[0] if len(candidates) == 1 else None
            elif call_id is None:
                block = candidates[0] if len(candidates) == 1 else None
        if block is not None:
            self._recorder.update(block, kind=StepKind.AGENT, title=agent_label)
            if call_id and self._calls_by_id.get(call_id) is not block:
                # The execution id now meets this row too, so the call's
                # output closes the block instead of opening a new row.
                self._calls_by_id[call_id] = block
        else:
            # The call can start before the SDK streams its ``tool_called``
            # item; the block opens now and that item fills it in later.
            block = self._recorder.open(
                StepKind.AGENT, agent_label, parent_id=self._parent_id
            )
            if call_id:
                self._calls_by_id[call_id] = block
                self._calls_in_order.append(block)
        child._parent_id = block.id
        child._block = block
        return child

    def handle_compaction(self, tokens_before: int, tokens_after: int) -> None:
        """The agent's context was summarized (AgentFactory.compact_session)."""
        step = self._recorder.open(
            StepKind.COMPACT,
            "Context compacted",
            parent_id=self._parent_id,
            subtitle=f"{_tokens(tokens_before)} → {_tokens(tokens_after)} tokens",
        )
        self._recorder.close(step)

    def handle_models_skipped(self, skipped: list[tuple[str, str]]) -> None:
        """Models of the agent's list this user cannot use now, with the reason each."""
        self._recorder.note(
            StepKind.ERROR,
            f"{len(skipped)} model(s) unavailable",
            parent_id=self._parent_id,
            subtitle=", ".join(key for key, _ in skipped),
            body="\n".join(f"- {key}: {reason}" for key, reason in skipped),
            tone="warn",
        )

    def handle_outputs_cleared(self, count: int) -> None:
        """Old tool outputs were left out of a request to fit the context
        (core.context_budget): one step per run, with the largest count."""
        if count <= self._cleared_count:
            return
        self._cleared_count = count
        subtitle = f"{count} old tool output{'s' if count != 1 else ''} left out of the request"
        if self._cleared is None:
            self._cleared = self._recorder.open(
                StepKind.COMPACT, "Context trimmed", parent_id=self._parent_id, subtitle=subtitle
            )
            self._recorder.close(self._cleared)
        else:
            self._recorder.update(self._cleared, subtitle=subtitle)

    def handle_generated_image(self, url: str) -> None:
        """An image the model generated (core.generated_images): show it now."""
        if self._emit_image is not None:
            self._emit_image(url)

    def finish(self, error: Optional[str] = None) -> None:
        """The sub-agent run ended: settle its thinking and its block.

        The caller's ``tool_output`` normally closes the block with the report;
        this makes sure a failed or cancelled run does not spin forever.
        """
        self._recorder.end_reasoning(parent_id=self._parent_id)
        self.drop_unwritten_calls()
        block = self._block
        if block is None or block.status is not StepStatus.RUNNING:
            return
        if error:
            self._recorder.close(block, status=StepStatus.ERROR, body=error,
                                 result_payload=normalize_payload(error))
        else:
            self._recorder.close(block)

    #: The web chat shows a held call with buttons: the gate may wait for them.
    accepts_approvals = True

    def handle_policy_event(self, event: dict[str, Any]) -> None:
        """Attach an argument-free policy badge to the matching action row.

        A call held for the user carries its approval id, so the row offers
        Allow and Decline; the gate's next event for the call replaces it.
        """
        rule = str(event.get("rule") or "")
        if rule != "policy_check":
            self._attach_terminal_policy_event(event, rule)
            return
        decision = str(event.get("decision") or "unavailable")
        if decision not in {"allow", "review", "deny", "unavailable"}:
            return
        shadow = event.get("mode") == "shadow"
        source = str(event.get("source") or "")
        awaiting = bool(event.get("awaiting")) and isinstance(event.get("approval_id"), str)
        if decision != "allow" and not shadow and not awaiting:
            self._held[0] += 1
        tone = {
            "allow": "positive",
            "review": "warning",
            "deny": "critical",
            "unavailable": "critical",
        }[decision]
        title_parts = [str(event.get("tool") or "tool")]
        if event.get("filter"):
            title_parts.append(f"filter: {event['filter']}")
        reasons = event.get("reasons")
        if isinstance(reasons, list) and reasons:
            title_parts.append(", ".join(str(reason) for reason in reasons))
        title_parts.append(_POLICY_SOURCES.get(source, source or "policy"))
        latency = event.get("latency_ms")
        if source == "validator" and isinstance(latency, (int, float)):
            title_parts.append(f"{latency:g} ms")
        failures = event.get("validator_failures")
        if isinstance(failures, list) and failures:
            label_reason = "; ".join(str(item) for item in failures[-2:])
            title_parts.append(
                f"validator {'retried' if decision != 'unavailable' else 'failed'}: {label_reason}"
            )
        tool = str(event.get("tool") or "")
        if awaiting:
            label = "Waiting for you" if event.get("approvals") != "operator" else "Waiting for the operator"
        elif source == "user":
            label = "Allowed by you" if decision == "allow" else "Declined by you"
        elif source == "no_answer":
            label = "Not answered"
        elif source == "filter" and decision == "deny":
            label = "Blocked by filter"
        else:
            label = {
                "allow": "Policy ✓",
                "review": "Policy: review",
                "deny": "Policy: deny",
                "unavailable": "Policy unavailable",
            }[decision]
        if shadow and decision != "allow":
            label += " · shadow"
        policy: dict[str, Any] = {
            "decision": decision,
            "label": label,
            "title": " · ".join(title_parts),
        }
        if awaiting:
            policy["approval_id"] = event["approval_id"]
            policy["approvals"] = event.get("approvals") or "user"
        badge = {"tone": tone, "policy": policy}
        call_id = event.get("call_id")
        if isinstance(call_id, str) and call_id:
            # Parallel calls finish validation in any order, so only the id
            # pins a verdict to the right row.
            step = self._calls_by_id.get(call_id)
            if step is None:
                self._pending_by_call[call_id] = badge
            else:
                self._recorder.update(step, **badge)
            return
        step = next(
            (
                candidate
                for candidate in self._calls_in_order
                if candidate.status is StepStatus.RUNNING
                and candidate.policy is None
                and self._tool_names.get(candidate.id) == tool
            ),
            None,
        )
        if step is None:
            self._pending_policies.setdefault(tool, deque()).append(badge)
            return
        self._recorder.update(step, **badge)

    def _attach_terminal_policy_event(self, event: dict[str, Any], rule: str) -> None:
        """Show why a call was finally refused (review_timeout, declined…).

        The gate's ``_deny`` closes the call: the badge carries the rule and
        no approval id. It is bound only by the call id (or, without one, to
        an already running row of that tool); a terminal refusal is never
        queued for a later call of the same tool.
        """
        decision = str(event.get("decision") or "deny")
        if decision not in {"deny", "unavailable"}:
            return
        badge = _terminal_policy_badge(
            str(event.get("tool") or ""),
            rule,
            decision,
            source=str(event.get("source") or ""),
            reasons=event.get("reasons"),
            filter_name=event.get("filter"),
        )
        tool = str(event.get("tool") or "")
        call_id = event.get("call_id")
        if isinstance(call_id, str) and call_id:
            step = self._calls_by_id.get(call_id)
            if step is None:
                self._pending_by_call[call_id] = badge
            else:
                self._recorder.update(step, **badge)
            return
        step = next(
            (
                candidate
                for candidate in self._calls_in_order
                if candidate.status is StepStatus.RUNNING
                and self._tool_names.get(candidate.id) == tool
            ),
            None,
        )
        if step is not None:
            self._recorder.update(step, **badge)

    # -- tools the host runs (auto_run_tools, init_tools) -------------------
    def tool_call_started(
        self, agent_key: Optional[str], tool_name: str, arguments: Any = None,
        *, call_id: Optional[str] = None, startup: bool = False,
    ) -> None:
        """Show a tool the host runs before the model is asked as a trace row.

        Only a configured ``auto_run_tools`` call passes ``startup=True``: that
        row is the host's own set-up call. It joins no generation (the one
        current under this parent is the model's answer, or the next one's),
        takes no model usage, and the page shows these calls in a block of
        their own. ``init_tools`` are the caller's (the model's or the
        orchestrator's) calls and keep the ordinary generation rules.
        """
        name = str(tool_name or "tool")
        subtitle = tool_subtitle(name, arguments)
        if subtitle is None:
            subtitle = clip(summarize(arguments, 160).replace("\n", " "), 120)
        step = self._recorder.open(
            StepKind.TOOL, tool_title(name, None) or name, parent_id=self._parent_id,
            tool=name, startup=startup,
            subtitle=subtitle or ("set-up step" if startup else ""), detail=summarize(arguments),
            input_payload=normalize_payload(arguments, role="input", tool=name),
        )
        self._host_calls.setdefault(name, deque()).append(step)
        # The id lets a policy verdict for this exact host call reach this row
        # even while a same-named model call runs next to it.
        self._tool_names[step.id] = name
        if call_id:
            self._host_calls_by_id[call_id] = step
            self._calls_by_id[call_id] = step

    def tool_call_finished(
        self, agent_key: Optional[str], tool_name: Optional[str], output: Any = "",
        *, call_id: Optional[str] = None,
    ) -> None:
        """Close that row; a failure or a policy refusal is shown as an error."""
        name = str(tool_name or "tool")
        waiting = self._host_calls.get(name)
        # A call identified by its own id closes its own row; the name FIFO is
        # only the fallback for callers that predate ids (parallel init_tools
        # of two executors use the same tool name with different arguments).
        step = None
        if call_id:
            step = self._host_calls_by_id.pop(call_id, None)
            self._calls_by_id.pop(call_id, None)
            if step is not None and waiting:
                for index, item in enumerate(waiting):
                    if item is step:
                        del waiting[index]
                        break
        if step is None and waiting:
            step = waiting.popleft()
        text = output if isinstance(output, str) else str(output if output is not None else "")
        blocked = is_policy_block(text)
        payload = normalize_payload(output, tool=name)
        # A tool that reports a failure in its payload (MCP `isError`, or a
        # memory tool's soft `{"error": ...}`) is an error even without a prefix.
        failed = blocked or bool(payload.get("is_error")) or text.lstrip().startswith(("❌", "Error", "error:"))
        status = StepStatus.ERROR if failed else StepStatus.DONE
        # A terminal policy event may already have counted this refusal; a
        # blocked result without one is counted here so the held badge stays
        # one per call.
        already_refused = bool(
            step is not None and isinstance(step.policy, dict)
            and step.policy.get("decision") in {"deny", "unavailable"}
            and not step.policy.get("awaiting")
        )
        if blocked and not already_refused:
            self._held[0] += 1
        badge: dict[str, Any] = {}
        if blocked and step is not None:
            # Even if the policy event was missed, the refusal payload keeps
            # the rule (review_timeout, declined…) and the row must show it.
            found = _blocked_result_badge(name, policy_block_payload(text))
            if found is not None:
                badge = found
        # The typed payload already carries this text: keep it once.
        raw = output if isinstance(output, str) else ""
        body = "" if redundant_with_payload(raw, payload) else summarize(output)
        if step is None:
            self._recorder.note(
                StepKind.TOOL, tool_title(name, None) or name, tool=name, body=body,
                result_payload=payload, status=status, parent_id=self._parent_id,
                **badge,
            )
            return
        if call_id:
            self._tool_names.pop(step.id, None)
        self._recorder.close(step, body=body, result_payload=payload, status=status, **badge)

    def _note_failures(self, failures: Sequence[Any], *, same_model: bool) -> None:
        """Show the failed attempts of this turn as one warn step.

        Two keys of one model are two attempts, not two models: the title says
        how many attempts failed and the subtitle names each model once, while
        the body keeps one line per key with its own verdict. *same_model* says
        the model answered on another of its keys after it was already shown, so
        the step says that instead of pretending a model switch happened.
        """
        names = list(dict.fromkeys(failure.key for failure in failures))
        repeated = len(names) != len(failures)
        noun = "attempt" if repeated else "model"
        plural = noun + "s" if len(failures) != 1 else noun
        if same_model:
            title = f"{len(failures)} {plural} failed; {names[0]} answered on another key"
        else:
            title = f"{len(failures)} {plural} failed before this answer"
        self._recorder.note(
            StepKind.ERROR,
            title,
            parent_id=self._parent_id,
            subtitle=", ".join(names),
            body=_failure_body(failures),
            tone="warn",
        )

    @property
    def author_key(self) -> str:
        """The stable identity of whoever speaks through this view.

        Set when routing learns it (``web_chat.session``), read by the event
        log and by commentary: the badge colour is hashed from this, so it
        must survive a renamed agent, a model switch and a new run.
        """
        return self._author_key

    @author_key.setter
    def author_key(self, value: str) -> None:
        self._author_key = value or ""

    # -- entry point -------------------------------------------------------
    def handle_event(
        self, event: Any, *, agent_key: Optional[str] = None
    ) -> Optional[str]:
        from agents import RawResponsesStreamEvent, RunItemStreamEvent

        try:
            from core.fallback_model import (
                selected_model_info,
                selected_model_key,
                take_selected_model_failures,
            )

            model_key = selected_model_key()
            # Drain on every event: a failed key of the model that is
            # already answering must be shown now, not attached to whatever
            # model answers next. The list is empty on the usual event.
            failures = take_selected_model_failures()
            if failures:
                self._note_failures(failures, same_model=model_key == self._model_key)
            # The turn's selection is one record for the whole turn
            # (core.fallback_model.ModelSelection), and a sub-agent's stream
            # writes its key into it too. Only the turn's own raw model stream
            # names the answering model: a nested view never speaks for the
            # answer, and a view handling an item event (the tool events around
            # a sub-agent's run) may be reading the sub-agent's key. The turn's
            # own key is read again at its next raw event.
            if (
                model_key
                and not self._nested
                and isinstance(event, RawResponsesStreamEvent)
            ):
                previous = self._model_key
                info = selected_model_info() or {}
                if self._first_model_key is None:
                    self._first_model_key = model_key
                self._model_key = model_key
                self._model_provider = info.get("provider") or ""
                self._model_label = info.get("label") or ""
                # Усилие — этого кандидата: поток без усилия его не наследует.
                self._model_effort = info.get("effort") or None
                if self._emit_event is not None and previous != model_key:
                    # ``from`` is the model the turn started on, or the one that
                    # failed this request: the page shows a switch, not a label.
                    # provider/label/effort — только когда поток их назвал:
                    # голый ключ кадра не меняет.
                    frame: dict[str, Any] = {"type": "model", "key": model_key, "from": previous}
                    if self._model_provider:
                        frame["provider"] = self._model_provider
                    if self._model_label:
                        frame["label"] = self._model_label
                    if self._model_effort:
                        frame["effort"] = self._model_effort
                    self._emit_event(frame)
            if isinstance(event, RawResponsesStreamEvent):
                return self._on_raw_event(event, agent_key)
            if isinstance(event, RunItemStreamEvent):
                self._on_item_event(event, agent_key)
        except Exception:  # never let a rendering bug abort a run
            logger.exception("Failed to process web stream event")
        return None

    def answer_model(self) -> Optional[dict[str, Any]]:
        """The model that answered the turn, for the answer's stored chip.

        ``{"key", "from"}``: the model of the turn's own stream, and the one
        it started on when the answer came from another key. None before the
        turn's stream named a model. A nested view answers for its turn.
        Фактическая атрибуция добавляется только когда поток её назвал
        (``provider``/``label``/``effort``), как в живом model-кадре.
        """
        view = self._answer_view
        key = view._model_key
        if key is None:
            return None
        origin = view._first_model_key
        answer: dict[str, Any] = {"key": key, "from": origin if origin != key else None}
        if view._model_provider:
            answer["provider"] = view._model_provider
        if view._model_label:
            answer["label"] = view._model_label
        if view._model_effort:
            answer["effort"] = view._model_effort
        return answer

    # -- tool calls being written -----------------------------------------
    def _writing_key(self, item_id: Any, data: Any) -> tuple:
        return (self._response_seq, item_id, field_of(data, "output_index"))

    def _on_call_started(self, data: Any) -> None:
        item = field_of(data, "item")
        if field_of(item, "type") != "function_call":
            return
        item_id, call_id = field_of(item, "id"), field_of(item, "call_id")
        if not item_id:
            return
        # Текст перед вызовом в этом же ответе — narration, а не финальный ответ:
        # сбрасываем его строкой сообщения ДО открытия строки инструмента, чтобы
        # в ленте он шёл раньше вызова (at_ms/seq) и получил ту же генерацию.
        # Остаток по-прежнему сбрасывает run item tool_called (fallback провайдеров
        # без output_item.added или если текст пришёл уже после открытия вызова).
        self._flush_narration()
        name = str(field_of(item, "name") or "")
        step = self._recorder.open(
            StepKind.TOOL, tool_title(name, None) or name or "Tool call",
            parent_id=self._parent_id, tool=name, subtitle="writing the call…",
        )
        key = self._writing_key(item_id, data)
        self._writing[key] = step
        self._written_chars[key] = 0
        self._tool_names[step.id] = name
        if call_id:
            # Its tool_called item, or a sub-agent's block, takes this row over.
            self._calls_by_id[call_id] = step
            self._calls_in_order.append(step)

    def _on_call_written(self, data: Any, text: Optional[str]) -> None:
        item_id = field_of(data, "item_id")
        key = self._writing_key(item_id, data)
        step = self._writing.get(key) if item_id else None
        if step is None or not isinstance(text, str):
            return
        before = self._written_chars[key]
        after = self._written_chars[key] = before + len(text)
        # Every 2000 characters: often enough to show progress, rarely enough
        # not to flood the trace with an update per token.
        if before == 0 or after // 2000 != before // 2000:
            self._recorder.update(step, subtitle=f"writing the call: {after:,} characters so far")

    def drop_unwritten_calls(self, error: str = "The model stopped before it finished this call.") -> None:
        """Settle the rows of calls whose writing never finished (the run ended)."""
        for item_id, step in list(self._writing.items()):
            del self._writing[item_id]
            self._written_chars.pop(item_id, None)
            if step.status is StepStatus.RUNNING and step.kind is StepKind.TOOL:
                self._recorder.close(step, status=StepStatus.ERROR, body=error)

    # -- raw token stream --------------------------------------------------
    def _on_raw_event(self, event: Any, agent_key: Optional[str] = None) -> Optional[str]:
        text, data_type = _delta_text(event)
        if data_type == "response.created":
            # A new model response: its output indexes start again from 0.
            self._response_seq += 1
            # The one confirmed boundary of a generation: every step this
            # answer produces carries its id, and its usage counts once for it.
            self._response_generation = self._recorder.start_generation(self._parent_id)
            self._generation_stale = False
            # The response began streaming: start the answer's clock. This is
            # the provider's own signal, not the request leaving us or reaching
            # it, so the transport time before it is never counted as TTFT.
            # Only the main agent's answer is the turn's answer; a sub-agent's
            # TTFT belongs to its own block and is not this turn's headline.
            if self._parent_id is None:
                self._recorder.response_started()
            return None
        if self._generation_stale:
            # A response began without ``response.created``: its boundary is
            # unknown, so its steps must not inherit the previous generation's
            # identity (nor be attributed its tokens).
            self._recorder.generation_unknown(self._parent_id)
            self._generation_stale = False
        if data_type == "response.output_item.added":
            self._on_call_started(getattr(event, "data", None))
            return None
        if data_type == "response.function_call_arguments.delta":
            self._on_call_written(getattr(event, "data", None), text)
            return None
        if data_type in REASONING_DELTA_EVENTS:
            # Forward whitespace too: paragraph breaks are part of the thinking.
            if isinstance(text, str) and text:
                self._recorder.reasoning_delta(text, parent_id=self._parent_id)
            return None
        if data_type == "response.completed":
            # Count this response's tokens before its thinking step closes:
            # the usage rides the completed response, and the open reasoning
            # step is the one those tokens belong to.
            data = getattr(event, "data", None)
            response = field_of(data, "response")
            usage = field_of(data, "usage") or field_of(response, "usage")
            generation_id, self._response_generation = self._response_generation, None
            # Whatever streams next is another response's: it must confirm its
            # own boundary before any step is attributed to it.
            self._generation_stale = True
            self._recorder.record_usage(
                usage, parent_id=self._parent_id, generation_id=generation_id
            )
            self._recorder.end_reasoning(parent_id=self._parent_id)
        if not is_output_delta(data_type):
            # Tool call arguments stream as deltas of their own; they belong to
            # the step that is already showing them, never to the answer.
            return None
        if not isinstance(text, str) or not text:
            return None
        if text.strip():
            # Only *visible* output means the model stopped thinking and started
            # answering. Some providers interleave blank output deltas with
            # reasoning; ending the step on those would shred it into fragments.
            self._recorder.end_reasoning(parent_id=self._parent_id)
            # The answer's first visible token: this is the boundary the TTFT
            # measures to, and only once per turn (the main agent's answer).
            if self._parent_id is None:
                self._recorder.first_token()
        self._narration += text
        self._emit_token(text)
        return text

    # -- run items ---------------------------------------------------------
    def _on_item_event(self, event: Any, agent_key: Optional[str]) -> None:
        name = getattr(event, "name", "")
        item = getattr(event, "item", None)
        if item is None:
            return
        self._recorder.end_reasoning(parent_id=self._parent_id)
        if name in {"tool_called", "handoff_requested"}:
            self._flush_narration()
        handler = {
            "message_output_created": self._on_message_output,
            "tool_called": self._on_tool_called,
            "tool_output": self._on_tool_output,
            "handoff_requested": self._on_handoff_requested,
            "handoff_occured": self._on_handoff_occured,
            "mcp_list_tools": self._on_mcp_list_tools,
        }.get(name)
        if handler is not None:
            handler(item, agent_key)

    def _on_message_output(self, item: Any, agent_key: Optional[str]) -> None:
        """A whole output message: public only when the provider called it commentary.

        The provider is the only party that knows whether a child's words were
        meant for people, and it says so once, on the finished message item. A
        view without a public log (anything but a real sub-agent) has no
        channel, and a message with no phase or ``final_answer`` stays internal.
        """
        if _message_phase(item) != COMMENTARY_PHASE or self._commentary_log is None:
            return
        text = _message_output_text(item)
        if not text.strip():
            return
        # The trace row is opened with the event below; the buffered deltas are
        # the same words, so they must not become a second row at the next call.
        self._narration = ""
        raw = getattr(item, "raw_item", item)
        item_id = field_of(raw, "id") or field_of(item, "id")
        if not item_id:
            self._commentary_seq += 1
            item_id = f"commentary-{self._commentary_seq}"
        self.record_commentary(text, origin=str(item_id))

    def _flush_narration(self) -> None:
        text, self._narration = self._narration.strip(), ""
        if not text:
            return
        step = self._recorder.note(
            StepKind.MESSAGE,
            "Message",
            subtitle=clip(text, 120),
            body=text,
            parent_id=self._parent_id,
        )
        # The same words are a typed public message, with an id a replay keeps.
        self.record_message(text, step_id=step.id, at_ms=step.at_ms)
        if self._reset_answer is not None:
            self._reset_answer()

    def _on_tool_called(self, item: Any, agent_key: Optional[str]) -> None:
        info = tool_event_info(item)
        arguments = info.get("arguments")
        call_id = info.get("call_id")
        tool_name = str(info.get("tool_name") or "")
        name = _tool_display_name(info)
        # Human heading/caption; fall back to the raw name and argument blob.
        title = tool_title(tool_name, info.get("server_label")) or name
        block = self._calls_by_id.get(call_id) if call_id else None
        if block is None:
            # Some providers change a call's id while it is written: the row
            # that showed it being written is the earliest one of this tool
            # still being written - the call takes it, keeping its place.
            block = self._oldest_writing(tool_name)
        subtitle = tool_subtitle(tool_name, arguments)
        if subtitle is None:
            subtitle = clip(summarize(arguments, 160).replace("\n", " "), 120)
        fields = {
            # A sub-agent's block is titled by the agent; the call keeps its name.
            "tool": name,
            "subtitle": subtitle,
            "detail": summarize(arguments),
            "input_payload": normalize_payload(arguments, role="input", tool=tool_name,
                                               markdown=bool(block and block.kind is StepKind.AGENT)),
            "refs": context_refs(arguments),
        }
        if block is not None and block.kind is StepKind.AGENT:
            # The sub-agent already opened this call's block; add what it was asked.
            self._forget_writing(block)
            self._recorder.update(block, **fields)
            self._tool_names[block.id] = str(info.get("tool_name") or "")
            self._follow_plan(tool_name, arguments, call_id)
            return
        if block is not None and self._forget_writing(block):
            # The row that showed the call while it was written becomes the call's,
            # with the tokens of the response that wrote it.
            self._recorder.claim_usage(block)
            step = self._recorder.update(block, title=title, **fields)
        else:
            step = self._recorder.open(
                StepKind.TOOL, title, parent_id=self._parent_id, **fields
            )
            self._calls_in_order.append(step)
        self._tool_names[step.id] = tool_name
        badge = self._pending_by_call.pop(call_id, None) if call_id else None
        if badge is None:
            waiting = self._pending_policies.get(tool_name)
            # A request for the user's approval names one call: applying it to
            # another same-named call would offer dead Allow/Decline buttons.
            while waiting:
                candidate = waiting.popleft()
                policy = candidate.get("policy") if isinstance(candidate, dict) else None
                if isinstance(policy, dict) and policy.get("approval_id"):
                    logger.debug(
                        "dropping an unbound approval badge for %s (%s)",
                        tool_name,
                        policy.get("title"),
                    )
                    continue
                badge = candidate
                break
        if badge is not None:
            self._recorder.update(step, **badge)
        if call_id:
            self._calls_by_id[call_id] = step
        self._follow_plan(tool_name, arguments, call_id)

    def _follow_plan(self, tool_name: str, arguments: Any, call_id: Optional[str]) -> None:
        """Hand a tracker call to the plan board; its result follows by call id."""
        if tool_name not in TRACKED_TOOLS and not claimed_task_ids(arguments):
            return
        self._plan.called(tool_name, arguments)
        if call_id:
            self._plan_calls[call_id] = (tool_name, arguments)

    def _on_tool_output(self, item: Any, agent_key: Optional[str]) -> None:
        info = tool_event_info(item)
        step = self._take_pending_call(info.get("call_id"))
        value = info.get("output")
        planned = self._plan_calls.pop(info.get("call_id"), None)
        if planned is not None:
            self._plan.finished(*planned, value)
        output = summarize(value)
        tool_name = self._tool_names.get(step.id, "") if step else str(info.get("tool_name") or "")
        result_payload = normalize_payload(
            value, tool=tool_name,
            markdown=bool(step and step.kind is StepKind.AGENT) or tool_name in {"Agent", "WebSpider"}
        )
        # The typed payload already carries this text: keep it once.
        raw = value if isinstance(value, str) else ""
        body = "" if redundant_with_payload(raw, result_payload) else output
        status = (
            StepStatus.ERROR
            if result_payload.get("is_error")
            else StepStatus.DONE
        )
        if step is not None and step.status is StepStatus.ERROR:
            # An early failure (the executor could not be prepared) is final:
            # the later tool output text must not turn the block green.
            status = StepStatus.ERROR
        if step is None:
            # Output without a matching call (resumed run, auto-run tool): still
            # worth showing, just without a duration.
            name = _tool_display_name(info)
            title = (
                tool_title(str(info.get("tool_name") or ""), info.get("server_label"))
                or name
            )
            self._recorder.note(
                StepKind.TOOL, title, tool=name, body=body,
                result_payload=result_payload, status=status, parent_id=self._parent_id
            )
            return
        self._recorder.close(step, body=body, result_payload=result_payload, status=status)

    def _on_handoff_requested(self, item: Any, agent_key: Optional[str]) -> None:
        target = field_of(getattr(item, "raw_item", None), "name") or "agent"
        self._recorder.note(
            StepKind.HANDOFF,
            f"Delegating to {target}",
            subtitle=self.agent_label,
            body="The agent is handing the next part of the task to a sub-agent.",
            parent_id=self._parent_id,
        )

    def _on_handoff_occured(self, item: Any, agent_key: Optional[str]) -> None:
        source = (
            field_of(getattr(item, "source_agent", None), "name")
            or agent_key
            or self.agent_label
        )
        target = field_of(getattr(item, "target_agent", None), "name") or "agent"
        self._recorder.note(
            StepKind.HANDOFF,
            f"{source} → {target}",
            subtitle="Control transferred",
            parent_id=self._parent_id,
        )

    def _on_mcp_list_tools(self, item: Any, agent_key: Optional[str]) -> None:
        raw_item = getattr(item, "raw_item", None)
        server = field_of(raw_item, "server_label") or "mcp"
        tools = field_of(raw_item, "tools") or []
        names = [str(field_of(tool, "name") or tool) for tool in tools]
        self._recorder.note(
            StepKind.MCP,
            f"Connected to {server}",
            subtitle=f"{len(names)} tools available",
            body="\n".join(names),
            result_payload=normalize_payload(names),
            parent_id=self._parent_id,
        )

    def _oldest_writing(self, tool_name: str) -> Optional[Step]:
        """The earliest row of a *tool_name* call still being written."""
        for step in self._writing.values():
            if self._tool_names.get(step.id) == tool_name and step.status is StepStatus.RUNNING:
                return step
        return None

    def _forget_writing(self, step: Step) -> bool:
        """Whether *step* was a row of a call being written; it no longer is."""
        for item_id, writing in list(self._writing.items()):
            if writing is step:
                del self._writing[item_id]
                self._written_chars.pop(item_id, None)
                return True
        return False

    def _take_pending_call(self, call_id: Optional[str]) -> Optional[Step]:
        """Match an output to its call, falling back to the oldest open call."""
        step = self._calls_by_id.pop(call_id, None) if call_id else None
        if step is None:
            while self._calls_in_order:
                candidate = self._calls_in_order.popleft()
                if candidate.status is StepStatus.RUNNING:
                    return candidate
            return None
        try:
            self._calls_in_order.remove(step)
        except ValueError:
            pass
        return step
