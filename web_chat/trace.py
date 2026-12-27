"""Structured reasoning trace for the web chat.

A turn is shown in the UI as a timeline of *steps*: the agent thinking, calling
a tool, reading context, handing work to a sub-agent. This module owns that
vocabulary, the wire format, and the recorder that mints and closes steps. It
knows nothing about HTML, websockets or the Agents SDK - the observer feeds it,
the transport ships its events, the client renders them.

Wire protocol (one JSON object per event; the transport adds ``run_id``):

``{"type": "step", "step": {...}}``
    Upsert a step by ``step.id``. The same id is sent again when the step
    completes, carrying its result and duration, so the client only ever needs
    a map from id to step.
``{"type": "reasoning", "id": ..., "delta": "..."}``
    Append a fragment to a reasoning step already announced by a ``step`` event.
    Keeps live thinking cheap: the full step is only re-sent when it closes.
``{"type": "step_removed", "id": ...}``
    Drop a step announced earlier (thinking that turned out to be empty).
``{"type": "token", "content": "..."}``
    A fragment of the user-visible answer.

Steps form a tree through ``parent_id``: a sub-agent's work is a timeline of its
own, nested under the ``agent`` step of the call that started it. The wire and
the stored trace stay flat lists; the client assembles the tree.
"""

from __future__ import annotations

import itertools
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlparse

from core.context import is_tool_result  # noqa: F401 - part of this module's API
from core.run_stream import field_of

#: Longest tool payload kept in a step; the UI shows the head and says so.
DETAIL_LIMIT = 4000
#: Longest single context-chip label.
LABEL_LIMIT = 48
#: A step's big fields (what a call took, what it returned, its prose) are
#: fetched on demand instead of being sent with every frame. One rule for the
#: live stream and for a stored conversation (see ``slim_steps``).
LAZY_STEP_FIELDS = ("input_payload", "result_payload", "body", "detail")
#: A field this small stays where it is: fetching it would cost more than it saves.
LAZY_FIELD_BYTES = 2048
#: How much of a trimmed ``detail`` still rides along (the agent row reads its task).
LAZY_DETAIL_PREVIEW = 400
#: Steps whose ``body`` is their content, not a copy of a payload: thinking,
#: narration between actions, a failure. Trimming it would delete the step.
PROSE_KINDS = frozenset({"reasoning", "message", "error"})


def _size(value: Any) -> int:
    """Cost of a field on the wire, in bytes of UTF-8 JSON."""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    try:
        return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return len(str(value).encode("utf-8"))


def slim_step(step: dict[str, Any]) -> dict[str, Any]:
    """*step* without the payloads it can be asked for later; ``lazy`` when cut.

    The same projection serves a live ``step`` frame and a stored conversation:
    identity, labels and status always travel, big fields do not. A prose step
    keeps its ``body`` - that text is the step, and the live client already
    renders it from the reasoning deltas.
    """
    heavy = [name for name in LAZY_STEP_FIELDS if _size(step.get(name)) > LAZY_FIELD_BYTES]
    if step.get("kind") in PROSE_KINDS and "body" in heavy:
        heavy.remove("body")
    if not heavy:
        return step
    light = {key: value for key, value in step.items() if key not in heavy}
    # The agent row reads its task from ``detail``: keep the start of it.
    if "detail" in heavy and isinstance(step.get("detail"), str):
        light["detail"] = step["detail"][:LAZY_DETAIL_PREVIEW]
    light["lazy"] = True
    return light


def slim_steps(steps: Optional[list]) -> Optional[list]:
    """*steps* without their large payloads; each step that lost one is ``lazy``."""
    if not steps:
        return steps
    return [slim_step(step) if isinstance(step, dict) else step for step in steps]


def redundant_with_payload(body: str, payload: Any, *, limit: int = LAZY_FIELD_BYTES) -> bool:
    """Whether *body* is exactly the text *payload* already carries.

    Small bodies stay: old clients read ``body`` and the duplicate is cheap.
    A long one is dropped, so a stored or streamed step holds its output once.
    A payload truncates its source at its own limit, so a prefix counts too.
    """
    if not isinstance(body, str) or len(body) <= limit or not isinstance(payload, dict):
        return False
    if payload.get("version") != 1:
        return False
    raw = payload.get("raw_text")
    if isinstance(raw, str) and raw:
        if raw == body or body.startswith(raw) or raw.startswith(body):
            return True
    parts = payload.get("parts") or []
    texts = [part.get("data") for part in parts if isinstance(part, dict)]
    return len(texts) == 1 and isinstance(texts[0], str) and texts[0] == body


class StepKind(str, Enum):
    """What kind of work a step represents. Drives the icon and accent colour."""

    PREPARE = "prepare"
    ROUTING = "routing"
    REASONING = "reasoning"
    TOOL = "tool"
    HANDOFF = "handoff"
    AGENT = "agent"  # a sub-agent run; its steps nest under it
    MCP = "mcp"
    MESSAGE = "message"  # narration the agent wrote between its actions
    COMPACT = "compact"  # the context was summarized or old tool outputs left out
    PLAN = "plan"  # the tracker tasks of the conversation (web_chat.plan_board)
    ERROR = "error"


class StepStatus(str, Enum):
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"


@dataclass(slots=True, frozen=True)
class ContextRef:
    """One thing the agent looked at, rendered as a chip underneath its step."""

    kind: str  # "file" | "url" | "query" | "agent" | "task"
    label: str
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "label": self.label, "detail": self.detail}


@dataclass(slots=True)
class Step:
    """One entry in a turn's timeline.

    ``detail`` holds the input (tool arguments), ``body`` the result or the
    reasoning text. Typed payloads are additive; these strings serve old clients.
    """

    id: str
    kind: StepKind
    title: str
    status: StepStatus = StepStatus.RUNNING
    subtitle: str = ""
    detail: str = ""
    body: str = ""
    refs: list[ContextRef] = field(default_factory=list)
    at_ms: int = 0
    duration_ms: Optional[int] = None
    tone: str = "neutral"
    policy: Optional[dict[str, Any]] = None
    parent_id: Optional[str] = None  # the ``agent`` step this one runs under
    #: The model response (generation) this step belongs to, when the
    #: provider confirmed one with ``response.created``; ``None`` = unknown.
    generation_id: Optional[str] = None
    #: The host ran this call before the model was asked (auto_run_tools,
    #: init_tools): not the model's work, so it belongs to no generation and
    #: takes no model usage; the page shows such calls in a block of their own.
    startup: bool = False
    tool: str = ""  # the tool a ``tool`` or ``agent`` step called, as titled
    tokens_in: int = 0  # prompt tokens of the model responses this step spent
    tokens_out: int = 0  # completion tokens of the model responses this step spent
    # Состояние учёта этого шага: ``known`` — генерация usage сообщила (ноль
    # включительно), ``unknown`` — генерация была, но usage провайдер не дал,
    # ``none`` — вызова модели за шагом нет (startup, prepare, plain lane).
    usage_state: str = "none"
    cached_in: int = 0  # часть tokens_in из кэша промпта, если провайдер сообщил
    reasoning_out: int = 0  # часть tokens_out на рассуждение, если сообщил
    # Итог поддерева контейнера (agent/parallel): сумма по distinct генерациям
    # самого шага и потомков; ``None`` — поддерево не считалось (нет генераций).
    subtree_tokens_in: Optional[int] = None
    subtree_tokens_out: Optional[int] = None
    subtree_cached_in: Optional[int] = None
    subtree_reasoning_out: Optional[int] = None
    subtree_missing: int = 0  # distinct генераций поддерева без usage
    # Расход строго потомков контейнера (без своей генерации): ноль здесь при
    # delegate_generations > 0 — известное отсутствие расхода делегата.
    delegate_tokens_in: Optional[int] = None
    delegate_tokens_out: Optional[int] = None
    delegate_missing: int = 0
    delegate_generations: int = 0
    input_payload: dict[str, Any] | None = None
    result_payload: dict[str, Any] | None = None
    plan: dict[str, Any] | None = None  # a ``plan`` step's tasks (web_chat.plan_board)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "title": self.title,
            "status": self.status.value,
            "subtitle": self.subtitle,
            "detail": self.detail,
            "body": self.body,
            "refs": [ref.as_dict() for ref in self.refs],
            "at_ms": self.at_ms,
            "duration_ms": self.duration_ms,
            "tone": self.tone,
            "policy": self.policy,
            "parent_id": self.parent_id,
            "generation_id": self.generation_id,
            "startup": self.startup,
            "tool": self.tool,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "usage_state": self.usage_state,
            "cached_in": self.cached_in,
            "reasoning_out": self.reasoning_out,
            "subtree_tokens_in": self.subtree_tokens_in,
            "subtree_tokens_out": self.subtree_tokens_out,
            "subtree_cached_in": self.subtree_cached_in,
            "subtree_reasoning_out": self.subtree_reasoning_out,
            "subtree_missing": self.subtree_missing,
            "delegate_tokens_in": self.delegate_tokens_in,
            "delegate_tokens_out": self.delegate_tokens_out,
            "delegate_missing": self.delegate_missing,
            "delegate_generations": self.delegate_generations,
            "input_payload": self.input_payload,
            "result_payload": self.result_payload,
            "plan": self.plan,
        }


def summarize(value: Any, limit: int = DETAIL_LIMIT) -> str:
    """Render a tool payload as text the UI can show verbatim."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(("{", "[")):
            try:  # Tool arguments usually arrive as a JSON string; pretty-print it.
                text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
            except ValueError:
                pass
    elif isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    else:
        text = str(value)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n... ({len(text) - limit} more characters)"


def clip(text: Any, limit: int = LABEL_LIMIT) -> str:
    """Collapse whitespace and cut to ``limit`` characters with an ellipsis."""
    collapsed = " ".join(str(text).split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "…"


def _as_json(value: Any) -> Any:
    """Tool arguments arrive as dicts or as JSON strings; normalize to a dict."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


_REF_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("url", ("url", "urls", "link", "links", "source")),
    ("file", ("path", "paths", "file", "files", "file_path", "filename", "directory")),
    ("query", ("query", "q", "pattern", "search", "question", "keyword")),
    # A tracker id a beads tool touched: the chip deep-links into /tasks.
    ("task", ("bead_id", "bead_ids", "task_id", "issue_id")),
)


def _ref_label(kind: str, value: str) -> str:
    if kind == "url":
        host = urlparse(value).netloc or value
        return clip(host[4:] if host.startswith("www.") else host)
    if kind == "file":
        return clip(value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or value)
    return clip(value)


def context_refs(arguments: Any) -> list[ContextRef]:
    """Pull the files, URLs, queries and tracker ids a tool call touched out of its arguments.

    Deliberately shallow and key-driven: the chips must never claim the agent
    read something it did not, so only well-known argument names are trusted.
    """
    payload = _as_json(arguments)
    if not isinstance(payload, dict):
        return []
    refs: list[ContextRef] = []
    seen: set[tuple[str, str]] = set()
    for kind, keys in _REF_KEYS:
        for key in keys:
            raw = payload.get(key)
            for value in raw if isinstance(raw, (list, tuple)) else [raw]:
                if not isinstance(value, str) or not value.strip():
                    continue
                detail = value.strip()
                if (kind, detail) in seen:
                    continue
                seen.add((kind, detail))
                refs.append(
                    ContextRef(kind, _ref_label(kind, detail), clip(detail, 200))
                )
    return refs


def stream_breakdown(
    *,
    response_ms: int,
    first_token_ms: Optional[int] = None,
    end_ms: Optional[int] = None,
) -> dict[str, int]:
    """The answering response's own clock: wait for the first token, then streaming.

    Measured from the start of the response that produced the answer (the
    provider's ``response.created``), so a tool-first turn (whose first model
    call only wrote a call) reports the answer's TTFT, not the turn's. It is
    not the request send time, which is not observable here. The same shape
    serves a live frame and a stored message.
    """
    record: dict[str, int] = {}
    if first_token_ms is not None:
        record["ttft_ms"] = max(int(first_token_ms) - int(response_ms), 0)
    if end_ms is not None:
        record["total_ms"] = max(int(end_ms) - int(response_ms), 0)
        if first_token_ms is not None:
            record["streaming_ms"] = max(int(end_ms) - int(first_token_ms), 0)
    return record


def _entry_state(entry: list[Any]) -> str:
    """Состояние pending-записи bucket'а: записи без показаний — unknown."""
    return str(entry[6]) if len(entry) > 6 else "known"


class TraceRecorder:
    """Owns the steps of a single turn: mints them, closes them, emits upserts.

    Synchronous on purpose - it is driven from the stream observer, which the
    Agents SDK calls inline. ``emit`` must therefore not block (the transport
    passes ``Queue.put_nowait``).
    """

    def __init__(
        self,
        emit: Callable[[dict[str, Any]], None],
        *,
        clock: Callable[[], float] = time.monotonic,
        on_usage: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        self._emit = emit
        self._clock = clock
        self._on_usage = on_usage
        self._origin = clock()
        self._ids = itertools.count(1)
        self._steps: dict[str, Step] = {}
        # One live thinking step per agent: a sub-agent thinks alongside its
        # caller (and its siblings), keyed by the ``agent`` step it runs under.
        self._open_reasoning: dict[Optional[str], Step] = {}
        # Tokens of a completed response that named no step yet, waiting for
        # the step(s) its response opens next (a model's tool calls - one or,
        # with parallel_tool_calls, several - stream as items right after its
        # response completes). Every step opened before the next response's
        # usage arrives sees this same amount: parallel calls from one
        # response all spent it together, so none should read as free.
        # Записи ожидания по генерациям: [gid, in, out, cached, reasoning, claimed].
        # Синтетический gid у legacy-ответа позволяет клиенту не складывать shared дважды.
        self._pending_usage: dict[Optional[str], list[list[Any]]] = {}
        # One model response (a *generation*) per agent stream, minted when the
        # provider confirms it with ``response.created`` - the only boundary
        # this trace can trust. Every step of that answer carries the same id;
        # a stream whose boundary was never confirmed has no id at all.
        self._generation_ids = itertools.count(1)
        self._generation: dict[Optional[str], Optional[str]] = {}
        #: Tokens of a generation, written once and handed to each of its steps
        #: exactly once - however late they open or however often they claim.
        # Кортеж: (in, out, cached_in, reasoning_out).
        self._generation_usage: dict[str, tuple[int, int, int, int]] = {}
        self._generation_credited: set[str] = set()
        # Все виденные генерации (подтверждённые и legacy-synthetic): разница с
        # _generation_usage — генерации без usage (unknown), для частичного итога.
        self._generations_seen: set[str] = set()
        # Генерации, уже получившие терминальный record_usage(None): их replay
        # не должен двигать final-chip главного агента.
        self._unknown_generations: set[str] = set()
        self._legacy_ids = itertools.count(1)
        # Строки без подтверждённой границы, открытые в окне текущего
        # legacy-ответа: при его completed именно они получат его gid и
        # показания (settle), а не останутся «без вызова модели».
        self._unattributed_rows: dict[Optional[str], list[Step]] = {}
        # Все генерации строки: legacy-bucket может дать строке несколько,
        # а её проводной gid — только первую; subtree суммирует по этим наборам.
        self._step_generations: dict[str, set[str]] = {}
        self._parent_ids: set[str] = set()
        self._tokens_in = 0
        self._tokens_out = 0
        # The prompt size of the turn's latest model call of the main agent -
        # what the model actually saw when it last ran. Sub-agent calls live in
        # their own contexts and do not describe this conversation's context.
        self._last_input = 0
        # Последняя генерация главного агента (parent_id=None): (in, out, state).
        # Именно её счётчик показывает финальная реплика — не сумма хода и не
        # размер контекста. None — главный агент в этом ходе ещё не отвечал.
        self._last_main_usage: Optional[tuple[int, int, str]] = None
        # The answering model's own clock: when its latest request went out,
        # and when the first visible token of that request arrived. A turn
        # whose first model call only wrote a tool call re-opens the request
        # at the next call, so the time-to-first-token describes the answer,
        # not the turn.
        self._response_ms: Optional[int] = None
        self._first_token_ms: Optional[int] = None
        self._ttft_ms: Optional[int] = None

    @property
    def elapsed_ms(self) -> int:
        return int((self._clock() - self._origin) * 1000)

    @property
    def tokens_in(self) -> int:
        """The turn's prompt tokens so far."""
        return self._tokens_in

    @property
    def tokens_out(self) -> int:
        """The turn's completion tokens so far."""
        return self._tokens_out

    @property
    def tokens_missing(self) -> int:
        """Сколько distinct генераций хода usage так и не сообщили (unknown)."""
        return len(self._generations_seen - self._generation_usage.keys())

    @property
    def generations_known(self) -> int:
        """Сколько distinct генераций хода usage сообщили (включая нулевой)."""
        return len(self._generations_seen & self._generation_usage.keys())

    @property
    def last_input_tokens(self) -> int:
        """The prompt tokens of the turn's latest main-agent model call.

        The size of the context that call saw, unlike :attr:`tokens_in`, which
        sums every call of the turn. 0 until a call reports usage.
        """
        return self._last_input

    @property
    def final_generation_usage(self) -> Optional[dict[str, Any]]:
        """Usage последней генерации главного агента: ``{tokens_in, tokens_out, usage_state}``.

        ``usage_state`` — ``known`` (включая нулевой) или ``unknown``; ``None``
        целиком — ни одной генерации главного агента не было (``none``).
        Дочерние генерации это значение не трогают.
        """
        if self._last_main_usage is None:
            return None
        tokens_in, tokens_out, state = self._last_main_usage
        return {"tokens_in": tokens_in, "tokens_out": tokens_out, "usage_state": state}

    @property
    def response_ms(self) -> Optional[int]:
        """When the answering model's latest response began streaming.

        This is the provider's ``response.created`` event - the first moment
        the trace can see that response - **not** when the request left the
        client or reached the provider. The time before it (transport and
        queueing) is outside this boundary and is not claimed as TTFT.
        """
        return self._response_ms

    @property
    def first_token_ms(self) -> Optional[int]:
        """When the first visible token of the answer arrived."""
        return self._first_token_ms

    @property
    def ttft_ms(self) -> Optional[int]:
        """The wait for the answer's first token, from its response's start."""
        return self._ttft_ms

    # -- the answering model's boundary -----------------------------------
    def response_started(self) -> int:
        """Mark the answering response's streaming start; returns its trace-time.

        Driven by the provider's ``response.created`` event, which says a
        response exists - not that the request was sent. The send itself is
        not observable here and is never invented. A later call supersedes an
        earlier one that produced no visible token (a tool-first call).
        """
        self._response_ms = self.elapsed_ms
        return self._response_ms

    def first_token(self) -> Optional[int]:
        """Mark the answer's first visible token; returns TTFT once, then None.

        Only the first visible token after a response start is the boundary:
        the answer's clock starts once, whatever the provider interleaves it
        with. A response that wrote no answer - a tool call - is superseded by
        the next :meth:`response_started` before its TTFT is claimed, so a
        tool-first turn measures the answering response.
        """
        if self._first_token_ms is not None or self._response_ms is None:
            return None
        self._first_token_ms = self.elapsed_ms
        self._ttft_ms = max(self._first_token_ms - self._response_ms, 0)
        return self._ttft_ms

    def timings(self, *, end_ms: Optional[int] = None) -> dict[str, int]:
        """The answering response's timings (``ttft_ms``, ...), for a done frame.

        Empty when no response start was marked: an unknown time is left out,
        never filled with a zero.
        """
        if self._response_ms is None:
            return {}
        return stream_breakdown(
            response_ms=self._response_ms,
            first_token_ms=self._first_token_ms,
            end_ms=self.elapsed_ms if end_ms is None else end_ms,
        )

    # -- generations --------------------------------------------------------
    def start_generation(self, parent_id: Optional[str] = None) -> str:
        """A new model response of *parent_id*'s stream began; returns its id.

        Driven by ``response.created``: the same confirmed boundary the
        answer's clock uses. The id is local to this turn (``g1``, ``g2``...) -
        a provider's ``response.id`` cannot be trusted, some providers fake it
        or send none at all. The id stays current after the response completes
        too: its tool-call rows stream after ``response.completed`` and are
        still that answer's work.
        """
        generation_id = f"g{next(self._generation_ids)}"
        self._generation[parent_id] = generation_id
        # Новая подтверждённая граница закрывает окно legacy-bucket прошлого
        # ответа: его поздние строки уже либо взяли токены, либо не возьмут.
        self._pending_usage.pop(parent_id, None)
        self._unattributed_rows.pop(parent_id, None)
        self._generations_seen.add(generation_id)
        return generation_id

    def _mint_legacy_generation(self) -> str:
        """Синтетический id ответа без подтверждённой границы (нет ``response.created``).

        Каждый такой ответ — отдельная генерация: её токены честно пишутся один
        раз в ledger, а шаги получают этот id, чтобы клиент отличал shared-копию
        одной генерации от суммы разных ответов.
        """
        generation_id = f"u{next(self._legacy_ids)}"
        self._generations_seen.add(generation_id)
        return generation_id

    def generation_unknown(self, parent_id: Optional[str] = None) -> None:
        """The next response of *parent_id*'s stream opened without a boundary.

        Its steps are not attributed to the previous generation: an id is an
        identity, and one answer's identity must not leak onto another. They
        keep ``generation_id = None`` and the legacy ``parent_id`` accounting.
        """
        self._generation[parent_id] = None
        # Граница следующего ответа: записи ожидания прошлого ему не принадлежат.
        self._pending_usage.pop(parent_id, None)
        self._unattributed_rows.pop(parent_id, None)

    def generation_of(self, parent_id: Optional[str] = None) -> Optional[str]:
        """The generation *parent_id*'s stream is writing, or ``None`` if unknown."""
        return self._generation.get(parent_id)

    # -- step lifecycle ----------------------------------------------------
    def open(self, kind: StepKind, title: str, **fields: Any) -> Step:
        """Announce a step that is still in flight.

        The step joins its agent stream's current generation, when one was
        confirmed, and takes that generation's tokens if they were already
        reported: a call row written before its response completed still shows
        what the response spent. With no confirmed generation the legacy
        ``parent_id`` bucket applies, unchanged.

        A ``startup`` step (a tool the host ran before the model was asked)
        belongs to no generation whatever is current, and takes no pending
        usage: the model did not make that call.
        """
        parent_id = fields.get("parent_id")
        startup = bool(fields.pop("startup", False))
        generation_id = None if startup else (fields.get("generation_id") or self._generation.get(parent_id))
        fields["generation_id"] = generation_id
        claimed_gids: list[str] = []
        if startup:
            fields["startup"] = True
            # Host-вызов до модели: usage неприменим, это не unknown.
            fields.setdefault("usage_state", "none")
        elif generation_id is not None:
            # Состояние генерации на момент открытия; known проставит кредитование,
            # если usage ещё не пришёл — пока unknown (response.created уже был).
            fields.setdefault(
                "usage_state",
                "known" if generation_id in self._generation_usage else "unknown",
            )
        elif generation_id is None:
            pending = self._pending_usage.get(parent_id)
            if pending:
                fields["tokens_in"] = fields.get("tokens_in", 0) + sum(entry[1] for entry in pending)
                fields["tokens_out"] = fields.get("tokens_out", 0) + sum(entry[2] for entry in pending)
                fields["cached_in"] = fields.get("cached_in", 0) + sum(entry[3] for entry in pending)
                fields["reasoning_out"] = fields.get("reasoning_out", 0) + sum(entry[4] for entry in pending)
                # Legacy-шаг получает synthetic gid первой записи ожидания: клиент
                # дедуплицирует shared по нему, а не складывает строки повторно.
                fields["generation_id"] = pending[0][0]
                claimed_gids = [entry[0] for entry in pending]
                # Bucket со смешанными записями (известная + unknown) — частичный
                # итог строки: числа есть, но генерация без показаний тоже была.
                fields.setdefault(
                    "usage_state",
                    "unknown"
                    if any(_entry_state(entry) == "unknown" for entry in pending)
                    else "known",
                )
                for entry in pending:
                    entry[5] = True
            else:
                # Ни генерации, ни ожидания: модель за этим шагом не вызывалась
                # (prepare/routing/plain parallel lane) — не unknown, а именно none.
                fields.setdefault("usage_state", "none")
        step = Step(
            id=f"s{next(self._ids)}",
            kind=kind,
            title=title,
            at_ms=self.elapsed_ms,
            **fields,
        )
        self._steps[step.id] = step
        if parent_id:
            self._parent_ids.add(parent_id)
        if claimed_gids:
            self._step_generations[step.id] = set(claimed_gids)
        elif generation_id is not None:
            self._step_generations[step.id] = {generation_id}
            self._credit_generation(step, generation_id)
        elif not startup:
            # Без границы и без ожидающих показаний строка может принадлежать
            # ещё не завершившемуся legacy-ответу: при его completed она
            # получит gid и показания в settle, а не останется без вызова.
            self._unattributed_rows.setdefault(parent_id, []).append(step)
        self._publish(step)
        return step

    def _credit_generation(self, step: Step, generation_id: str) -> bool:
        """Given *step* its generation's tokens once; ``True`` when it took them."""
        usage = self._generation_usage.get(generation_id)
        if usage is None or step.id in self._generation_credited:
            return False
        step.tokens_in += usage[0]
        step.tokens_out += usage[1]
        step.cached_in += usage[2]
        step.reasoning_out += usage[3]
        # Генерация usage сообщила (возможно, нулевой) — это known, не unknown.
        step.usage_state = "known"
        self._generation_credited.add(step.id)
        self._step_generations.setdefault(step.id, set()).add(generation_id)
        return True

    def close(
        self, step: Step, *, status: StepStatus = StepStatus.DONE, **fields: Any
    ) -> Step:
        """Complete a step, stamping how long it took."""
        for name, value in fields.items():
            setattr(step, name, value)
        step.status = status
        step.duration_ms = max(self.elapsed_ms - step.at_ms, 0)
        # Закрытие контейнера — момент, когда его поддерево уже посчитано:
        # потомки завершаются раньше блока, и rollup уходит в том же upsert.
        self._stamp_subtree(step)
        self._publish(step)
        return step

    def _stamp_subtree(self, step: Step) -> None:
        """Итог поддерева *step* по distinct генерациям: своя плюс потомков.

        Shared-копии одной генерации на многих строках считаются один раз
        (ledger recorder'а — источник значений), а генерации без usage
        попадают в ``subtree_missing``, не в сумму. Без генераций в поддереве
        поля остаются ``None`` — блоку нечего показывать, как startup/prepare.
        """
        if step.id not in self._parent_ids:
            return
        children: dict[str, list[Step]] = {}
        for candidate in self._steps.values():
            if candidate.parent_id:
                children.setdefault(candidate.parent_id, []).append(candidate)
        own_generations = self._generations_of(step)
        descendant_generations: set[str] = set()
        stack = list(children.get(step.id, ()))
        while stack:
            descendant = stack.pop()
            descendant_generations |= self._generations_of(descendant)
            stack.extend(children.get(descendant.id, ()))
        generations = own_generations | descendant_generations
        if not generations:
            return
        totals = [0, 0, 0, 0]
        missing = 0
        delegate_totals = [0, 0, 0, 0]
        delegate_missing = 0
        for gid in generations:
            usage = self._generation_usage.get(gid)
            if usage is None:
                missing += 1
                if gid in descendant_generations:
                    delegate_missing += 1
                continue
            for index in range(4):
                totals[index] += usage[index]
                if gid in descendant_generations:
                    delegate_totals[index] += usage[index]
        step.subtree_tokens_in, step.subtree_tokens_out = totals[0], totals[1]
        step.subtree_cached_in, step.subtree_reasoning_out = totals[2], totals[3]
        step.subtree_missing = missing
        # Строго потомки: расход делегата отдельно от своей генерации, включая
        # честный ноль (delegate_generations > 0 при нулевых токенах).
        step.delegate_tokens_in, step.delegate_tokens_out = delegate_totals[0], delegate_totals[1]
        step.delegate_missing = delegate_missing
        step.delegate_generations = len(descendant_generations)

    def _generations_of(self, step: Step) -> set[str]:
        """Все генерации строки: подтверждённая одна или набор из legacy-bucket'а."""
        if step.startup:
            return set()
        owned = self._step_generations.get(step.id)
        if owned:
            return set(owned)
        return {step.generation_id} if step.generation_id else set()

    def update(self, step: Step, **fields: Any) -> Step:
        """Patch and republish a running step without completing it."""
        for name, value in fields.items():
            setattr(step, name, value)
        self._publish(step)
        return step

    def note(self, kind: StepKind, title: str, **fields: Any) -> Step:
        """Record an instantaneous step (nothing to wait for)."""
        status = fields.pop("status", StepStatus.DONE)
        return self.close(self.open(kind, title, **fields), status=status)

    def fail(self, message: str) -> Step:
        return self.note(
            StepKind.ERROR, "Execution failed", body=message, status=StepStatus.ERROR
        )

    # -- reasoning ---------------------------------------------------------
    def reasoning_delta(self, delta: str, *, parent_id: Optional[str] = None) -> None:
        """Append a fragment of model reasoning, opening a step on first use."""
        step = self._open_reasoning.get(parent_id)
        if step is None:
            step = self.open(StepKind.REASONING, "Thinking", parent_id=parent_id)
            self._open_reasoning[parent_id] = step
        step.body += delta
        self._emit({"type": "reasoning", "id": step.id, "delta": delta})

    def record_usage(
        self,
        usage: Any,
        *,
        parent_id: Optional[str] = None,
        generation_id: Optional[str] = None,
    ) -> None:
        """Count one model response's tokens: the turn's total, always, and the
        step that response lived in, when it has one to name.

        ``usage`` is the completed response's usage object (or dict).
        ``generation_id`` names the response it belongs to, when the provider
        confirmed it (:meth:`start_generation`). Its tokens are written **once
        per generation** and handed to every step of that generation - the
        thinking step open now, and any row that opens later or claims after
        (:meth:`open`, :meth:`claim_usage`). Reporting the same generation's
        usage again is a no-op, so a replayed or repeated frame never doubles
        a count. With no confirmed generation (``None``) the legacy
        ``parent_id`` bucket applies exactly as before: the tokens go to that
        parent's open reasoning step - thinking streams before the response
        completes - or, when the response opened none, to the step that opens
        next under the same parent: a response's tool calls stream as items
        right after it completes. A response that opens no step at all (the
        final answer) stays in the turn's total, which the ``done`` frame
        carries.
        """
        # ``usage=None`` — провайдер показаний не дал: генерация существует,
        # но это unknown. Нулевой usage — known-zero: генерация закрыта
        # показаниями, а не отсутствием показаний.
        tokens_in = int(field_of(usage, "input_tokens", "prompt_tokens") or 0)
        tokens_out = int(field_of(usage, "output_tokens", "completion_tokens") or 0)
        if usage is None:
            confirmed_unknown = generation_id is not None
            generation_id = generation_id or self._mint_legacy_generation()
            # Legacy-ответ существует как граница: предыдущая генерация больше
            # не текущая, иначе её шаги унаследуют чужой id (как до synthetic id).
            self._generation[parent_id] = generation_id if confirmed_unknown else None
            if generation_id in self._generation_usage:
                return  # replay без usage не понижает уже известную генерацию
            newly_recorded = generation_id not in self._unknown_generations
            self._unknown_generations.add(generation_id)
            self._generations_seen.add(generation_id)
            # Final-chip главного агента движется только новой генерацией:
            # replay None по уже известной или уже записанной unknown
            # генерации сюда не доходит и чип не понижает/не откатывает.
            if parent_id is None and newly_recorded:
                self._last_main_usage = (0, 0, "unknown")
            step = self._open_reasoning.get(parent_id)
            if step is not None:
                if step.generation_id is None:
                    step.generation_id = generation_id
                    self._step_generations.setdefault(step.id, set()).add(generation_id)
                if step.usage_state != "known":
                    step.usage_state = "unknown"
            if not confirmed_unknown:
                # Строки этого ответа, открытые до completed, получают его gid
                # и unknown; строки после completed возьмут pending-запись ниже
                # при open() — тоже unknown, а не «без вызова модели».
                self._settle_generation_rows(generation_id, parent_id=parent_id, legacy=True)
                entry = [generation_id, 0, 0, 0, 0, False, "unknown"]
                held = self._pending_usage.get(parent_id)
                if held and any(not item[5] for item in held):
                    held.append(entry)
                else:
                    self._pending_usage[parent_id] = [entry]
            return
        # Части usage: кэш промпта и рассуждение провайдер сообщает не всегда;
        # отсутствие части — 0 внутри known-генерации, а не unknown целиком.
        in_details = field_of(usage, "input_tokens_details", "prompt_tokens_details")
        out_details = field_of(usage, "output_tokens_details", "completion_tokens_details")
        cached_in = int(
            field_of(in_details, "cached_tokens")
            or field_of(usage, "cached_input_tokens", "cache_read_input_tokens")
            or 0
        )
        reasoning_out = int(field_of(out_details, "reasoning_tokens") or 0)
        tokens_in, tokens_out = max(tokens_in, 0), max(tokens_out, 0)
        cached_in, reasoning_out = max(cached_in, 0), max(reasoning_out, 0)
        # A completed response also says which generation is current: a
        # response that opened without ``response.created`` mints a legacy id
        # instead of clearing it, so its rows never borrow the previous
        # answer's identity and the client can dedupe its shared tokens.
        if generation_id is not None and generation_id in self._generation_usage:
            self._generation[parent_id] = generation_id
            return  # already counted, once, for this generation
        confirmed_generation = generation_id is not None
        generation_id = generation_id or self._mint_legacy_generation()
        self._generations_seen.add(generation_id)
        # Как и в unknown-ветке: legacy-ответ закрывает предыдущую генерацию.
        self._generation[parent_id] = generation_id if confirmed_generation else None
        self._generation_usage[generation_id] = (tokens_in, tokens_out, cached_in, reasoning_out)
        # Final-chip пишется только однажды посчитанной генерацией: replay
        # старой генерации выше уже вышел по dup-проверке и чип не трогает.
        if parent_id is None:
            self._last_main_usage = (tokens_in, tokens_out, "known")
        if parent_id is None and tokens_in > 0:
            # The newest prompt of the main conversation: it supersedes the
            # earlier one instead of adding to it (they overlap).
            self._last_input = tokens_in
        self._tokens_in += tokens_in
        self._tokens_out += tokens_out
        if self._on_usage is not None:
            try:
                self._on_usage(self._tokens_in, self._tokens_out)
            except Exception:  # noqa: BLE001 - accounting must never break a run
                pass
        # Строки, открытые до completed (commentary/message, пишущиеся вызовы),
        # получают показания своей генерации сейчас, а не остаются unknown.
        self._settle_generation_rows(
            generation_id, parent_id=parent_id, legacy=not confirmed_generation
        )
        step = self._open_reasoning.get(parent_id)
        if step is not None:
            if step.generation_id is None or step.generation_id == generation_id:
                step.generation_id = generation_id
                self._step_generations.setdefault(step.id, set()).add(generation_id)
                self._credit_generation(step, generation_id)
            if not confirmed_generation:
                # Reasoning-строка запись уже показала; claimed-запись в bucket
                # отдаст те же shared-токены поздним строкам этого же ответа,
                # пока граница следующего не закроет окно (generation_unknown).
                entry = [
                    generation_id, tokens_in, tokens_out, cached_in, reasoning_out,
                    True, "known",
                ]
                held = self._pending_usage.get(parent_id)
                if held and any(not item[5] for item in held):
                    held.append(entry)
                else:
                    self._pending_usage[parent_id] = [entry]
            return
        # Подтверждённая генерация без открытого reasoning: показания лежат на
        # самой генерации, их возьмут шаги, открывшиеся позже (:meth:`open`).
        # Legacy-ответу без границы нужен ещё и bucket для уже открытых
        # пишущихся строк, у которых generation_id пока None.
        if confirmed_generation:
            # Held on the generation itself: every step that opens for it
            # later takes it in :meth:`open` or :meth:`claim_usage`.
            return
        entry = [
            generation_id, tokens_in, tokens_out, cached_in, reasoning_out, False, "known",
        ]
        held = self._pending_usage.get(parent_id)
        # Записи, которые ещё никто не показал, принадлежат ранним ответам без
        # своих шагов: они остаются в списке рядом с новой. Как только все
        # записи показаны, этот ответ начинает свежий список вместо стека
        # поверх токенов, уже стоящих на строках.
        if held and any(not item[5] for item in held):
            held.append(entry)
        else:
            self._pending_usage[parent_id] = [entry]

    def _settle_generation_rows(
        self, generation_id: str, *, parent_id: Optional[str], legacy: bool
    ) -> None:
        """Кредитовать строки генерации, открытые до того, как её usage пришёл.

        Commentary/message-строка пишется посреди ответа, а показания —
        только в ``response.completed``; без этого шага такая строка навсегда
        остаётся unknown при известном usage генерации. Открытая reasoning-
        строка пропускается: её кредитует собственный путь :meth:`record_usage`.
        Legacy-ответу без границы принадлежат строки из ``_unattributed_rows``.
        """
        reasoning_step = self._open_reasoning.get(parent_id)
        if legacy:
            rows = self._unattributed_rows.pop(parent_id, [])
            for step in rows:
                if step is reasoning_step or step.id not in self._steps:
                    continue
                if step.startup or step.generation_id is not None:
                    continue
                step.generation_id = generation_id
                self._step_generations.setdefault(step.id, set()).add(generation_id)
                if generation_id in self._generation_usage:
                    if self._credit_generation(step, generation_id):
                        self._publish(step)
                else:
                    step.usage_state = "unknown"
                    self._publish(step)
            return
        for step in list(self._steps.values()):
            if step is reasoning_step or step.startup:
                continue
            if step.generation_id != generation_id:
                continue
            if self._credit_generation(step, generation_id):
                self._publish(step)

    def claim_usage(self, step: Step) -> None:
        """*step* opened before its response completed - a call shown while the
        model wrote it - and takes that response's tokens now, as a step
        opening after the response would (:meth:`open`). A step whose
        generation's tokens are already on it takes nothing twice."""
        if step.startup:
            return  # host-вызов: usage неприменим, как и при открытии
        if step.generation_id is not None:
            self._credit_generation(step, step.generation_id)
            return
        # Legacy-строка, открытая до completed без границы: ответ уже завершён
        # и его synthetic gid теперь текущий у родителя — шаг его и забирает.
        current = self._generation.get(step.parent_id)
        if current is not None:
            step.generation_id = current
            if self._credit_generation(step, current):
                return
            if step.usage_state != "known":
                step.usage_state = "unknown"
            return
        pending = self._pending_usage.get(step.parent_id)
        if not pending:
            return
        step.tokens_in += sum(entry[1] for entry in pending)
        step.tokens_out += sum(entry[2] for entry in pending)
        step.cached_in += sum(entry[3] for entry in pending)
        step.reasoning_out += sum(entry[4] for entry in pending)
        step.generation_id = pending[0][0]
        # Смешанный bucket (известная + unknown записи) — частичный итог.
        step.usage_state = (
            "unknown"
            if any(_entry_state(entry) == "unknown" for entry in pending)
            else "known"
        )
        self._step_generations.setdefault(step.id, set()).update(entry[0] for entry in pending)
        for entry in pending:
            entry[5] = True

    def end_reasoning(self, *, parent_id: Optional[str] = None) -> None:
        """Close an agent's live reasoning step, if any: the agent moved on."""
        step = self._open_reasoning.pop(parent_id, None)
        if step is None:
            return
        step.body = step.body.strip()
        if not step.body:
            self._discard(step)
            return
        self.close(step, subtitle=clip(step.body, 120))

    def end_all_reasoning(self) -> None:
        """The turn is over: settle every agent's thinking."""
        for parent_id in list(self._open_reasoning):
            self.end_reasoning(parent_id=parent_id)

    # -- persistence -------------------------------------------------------
    def snapshot(self, *, final: bool = False) -> list[dict[str, Any]]:
        """The turn's timeline, for storing alongside the assistant message.

        ``final`` is the snapshot taken when the turn is over. A step still
        ``running`` can never finish now, so the time it already spent is the
        truth the stored trace must keep - otherwise every reader would guess
        it from wall clocks. Its status stays ``running``: the step did not
        succeed, only its interval is frozen.
        """
        if not final:
            return [step.as_dict() for step in self._steps.values()]
        now = self.elapsed_ms
        stored: list[dict[str, Any]] = []
        for step in self._steps.values():
            if final:
                # Финальный снимок: контейнер мог остаться running (ход прерван) —
                # rollup его поддерева всё равно должен совпасть с живым после close.
                self._stamp_subtree(step)
            record = step.as_dict()
            if step.status is StepStatus.RUNNING:
                record["duration_ms"] = max(now - step.at_ms, 0)
            stored.append(record)
        return stored

    def step_record(self, step_id: str) -> Optional[dict[str, Any]]:
        """One step with everything it holds, or None: what a lazy frame left out."""
        step = self._steps.get(step_id)
        return step.as_dict() if step is not None else None

    # -- internals ---------------------------------------------------------
    def _publish(self, step: Step) -> None:
        # The wire carries the lean step; the recorder keeps the whole one, so
        # the stored trace and the step endpoint can still serve its payloads.
        self._emit({"type": "step", "step": slim_step(step.as_dict())})

    def _discard(self, step: Step) -> None:
        self._steps.pop(step.id, None)
        self._generation_credited.discard(step.id)
        self._step_generations.pop(step.id, None)
        self._emit({"type": "step_removed", "id": step.id})




_LEGACY_KINDS = {
    "thinking": StepKind.REASONING,
    "tool_call": StepKind.TOOL,
    "tool_output": StepKind.TOOL,
    "handoff": StepKind.HANDOFF,
    "handoff_requested": StepKind.HANDOFF,
    "mcp": StepKind.MCP,
}


def normalize_steps(events: Iterable[Any]) -> list[dict[str, Any]]:
    """Read a stored trace, upgrading the pre-``Step`` flat event format.

    Conversations saved by earlier builds hold ``{title, subtitle, details,
    status}`` dicts. Rendering them as steps keeps old chats readable instead of
    silently dropping their history.
    """
    known_status = {status.value for status in StepStatus}
    steps: list[dict[str, Any]] = []
    for index, event in enumerate(events or []):
        if not isinstance(event, dict):
            continue
        if {"id", "kind", "at_ms"} <= event.keys():
            # A set-up call saved before the ``startup`` mark names itself
            # only by the observer's fixed subtitle; that exact subtitle on
            # a tool row is the old explicit mark. It never was the model's
            # call, so it keeps no generation either.
            if not event.get("startup") and event.get("kind") == StepKind.TOOL.value \
                    and event.get("subtitle") == "set-up step":
                event = {**event, "startup": True, "generation_id": None}
            steps.append(event)
            continue
        legacy_kind = str(event.get("kind") or "")
        at_ms = event.get("ts")
        steps.append(
            Step(
                id=f"legacy-{index}",
                kind=_LEGACY_KINDS.get(legacy_kind, StepKind.PREPARE),
                title=str(event.get("title") or legacy_kind or "Step"),
                status=(
                    StepStatus(event["status"])
                    if event.get("status") in known_status
                    else StepStatus.DONE
                ),
                subtitle=str(event.get("subtitle") or ""),
                body=str(event.get("details") or ""),
                at_ms=at_ms if isinstance(at_ms, int) else 0,
            ).as_dict()
        )
    return steps
