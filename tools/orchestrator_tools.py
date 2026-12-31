"""
Orchestrator tools: meta-tools that can spawn dynamic agents and run reviewed/committee workflows.

These tools are intentionally conservative: they require being executed inside Grid,
where `context.context.factory` (see `core.agent_factory.GridRunContext`) provides access
to the current `AgentFactory` instance.

"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple, Union

from agents import RunContextWrapper, function_tool

from core.factory.turns import new_run_id, settle_task_bindings
from core.fallback_model import ModelOverride, TieredModelOverride
from core.instruction_snapshot import refreshed_snapshot_of_context
from core.model_access import tally_spend
from core.pricing import MICRO
from core.run_stream import STOPPED_ERROR, RunOutcome
from core.system_access import is_cross_system_tool

logger = logging.getLogger(__name__)
verbose_logger = logging.getLogger("grid.verbose")



@dataclass
class _ReviewDecision:
    decision: str  # "approve" | "revise"
    feedback: str = ""


@dataclass
class _Vote:
    vote: str  # "accept" | "reject"
    reason: str = ""


def _get_factory_from_context(ctx: RunContextWrapper) -> Any:
    raw = getattr(ctx, "context", None)
    return getattr(raw, "factory", None)


def _extract_text(output: Any) -> str:
    if isinstance(output, str):
        return output
    if output is None:
        return ""
    # Best effort
    return str(output)


def _parse_json_from_text(text: str) -> Optional[Dict[str, Any]]:
    """Best-effort JSON parse: expects a JSON object, optionally wrapped in code fences."""
    if not text:
        return None
    stripped = text.strip()
    if stripped.startswith("```"):
        # Remove first fence line and the last fence if present
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[0].startswith("```"):
            stripped = "\n".join(lines[1:-1]).strip()
    # Try direct
    try:
        val = json.loads(stripped)
        return val if isinstance(val, dict) else None
    except Exception:
        return None


def _claimed_note(run_context: Any) -> str:
    """What a failed preparation claimed, as a sentence the caller can act on."""
    views = _task_binding_views(getattr(run_context, "task_bindings", None))
    if not views:
        return ""
    described = ", ".join(f"{view['bead_id']}={view['state']}" for view in views)
    return f" The tracker tasks its preparation claimed are recorded as: {described}."


def _task_binding_views(bindings: Any) -> List[Dict[str, Any]]:
    """The task bindings of an executor run, as the caller and the UI read them.

    The facts come from the lifecycle journal, not from the executor's answer:
    its state (``completed`` only after its own confirmed close, otherwise
    ``interrupted``/``needs_review``), the outcome that left it there and the
    run that owns it. A journal that cannot be read omits the entry rather
    than inventing one.
    """
    from core import tracker_lifecycle

    views: List[Dict[str, Any]] = []
    for entry in bindings or []:
        if not isinstance(entry, dict) or not entry.get("directory") or not entry.get("bead_id"):
            continue
        try:
            view = tracker_lifecycle.lookup(entry["directory"], entry["bead_id"])
        except Exception:  # noqa: BLE001 - a report may not invent a binding
            view = None
        if view:
            views.append(
                {
                    key: view[key]
                    for key in (
                        "bead_id", "state", "outcome", "owner_run_id", "detail",
                        "finished_at", "lease_expires_at", "takeover_from",
                    )
                }
            )
    return views


def _coerce_optional_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, str):
        v = val.strip()
        if v == "" or v.lower() in ("none", "null"):
            return None
        return v
    if isinstance(val, (int, float, bool)):
        return str(val)
    return None


_CONTEXT_ID_VALID = re.compile(r"^ctx-[0-9a-f]{8,}$", re.IGNORECASE)
_CONTEXT_ID_SEARCH = re.compile(r"ctx-[0-9a-f]{8,}", re.IGNORECASE)


def _sanitize_context_id(val: Any) -> Optional[str]:
    """
    Normalize context_id for orchestrate: accept only ctx-<hex> tokens.
    Strips wrappers like 'Context ID: ctx-…' and rejects arbitrary garbage.
    """
    raw = _coerce_optional_str(val)
    if not raw:
        return None
    if _CONTEXT_ID_VALID.match(raw):
        return raw.lower()
    match = _CONTEXT_ID_SEARCH.search(raw)
    if match:
        cleaned = match.group(0).lower()
        if _CONTEXT_ID_VALID.match(cleaned):
            return cleaned
    logger.debug("orchestrate: ignored invalid context_id: %r", raw[:120])
    return None


def _coerce_tool_list(val: Any) -> Optional[List[str]]:
    """
    Accept:
    - list[str]
    - JSON string like '["filesystem","git"]'
    - comma-separated string like 'filesystem,git'
    """
    if val is None:
        return None
    if isinstance(val, list):
        out: List[str] = []
        for item in val:
            if item is None:
                continue
            s = str(item).strip()
            if s:
                out.append(s)
        return out or None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        # JSON list string
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    return _coerce_tool_list(parsed)
            except Exception:
                pass
        # CSV fallback
        parts = [p.strip() for p in s.split(",")]
        parts = [p for p in parts if p]
        return parts or None
    # Fallback: stringified single value
    return [str(val).strip()] if str(val).strip() else None


async def _review_once(factory: Any, *, model_key: str, draft: str, goal: str) -> _ReviewDecision:
    reviewer_instructions = (
        "You are a reviewer. You will be given a goal and a draft solution.\n"
        "You need to find errors/gaps/risks and decide: approve or revise.\n"
        "Return strict JSON: {\"decision\":\"approve|revise\",\"feedback\":\"...\"}.\n"
        "If approve — feedback can be empty."
    )
    reviewer = await factory.create_dynamic_agent(
        name=f"reviewer-{uuid.uuid4().hex[:6]}",
        instructions=reviewer_instructions,
        model_key=model_key,
        tool_names=[],
    )
    prompt = f"GOAL:\n{goal}\n\nDRAFT:\n{draft}\n"
    out = await factory.run_agent_object_simple(reviewer, prompt)
    parsed = _parse_json_from_text(_extract_text(out)) or {}
    decision = str(parsed.get("decision", "")).strip().lower()
    feedback = str(parsed.get("feedback", "")).strip()
    if decision not in ("approve", "revise"):
        # Fail-safe: ask for revision
        return _ReviewDecision(decision="revise", feedback="Reviewer returned invalid format; revision required.")
    return _ReviewDecision(decision=decision, feedback=feedback)


async def _committee_vote(factory: Any, *, model_key: str, goal: str, draft: str, n: int) -> Tuple[bool, List[_Vote]]:
    judges: List[_Vote] = []
    for _ in range(max(1, n)):
        judge_instructions = (
            "You are a judge. You will be given a goal and a solution.\n"
            "Evaluate whether it is good enough for acceptance.\n"
            "Return strict JSON: {\"vote\":\"accept|reject\",\"reason\":\"...\"}."
        )
        judge = await factory.create_dynamic_agent(
            name=f"judge-{uuid.uuid4().hex[:6]}",
            instructions=judge_instructions,
            model_key=model_key,
            tool_names=[],
        )
        prompt = f"GOAL:\n{goal}\n\nSOLUTION:\n{draft}\n"
        out = await factory.run_agent_object_simple(judge, prompt)
        parsed = _parse_json_from_text(_extract_text(out)) or {}
        vote = str(parsed.get("vote", "")).strip().lower()
        reason = str(parsed.get("reason", "")).strip()
        if vote not in ("accept", "reject"):
            vote = "reject"
            reason = reason or "Invalid vote format."
        judges.append(_Vote(vote=vote, reason=reason))

    accept_count = sum(1 for j in judges if j.vote == "accept")
    reject_count = len(judges) - accept_count
    return accept_count > reject_count, judges


def _orchestrate_config(factory: Any) -> Any:
    try:
        return factory.config.get_tool("orchestrate")
    except Exception:
        return None


def _configured_models(factory: Any, tier: Optional[str] = None) -> List[str]:
    """The executor's model keys: the named tier's, else the tool's ``models``.

    ValueError for a tier the config does not define: the caller chose it from
    the tool's description, so it learns which ones there are.
    """
    tool = _orchestrate_config(factory)
    if tier:
        tiers = getattr(tool, "tiers", None)
        tiers = tiers if isinstance(tiers, dict) else {}
        if tier not in tiers:
            known = ", ".join(sorted(tiers)) or "none - omit tier"
            raise ValueError(f"unknown tier '{tier}'; this system's tiers: {known}")
        models = tiers[tier]
    else:
        models = getattr(tool, "models", None)
    if not isinstance(models, (str, list)):
        return []
    return _coerce_tool_list(models) or []


def _models_explicitly_set(factory: Any, tier: Optional[str] = None) -> bool:
    """Задана ли цепочка инструмента явно (даже пустая), а не «по умолчанию».

    ``models=None`` (или отсутствие инструмента) — легаси-контракт «модель
    дефолтного агента». Пустой список — явное назначение (например,
    активный профиль отфильтровал назначенную цепочку в ноль): откатываться
    на чужую legacy-модель нельзя.
    """
    tool = _orchestrate_config(factory)
    if tool is None:
        return False
    if tier:
        tiers = getattr(tool, "tiers", None)
        return isinstance(tiers, dict) and tier in tiers
    return getattr(tool, "models", None) is not None


def _chosen_models(factory: Any, model: str, model_keys: List[str]) -> List[str]:
    """*model* first, then the rest of *model_keys*: a choice the system offers.

    Only with ``tools.orchestrate.model_choice``, and only among the system's
    executor models - ``models`` and the tiers. ValueError otherwise, naming
    what there is to choose from.
    """
    tool = _orchestrate_config(factory)
    if not getattr(tool, "model_choice", False):
        raise ValueError("this system offers no choice of model; pick a tier")
    tiers = getattr(tool, "tiers", None) or {}
    offered = list(dict.fromkeys(
        [*(_coerce_tool_list(getattr(tool, "models", None)) or []), *(key for tier in tiers.values() for key in tier)]
    ))
    if model not in offered:
        raise ValueError(f"model '{model}' is not one of this system's executor models: {', '.join(offered)}")
    return [model, *(key for key in model_keys if key != model)]


#: Уровни усилия, которые понимает снимок настроек чата (тот же набор, что
#: ``web_chat.model_preference.EFFORTS``; tools не импортирует web_chat).
_OVERRIDE_EFFORTS = ("none", "low", "medium", "high", "xhigh")


def _raw_tier_override(raw_ctx: Any, tier: Optional[str]) -> Tuple[bool, Optional[ModelOverride]]:
    """(нашлась запись, override) по сырым ``tiers`` снимка tool_settings хода.

    Запись ``{}`` (или None) — явный Auto: ``(True, None)``. Имени tier в
    карте нет — ``(False, None)``, решает вызывающий (наследуется flat).
    Битый вид записи — строгий отказ этого tier, как у resolved-override:
    модель и усилие берутся как есть, вариантные ключи каталога здесь не
    разрешаются (это работа session при сборке снимка хода).
    """
    tool_overrides = getattr(raw_ctx, "tool_overrides", None)
    orch = tool_overrides.get("orchestrate") if isinstance(tool_overrides, dict) else None
    tiers = orch.get("tiers") if isinstance(orch, dict) else None
    if not isinstance(tiers, dict):
        return (False, None)
    if not tiers:
        # Явный пустой tiers={} целиком — Auto для всех tier, он сильнее flat.
        return (True, None)
    if (tier or "") not in tiers:
        return (False, None)
    entry = tiers.get(tier or "")
    if entry is None or entry == {}:
        return (True, None)
    key = entry.get("model_key") if isinstance(entry, dict) else None
    effort = entry.get("effort") if isinstance(entry, dict) else None
    where = f"tiers[{tier or ''!r}]"
    if not isinstance(entry, dict) or set(entry) - {"model_key", "effort"}:
        return (True, ModelOverride(key=key if isinstance(key, str) else "",
                                     refused_reason=f"tool setting {where} must be an object with model_key/effort"))
    if not isinstance(key, str) or not key.strip():
        return (True, ModelOverride(key="", refused_reason=f"tool setting {where} has no model_key"))
    if effort is not None and not (isinstance(effort, str) and effort.strip().lower() in _OVERRIDE_EFFORTS):
        return (True, ModelOverride(key=key, effort=effort if isinstance(effort, str) else None,
                                     refused_reason=f"tool setting {where}: unknown effort {effort!r}"))
    return (True, ModelOverride(key=key.strip(),
                                 effort=effort.strip().lower() if isinstance(effort, str) else None))


def _effective_tier_override(raw_ctx: Any, tier: Optional[str]) -> Optional[ModelOverride]:
    """Override исполнителя для эффективного tier именно этого вызова.

    Источник по приоритету: resolved-объект снимка хода
    (``TieredModelOverride`` — выбор по tier, отсутствие записи наследует
    его flat; плоский ``ModelOverride`` — прежнее поведение для любого
    tier), иначе сырые ``tiers`` из снимка tool_settings. None означает
    Auto для этого tier: цепочка tier/per-call model и её fallback не
    трогаются.
    """
    override = getattr(raw_ctx, "orchestrate_model_override", None)
    if isinstance(override, TieredModelOverride):
        return override.for_tier(tier)
    found, raw_override = _raw_tier_override(raw_ctx, tier)
    if found:
        return raw_override
    if isinstance(override, ModelOverride):
        return override
    return None


#: tools.orchestrate.min_timeout_seconds when the config does not say.
DEFAULT_MIN_TIMEOUT = 600
#: tools.orchestrate.resume_compact_tokens when the config does not say.
DEFAULT_RESUME_COMPACT_TOKENS = 50000


def _setting(tool: Any, name: str, default: Optional[int]) -> Optional[int]:
    value = getattr(tool, name, default)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default


def _executor_timeout(factory: Any, requested: Optional[int]) -> Optional[int]:
    """The executor's time: the caller's request, raised to the system's least
    (``min_timeout_seconds``) and held to its most (``max_timeout_seconds``,
    else settings.agent_timeout; 0 is no limit). None - the caller asked for
    nothing - leaves settings.agent_timeout to the run."""
    if not isinstance(requested, int) or isinstance(requested, bool) or requested < 1:
        return None
    tool = _orchestrate_config(factory)
    ceiling = _setting(tool, "max_timeout_seconds", None)
    if ceiling is None:
        ceiling = factory.config.get_agent_timeout()
    seconds = max(requested, _setting(tool, "min_timeout_seconds", DEFAULT_MIN_TIMEOUT) or 0)
    return min(seconds, ceiling) if isinstance(ceiling, int) and ceiling > 0 else seconds


# -- executors a conversation can continue -----------------------------------
# Every executor gets a context id of its own; its session (what it did, step
# by step) is keyed by it. Passing that id back to orchestrate continues the
# same agent: same role, tools and models unless the call gives new ones. How
# each was made is kept in the conversation's metadata, so the id works after
# a restart as the session does; runs outside any conversation keep it here.

_EXECUTORS_KEY = "orchestrate_executors"
_EXECUTORS_KEPT = 40
#: Executors named in a result's ``reusable`` list: enough to pick one, not a book dump.
_REUSABLE_SHOWN = 5
_LOOSE_EXECUTORS: Dict[str, Dict[str, Dict[str, Any]]] = {}
_LOOSE_KEPT = 200


def _executor_name(handle: str) -> str:
    return f"executor-{handle[4:]}"


def _in_conversation(factory: Any, chat_id: str) -> bool:
    manager = getattr(factory, "context_manager", None)
    try:
        return manager is not None and manager.has_context(chat_id) is True
    except Exception:
        return False


def _executor_book(factory: Any, chat_id: str) -> Dict[str, Dict[str, Any]]:
    """The executors of conversation *chat_id*: context id -> how it was made."""
    if _in_conversation(factory, chat_id):
        try:
            stored = factory.context_manager.get_metadata(_EXECUTORS_KEY, context_id=chat_id)
        except Exception:
            logger.debug("orchestrate: the executors of %s are unreadable", chat_id, exc_info=True)
            stored = None
        return dict(stored) if isinstance(stored, dict) else {}
    return dict(_LOOSE_EXECUTORS.get(chat_id, {}))


def _keep_executor(factory: Any, chat_id: str, handle: str, record: Dict[str, Any]) -> None:
    book = _executor_book(factory, chat_id)
    book.pop(handle, None)
    book[handle] = record
    while len(book) > _EXECUTORS_KEPT:
        book.pop(next(iter(book)))
    if _in_conversation(factory, chat_id):
        try:
            factory.context_manager.set_metadata(_EXECUTORS_KEY, book, context_id=chat_id)
            return
        except Exception:
            logger.warning("orchestrate: could not record executor %s of %s", handle, chat_id, exc_info=True)
    _LOOSE_EXECUTORS.pop(chat_id, None)
    _LOOSE_EXECUTORS[chat_id] = book
    while len(_LOOSE_EXECUTORS) > _LOOSE_KEPT:
        _LOOSE_EXECUTORS.pop(next(iter(_LOOSE_EXECUTORS)))


def _task_label(task: str) -> str:
    """A short label of a task, for the list of executors a caller may continue."""
    label = " ".join(str(task or "").split())
    return label[:80] + ("…" if len(label) > 80 else "")


#: The shape of a tracker id a task names: ``prj-…`` or ``bd-…``. A sub-agent
#: named after the task it works on is a desk a person can find on the map.
_BEAD_ID = re.compile(r"\b(?:prj|bd)-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")

#: How long a sub-agent's own name may be; the public step title cuts it too.
EXECUTOR_TITLE_LIMIT = 100


def _executor_bead_id(*sources: Any) -> Optional[str]:
    """The tracker id this call names in its task or its ``init_tools``, if any.

    Both places are searched: a coordinator that starts an executor for a
    tracked task has usually read that task first, and the id it read lands in
    ``init_tools`` even when the task text does not repeat it. The first id
    found wins - a run works on one task, and naming two would be a guess.
    """
    for source in sources:
        if isinstance(source, (list, tuple, dict)):
            try:
                source = json.dumps(source, ensure_ascii=False, default=str)
            except Exception:  # noqa: BLE001 - an argument that cannot be printed names no id
                continue
        if not isinstance(source, str):
            continue
        match = _BEAD_ID.search(source)
        if match:
            return match.group(0)
    return None


def _executor_title(handle: str, task: str, init_tools: Any, tier: Optional[str]) -> str:
    """How this sub-agent is named in the caller's trace and on the office map.

    A person looking at the map sees who works on what: the tracked task the
    call names (``Executor · prj-…``), else the first words of its task, never
    a bare role. The handle keeps a nameless call tied to the executor a later
    call continues.
    """
    subject = _executor_bead_id(init_tools, task) or _task_label(task)
    title = f"Executor · {subject}" if subject else f"Executor · {handle}"
    if tier:
        title = f"{title} [{tier}]"
    return title[:EXECUTOR_TITLE_LIMIT]


async def _executor_alive(factory: Any, chat_id: str, handle: str) -> bool:
    """Whether the executor's history is still there, so continuing it resumes it."""
    try:
        session = factory._get_agent_session(_executor_name(handle), chat_id)
        # One item is enough to know the history is there, however long it is.
        items = session.get_items(limit=1)
        if inspect.isawaitable(items):
            items = await items
        return bool(items)
    except Exception:
        # The book says this executor was made here; unreadable history is no proof it is gone.
        logger.debug("orchestrate: cannot check executor %s of %s", handle, chat_id, exc_info=True)
        return True


async def _reusable_executors(factory: Any, chat_id: str, handle: str) -> List[Dict[str, Any]]:
    """Executors of this conversation a follow-up could continue, newest first.

    Completed ones are included: a finished executor still holds what it did, and
    continuing it is cheaper than a new agent learning the same ground again. The
    current executor is left out - the caller already has its report.
    """
    book = _executor_book(factory, chat_id)
    shown: List[Dict[str, Any]] = []
    for other, record in reversed(list(book.items())):
        if other == handle or not isinstance(record, dict):
            continue
        entry: Dict[str, Any] = {
            "context_id": other,
            "task": record.get("task") or "",
            "status": record.get("status") or "unknown",
            "alive": await _executor_alive(factory, chat_id, other),
        }
        if record.get("label"):
            # The name the trace and the office map show for this executor.
            entry["label"] = record["label"]
        for key in ("tier", "model", "model_key"):
            if record.get(key):
                entry[key] = record[key]
        if record.get("runs"):
            entry["runs"] = record["runs"]
        shown.append(entry)
        if len(shown) >= _REUSABLE_SHOWN:
            break
    return shown


#: Put before the task of a continued executor.
_CONTINUED = (
    "[You are continuing your earlier work on this assignment: your previous "
    "steps and their results are above{summarized}. Do not repeat what is done.]\n\n"
)


def _is_model(factory: Any, key: str) -> bool:
    try:
        factory.config.get_model(key)
        return True
    except Exception:
        return False


@function_tool
async def orchestrate(
    context: RunContextWrapper,
    task: str,
    agent_system_prompt: Optional[str] = None,
    executor_tools: Optional[Union[List[str], str]] = None,
    context_id: Optional[str] = None,
    init_tools: Optional[str] = None,
    system_skills: Optional[Union[List[str], str]] = None,
    tier: Optional[str] = None,
    model: Optional[str] = None,
    timeout_seconds: Optional[int] = None,
) -> str:
    """Hand a subtask to an agent and get back its report.

    The agent works in its own context: the searching, reading and trial runs
    it does stay out of yours, and you receive only its answer, with status
    (completed, timeout, max_turns, error), seconds, model calls, tokens and
    cost when known, and its context_id. Several orchestrate calls inside
    ``parallel`` run at the same time.

    Reuse an executor for related work. Every result lists ``reusable``: the
    other executors of this conversation, completed ones included, with their
    context_id, task label and whether their history is still there. For a
    related subtask in the same area, continue one of them by its context_id
    instead of starting a new agent: it already has the ground it covered. A
    new agent is for a new area. Independent subtasks are still run in
    parallel, as now; reuse is for the sequential follow-ups of one area.

    Args:
        task: What the agent should do and what to report back. When continuing an
            agent, what it should do next, e.g. "Finish the remaining steps and report".
        agent_system_prompt: The agent's role and standing rules.
        executor_tools: Keys of your own tools the agent gets, e.g. ["web_search", "web_fetch"].
        context_id: Empty starts a new agent. The context_id from an earlier orchestrate
            result of this conversation continues that agent: it keeps everything it already
            did (a long history is summarized first) and its role, tools and model unless
            you pass new ones. Use it after status timeout or max_turns, and for a related
            subtask in the same area (a completed executor can be continued too), instead of
            starting over.
        init_tools: JSON list of tool calls made before the agent starts; their results go
            into its instructions. Format: '[{"name": "tool_name", "parameters": {...}}]'.
        system_skills: Skill names to load for the agent, as a list or comma-separated.
        tier: A model tier of this system, e.g. "fast" for search and checks; empty for the
            default models.
        model: One executor model by key from the list in your instructions; tried before
            the tier's models.
        timeout_seconds: Time for the agent, within the system's least and most. Past it the
            agent writes a report of what it did, and you can continue it by its context_id.

    Only the summary and Args above reach the model. The executor runs on the
    first available model of the chosen one, the tier or the tool's
    ``models``, moving to the next when a request fails; without ``models``,
    on the default agent's model. Turns are bounded by settings.max_turns,
    which the agent is never told. The caller's own deadline is paused while
    the executor works (core.deadlines): the executor's time is its own.
    orchestrate calls of one conversation run one after another as steps of
    its serial pipeline (core.tracing.pipeline_registry); other conversations
    are not held up.
    """
    factory = _get_factory_from_context(context)
    if factory is None:
        return "❌ orchestrate: no access to AgentFactory (expected context.context.factory)."

    # Import pipeline registry (inside function to avoid circular import)
    from core.tracing.pipeline_registry import PipelineRegistry, PipelineStatus
    from core.deadlines import waiting_for_delegate
    from core.devices.hub import holding
    from core.factory.auto_run import PreparationFailed
    from utils.exceptions import AgentError

    registry = PipelineRegistry()
    raw_ctx = getattr(context, "context", None)
    # The conversation is the caller's: an id the model passes names an
    # executor to continue, never another conversation to work in.
    active_context_id = (
        _sanitize_context_id(getattr(raw_ctx, "context_id", None))
        or _sanitize_context_id(factory.get_active_context_id())
    )
    if not active_context_id:
        active_context_id = factory.context_manager.start_new_context()
    ctx_user_id = getattr(raw_ctx, "user_id", None)
    inherited_pipeline_id = _coerce_optional_str(getattr(raw_ctx, "pipeline_id", None))

    pipeline_id = inherited_pipeline_id or await registry.get_or_create_pipeline(
        orchestrator_name="orchestrate",
        context_id=active_context_id,
        user_id=ctx_user_id
    )
    if raw_ctx is not None:
        if getattr(raw_ctx, "context_id", None) is None:
            raw_ctx.context_id = active_context_id
        raw_ctx.pipeline_id = pipeline_id
        raw_ctx.execution_mode = "serial_subtree"

    # A new executor, or the one an earlier result named.
    requested = _sanitize_context_id(context_id)
    previous = _executor_book(factory, active_context_id).get(requested) if requested else None
    notes: List[str] = []
    if requested and previous is None:
        notes.append(
            f"context_id {requested} is not an agent started in this conversation; "
            "a new agent took the task"
        )
    handle = requested if previous is not None else f"ctx-{uuid.uuid4().hex[:8]}"
    previous = previous or {}

    logger.info(
        f"orchestrate: START | task_len={len(task)} | pipeline_id={pipeline_id} | "
        f"executor={handle} | continued={bool(previous)}"
    )
    verbose_logger.debug(
        f"\n{'='*80}\nORCHESTRATE START\n{'='*80}\n"
        f"Task: {task}\n"
        f"Agent system prompt: {agent_system_prompt[:500] if agent_system_prompt else 'None'}\n"
        f"Executor tools: {executor_tools}\n{'='*80}\n"
    )

    # A continued executor keeps how it was made unless this call says otherwise.
    # Явная смена tier — это новое назначение цепочки: старый per-call model
    # из записи исполнителя не переносим, иначе он подавит новую цепочку
    # (или упадёт на проверке offered). Обычный resume без tier сохраняет
    # и tier, и model.
    requested_tier = _coerce_optional_str(tier)
    requested_model = _coerce_optional_str(model)
    previous_tier = _coerce_optional_str(previous.get("tier"))
    if requested_tier is not None and requested_tier != previous_tier:
        tier = requested_tier
        model = requested_model
    else:
        tier = requested_tier or previous_tier
        model = requested_model or _coerce_optional_str(previous.get("model"))

    # The executor's models come from the orchestrate tool config only, in
    # order: the caller's own models are not the executor's, so when none of
    # these is available the step fails instead of moving on to another model.
    try:
        model_keys = _configured_models(factory, tier)
        if model:
            model_keys = _chosen_models(factory, model, model_keys)
    except ValueError as exc:
        return f"❌ orchestrate: {exc}."
    unknown = [key for key in model_keys if not _is_model(factory, key)]
    if unknown:
        # resolve_model_key would quietly put an unknown key on the default agent's model.
        source = f"tier '{tier}'" if tier else "tools.orchestrate.models"
        return (
            f"❌ orchestrate: {source} names models that are not in this "
            f"system's config: {', '.join(unknown)}."
        )
    run_timeout = _executor_timeout(factory, timeout_seconds)
    # Строгий manual-выбор orchestrate из настроек чата (v2) побеждает выбор
    # модели вызовом: исполнитель строится ровно на нём, без fallback-списка.
    # Недоступный в этой системе ключ — отказ шага, а не подмена моделью тира.
    # Выбор снимается в момент вызова по эффективному tier (аргумент вызова
    # либо tier продолженного исполнителя, разрешён выше) — поэтому resume и
    # вложенные вызовы получают свою запись tiers, а явный Auto ({}) для
    # tier оставляет цепочку выше нетронутой, с fallback и per-call model.
    orchestrate_override = _effective_tier_override(raw_ctx, tier)
    orchestrate_effort = None
    if orchestrate_override is not None and getattr(orchestrate_override, "refused_reason", ""):
        return f"❌ orchestrate: {orchestrate_override.refused_reason}"
    if orchestrate_override is not None:
        if not _is_model(factory, orchestrate_override.key):
            return (
                f"❌ orchestrate: the chat's chosen model '{orchestrate_override.key}' "
                "is not in this system's config."
            )
        resolved_model_key = factory.resolve_model_key(orchestrate_override.key)
        fallback_model_keys = []
        orchestrate_effort = orchestrate_override.effort
    elif model_keys:
        resolved_model_key = factory.resolve_model_key(model_keys[0])
        fallback_model_keys = model_keys[1:]
    elif _models_explicitly_set(factory, tier):
        # Явно назначенная пустая цепочка (профиль отфильтровал все модели)
        # не должна молча откатиться к модели дефолтного агента.
        source = f"tier '{tier}'" if tier else "tools.orchestrate.models"
        return (
            f"❌ orchestrate: {source} has no available models in this "
            "system's config; the executor did not start."
        )
    else:
        # Легаси-контракт: models не заданы — модель дефолтного агента.
        resolved_model_key = factory.resolve_model_key(None)
        fallback_model_keys = []
    coerced_executor_tools = _coerce_tool_list(executor_tools) or previous.get("tools")

    # Parse init_tools JSON (optional context-gathering tools)
    parsed_init_tools = None
    if init_tools:
        try:
            parsed = json.loads(init_tools)
            if not isinstance(parsed, list):
                raise ValueError(
                    f"expected a JSON array, got {type(parsed).__name__}"
                )
            parsed_init_tools = parsed
        except Exception as e:
            # Explicit init_tools are required: a list that cannot be read is
            # a preparation that did not happen. The executor does not start
            # without it, and the caller sees why - never a silent start
            # without the context it asked for.
            logger.warning(f"orchestrate: cannot parse init_tools JSON: {e} — value: {init_tools[:200]}")
            return (
                f"❌ orchestrate: the executor did not start: init_tools is not "
                f"a valid JSON list ({type(e).__name__}: {e}). Nothing was run."
            )
    if parsed_init_tools is None:
        # Run again on a continued executor: what they read (its task in the
        # tracker, say) is current, and they belong to its instructions.
        parsed_init_tools = previous.get("init_tools")

    # Динамический исполнитель не является ключевым агентом системы:
    # межсистемные инструменты в его подготовке не запускаем и в запись
    # исполнителя не сохраняем (автозапуск у него и так исключён).
    if parsed_init_tools:
        kept_init_tools = [
            spec
            for spec in parsed_init_tools
            if not (isinstance(spec, dict) and is_cross_system_tool(spec.get("name")))
        ]
        if len(kept_init_tools) != len(parsed_init_tools):
            logger.info(
                "orchestrate: cross-system init_tools excluded from executor %s",
                handle,
            )
        parsed_init_tools = kept_init_tools or None

    # The name this sub-agent goes by: in the caller's trace (the ``agent``
    # step under the orchestrate call) and on the office map, where a desk
    # called just "Executor" tells a person nothing about the work on it.
    executor_title = _executor_title(handle, task, parsed_init_tools, tier)

    # Роль необязательна: новый orchestrate без agent_system_prompt стартует
    # с пустой ролью (секцию проекта всё равно добавит фабрика).
    base_instructions = (
        _coerce_optional_str(agent_system_prompt)
        or _coerce_optional_str(previous.get("instructions"))
        or ""
    )

    coerced_system_skills = _coerce_tool_list(system_skills) or previous.get("skills")

    # The executor acts under the caller's trusted task; the task text here
    # was written by an agent and reaches the policy only as its purpose.
    # Its init_tools run under the same state as the executor itself.
    from core.action_policy import delegated_state

    action_state = delegated_state(
        getattr(raw_ctx, "action_state", None), "orchestrate", task
    )

    # The executor is a run of its own. A task its preparation claims belongs
    # to this executor run id - not to the caller's turn and not to the user,
    # who may run several executors at once - and the run's finally settles it
    # (core.tracker_lifecycle). The same list is handed to the run, so a claim
    # made by init_tools and one made by the executor are settled together.
    executor_run_id = new_run_id("exec")
    # A shallow copy (not dataclasses.replace): the context a tool receives is
    # a GridRunContext in production and a stand-in in tests.
    executor_ctx = copy.copy(raw_ctx)
    executor_ctx.run_id = executor_run_id
    executor_ctx.parent_run_id = getattr(raw_ctx, "run_id", None)
    executor_ctx.task_bindings = []
    # Пин инструкций проекта вызывающего хода — тот же неизменяемый объект;
    # компиляция секции (внутренний исполнитель получает весь активный снимок
    # как корень) случится внутри create_dynamic_agent, книга исполнителей
    # (record) тексты правил не хранит. Broker-дерево здесь же пересекается с
    # актуальной аудиторией хоста фабрики контекста.
    executor_ctx.project_instructions_snapshot = refreshed_snapshot_of_context(raw_ctx)

    # The executor reports into the caller's view (the web trace, not the
    # console) as a block of its own under this orchestrate call. The block
    # is opened before the executor is prepared: its init_tools are the
    # executor's first work and belong inside this block, not beside it.
    # The block title carries what it works on (task words, bead, tier); the
    # badge name is only who it is - an executor is a role, not a task - and
    # the badge colour comes from its handle alone.
    observer = getattr(raw_ctx, "stream_observer", None)
    if hasattr(observer, "nested"):
        observer = observer.nested(
            executor_title,
            call_id=getattr(context, "tool_call_id", None),
            # The executor's handle is its identity: kept when a caller
            # continues it, so its badge colour survives a new title/run.
            author_key=handle,
            author_label="Executor",
            tool_name="orchestrate",
        )
        # init_tools run on the preparation context; give it the same block
        # so their trace rows nest under the executor.
        executor_ctx.stream_observer = observer
    else:
        observer = None

    try:
        executor = await factory.create_dynamic_agent(
            name=_executor_name(handle),
            instructions=base_instructions,
            model_key=resolved_model_key,
            tool_names=coerced_executor_tools,
            init_tools=parsed_init_tools,
            system_skills=coerced_system_skills,
            action_state=action_state,
            fallback_model_keys=fallback_model_keys,
            effort=orchestrate_effort,
            # The executor's init_tools act for the caller's user in its
            # container, under its observer and stop control - not in a blank
            # context of their own - and under the executor's own run identity.
            run_context=executor_ctx,
        )
    except PreparationFailed as failed:
        # Required preparation (read the task, claim it) did not finish: no
        # executor was started, and the caller gets the real reason. A policy
        # refusal arrives here too and is not retried or worked around.
        logger.warning("orchestrate: executor %s did not start: %s", handle, failed)
        if observer is not None:
            observer.finish(error=str(failed))
        settle_task_bindings(
            executor_ctx, "not_started", "the executor did not start after its preparation"
        )
        return f"❌ orchestrate: {failed}. The executor did not start; nothing was run." + _claimed_note(executor_ctx)
    except AgentError as error:
        # The executor could not be built (its model is not available, say):
        # the caller is told instead of receiving an empty report.
        logger.warning("orchestrate: executor %s was not created: %s", handle, error)
        if observer is not None:
            observer.finish(error=str(error))
        settle_task_bindings(
            executor_ctx, "not_started", "the executor was not created"
        )
        return f"❌ orchestrate: the executor did not start: {error}" + _claimed_note(executor_ctx)

    record = {
        # What it is about: the label a later call sees in ``reusable``.
        "task": _task_label(task),
        # How this sub-agent is named where a person looks: the trace's
        # ``agent`` step and the office map's desks.
        "label": executor_title,
        # The tracked task the call named, when it named one.
        "bead_id": _executor_bead_id(parsed_init_tools, task),
        # Its own id: the book's key, repeated here so a reader of this
        # metadata (the office map) needs no second lookup to name it.
        "context_id": handle,
        "instructions": base_instructions,
        "tools": coerced_executor_tools,
        "skills": coerced_system_skills,
        "tier": tier,
        "model": model,
        "init_tools": parsed_init_tools,
        "runs": int(previous.get("runs") or 0) + 1,
        "status": "running",
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    # Kept before it runs: a run the user stops can be continued too.
    _keep_executor(factory, active_context_id, handle, record)

    run_input = task
    compacted = None
    if previous:
        # Its history is in its session, keyed by its name in this conversation;
        # a long one is summarized, so the next steps do not drag all of it along.
        limit = _setting(_orchestrate_config(factory), "resume_compact_tokens", DEFAULT_RESUME_COMPACT_TOKENS)
        if limit:
            try:
                session = factory._get_agent_session(executor.name, active_context_id)
                compacted = await factory.summarize_session(
                    session, resolved_model_key, above_tokens=limit
                )
            except Exception:
                logger.warning("orchestrate: could not summarize executor %s", handle, exc_info=True)
                compacted = None
            if not isinstance(compacted, dict):
                compacted = None
        run_input = _CONTINUED.format(summarized=", summarized" if compacted else "") + task

    run_error: Optional[str] = None
    caller_depth = getattr(raw_ctx, "action_depth", 0)
    action_depth = (caller_depth if isinstance(caller_depth, int) else 0) + 1

    # Execute with emergency shutdown handling
    started = time.monotonic()
    with tally_spend() as tally:
        try:
            async def run_executor() -> Any:
                return await factory.run_agent_object(
                    executor,
                    run_input,
                    context_id=active_context_id,
                    pipeline_id=pipeline_id,
                    stream_observer=observer,
                    action_state=action_state,
                    action_depth=action_depth,
                    user_id=ctx_user_id,
                    run_control=getattr(raw_ctx, "run_control", None),
                    timeout=run_timeout,
                    run_id=executor_run_id,
                    parent_run_id=getattr(raw_ctx, "run_id", None),
                    task_bindings=executor_ctx.task_bindings,
                    orchestrate_model_override=getattr(
                        raw_ctx, "orchestrate_model_override", None
                    ),
                    tool_overrides=getattr(raw_ctx, "tool_overrides", None),
                    project_instructions_snapshot=refreshed_snapshot_of_context(raw_ctx),
                    # Граница дерева вызывающего: без неё контекст исполнителя
                    # теряет межсистемность (перепроверка аудитории и запрет
                    # повторной делегации внутри исполнителя не сработают).
                    system_access_active=bool(
                        getattr(raw_ctx, "system_access_active", False)),
                )

            # The caller's clock stops while its executor works under its own;
            # the devices it uses are its own while it runs (core.devices.hub).
            with waiting_for_delegate(), holding(executor.name, default=active_context_id):
                outcome = await registry.run_serialized_step(
                    pipeline_id=pipeline_id,
                    agent_name=executor.name,
                    step_coro_factory=run_executor,
                    metadata={"model_key": resolved_model_key, "tools": coerced_executor_tools},
                )
        except asyncio.CancelledError:
            run_error = "Cancelled"
            settle_task_bindings(executor_ctx, "cancelled", "the executor was cancelled")
            _keep_executor(factory, active_context_id, handle, {**record, "status": "stopped"})
            # Task was cancelled - check if it was emergency shutdown
            status = await registry.get_pipeline_status(pipeline_id)

            if status.get("status") == PipelineStatus.EMERGENCY_STOPPED.value:
                # Return emergency shutdown information to orchestrator
                result = {
                    "emergency_stopped": True,
                    "emergency_reason": status.get("emergency_reason"),
                    "emergency_severity": status.get("emergency_severity"),
                    "pipeline_id": pipeline_id,
                    "completed_tasks": len(status.get("completed_tasks", [])),
                    "failed_tasks": len(status.get("failed_tasks", {})),
                    "total_tasks": status.get("all_tasks", 0),
                    "task": task,
                    "context_id": handle
                }
                result_json = json.dumps(result, ensure_ascii=False, indent=2)
                logger.warning(f"orchestrate: EMERGENCY STOPPED | pipeline_id={pipeline_id} | reason={status.get('emergency_reason')}")
                verbose_logger.debug(
                    f"\n{'='*80}\nORCHESTRATE EMERGENCY STOPPED\n{'='*80}\n"
                    f"Pipeline ID: {pipeline_id}\n"
                    f"Result:\n{result_json}\n{'='*80}\n"
                )
                return result_json
            # Re-raise if not emergency shutdown
            raise
        except Exception as exec_err:
            run_error = f"Executor failed: {exec_err}"
            settle_task_bindings(executor_ctx, "error", f"the executor failed: {exec_err}")
            logger.error(f"orchestrate: executor failed | error={exec_err}")
            outcome = RunOutcome(f"❌ Executor failed: {exec_err}", STOPPED_ERROR)
        finally:
            if observer is not None and hasattr(observer, "finish"):
                try:
                    observer.finish(error=run_error)
                except Exception:
                    logger.debug("orchestrate: failed to settle the trace", exc_info=True)

    # The model the executor was built on: the first available of the tool's
    # models, not necessarily the first one listed.
    executor_model_key = getattr(executor, "_grid_model_key", None)
    if isinstance(executor_model_key, str) and executor_model_key:
        resolved_model_key = executor_model_key

    status = outcome.stopped or "completed"
    # The tasks this run claimed and how its own close left them: kept beside
    # the executor, so the office map names the work of a desk without a
    # second read of the lifecycle journal.
    task_bindings = _task_binding_views(executor_ctx.task_bindings)
    _keep_executor(
        factory, active_context_id, handle,
        {**record, "status": status, "model_key": resolved_model_key,
         "task_bindings": task_bindings},
    )

    # The tools the executor really had: a name the factory could not resolve
    # (a typo, a tool of an MCP server that did not start) is reported, so the
    # caller does not brief the next agent to use it. The task is not echoed:
    # the caller wrote it, and repeating it only fills the caller's context.
    reported_missing = getattr(executor, "_grid_missing_tools", None)
    missing_tools = list(reported_missing) if isinstance(reported_missing, (list, tuple)) else []
    result = {
        # The executor's own id: passed back as context_id, it continues this agent.
        "context_id": handle,
        "model_key": resolved_model_key,
        "executor_tools": [
            name for name in (coerced_executor_tools or []) if name not in missing_tools
        ],
        "final": _extract_text(outcome.text),
        "pipeline_id": pipeline_id,
        # What the run took, for planning the next ones.
        "status": status,
        "seconds": round(time.monotonic() - started, 1),
        "model_calls": outcome.model_calls,
        "tokens": {"input": outcome.input_tokens, "output": outcome.output_tokens},
    }
    if tier:
        result["tier"] = tier
    if previous:
        result["continued"] = True
    if compacted:
        result["summarized_history"] = compacted
    if run_timeout is not None:
        result["timeout_seconds"] = run_timeout
    if status != "completed":
        result["resume"] = (
            f'orchestrate(context_id="{handle}", task="<what to do next>") continues this agent '
            "where it stopped, with what it already did; do not start the task over."
        )
    reusable = await _reusable_executors(factory, active_context_id, handle)
    if reusable:
        # Not only the stuck ones: a finished executor still knows its ground,
        # and continuing it is cheaper than a new agent learning it again.
        result["reusable"] = reusable
        result["reusable_note"] = (
            "Other executors of this conversation, completed ones included: for a related "
            "subtask in the same area, continue one by its context_id; start a new agent "
            "only for a new area. Independent subtasks still run in parallel."
        )
    if notes:
        result["notes"] = notes
    if tally.calls:
        # Only a metered client sees what calls cost (core.model_access).
        result["cost_usd"] = float(Decimal(tally.micro) / MICRO)
        if tally.subscription_calls:
            result["cost_note"] = (
                f"{tally.subscription_calls} of {tally.calls} calls ran on a subscription: "
                "priced at API rates, not billed"
            )
    if task_bindings:
        # The tasks this executor claimed, with how its run really left them;
        # ``completed`` only when its own close was confirmed by the tracker.
        result["task_bindings"] = task_bindings
        result["task_bindings_note"] = (
            "These tasks are bound to this executor run. A task left "
            "interrupted or needs_review was claimed and not closed: continue "
            "this executor, or claim it in a new run after its lease expires."
        )
    if missing_tools:
        result["missing_tools"] = missing_tools
        result["missing_tools_note"] = (
            "The executor did not have these tools: they are not tool keys of this "
            "system or their server is unavailable. Do not ask agents to use them."
        )
    result_json = json.dumps(result, ensure_ascii=False, indent=2)
    logger.info(
        f"orchestrate: COMPLETE  | model={resolved_model_key} | status={status} | "
        f"executor={handle} | output_len={len(result.get('final', ''))}"
    )
    verbose_logger.debug(
        f"\n{'='*80}\nORCHESTRATE COMPLETE\n{'='*80}\n"
        f"Model: {resolved_model_key}\n"
        f"Result (first 3000 chars):\n{result_json[:3000]}\n{'='*80}\n"
    )
    return result_json


ORCHESTRATOR_TOOLS = {
    "orchestrate": orchestrate,
}


# Where these tools act (utils.tool_isolation): it starts agents, whose own tools are confined in turn
from utils.tool_isolation import WORKSPACE as _WORKSPACE  # noqa: E402

TOOL_ISOLATION = {
    "orchestrate": _WORKSPACE,
}

# What these tools do (utils.tool_effects): the agents it starts are judged call by call
from utils import tool_effects as _effects  # noqa: E402

TOOL_EFFECTS = {
    "orchestrate": _effects.DELEGATE,
}
