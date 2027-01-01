"""A turn of a conversation: its runs, retries, stops, resumption and compaction.

One request and its answer (run_agent, continue_agent): the request is
stored, the agent runs with retries on passing failures, a graceful Stop or a
failure leaves an interruption the next turn resumes, messages sent meanwhile
are steered in, the session is compacted when it outgrows the window, and a
conversation can fork before an edited message.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import inspect
import logging
import time
import uuid
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from agents import Agent, RunConfig, RunHooks, RunItemStreamEvent, SQLiteSession
from agents.exceptions import (
    MaxTurnsExceeded,
    ModelBehaviorError,
    UserError as AgentsUserError,
)
from agents.run import CallModelData, ModelInputData

from core.action_policy import ActionRunState
from core.agent_input import AgentInput, context_content, parse_agent_input
from core.compact import is_prompt_too_long_error
from core.conversation.context import strip_service_context_footer
from core.conversation.context_budget import OVERFLOW_RETRY_NOTE, context_budget_filter, request_tokens
from core.deadlines import Deadline
from core.factory.failures import (
    is_retriable,
    retry_backoff_seconds,
    writes_tool_calls_as_text,
)
from core.managers.session_manager import SessionMark, fast, session_mark
from core.factory.journal import safe_preview
from core.factory.run_context import (
    GridRunContext,
    RunProgress,
    TurnStopped,
    get_runner,
    runner_max_turns,
    with_images,
)
from core.models.generated_images import ImageCollector, collecting, generated_so_far
from core.models.image_window import limit_images
from core.interruption import (
    CONTINUATION_TYPE,
    CONTINUE_TEXT,
    Interruption,
    RunControl,
    StopReason,
    cancel_detail,
    cancel_reason,
    completed_names,
)
from core.conversation.instruction_snapshot import (
    ProjectInstructionsSnapshot,
    coerce_snapshot,
    record_instruction_delivery,
    refreshed_snapshot_of_context,
    replace_snapshot_section,
    snapshot_of_context,
    system_key_of_context,
    system_key_of_factory,
)
from core.run_stream import (
    STOPPED_ERROR,
    STOPPED_MAX_TURNS,
    STOPPED_TIMEOUT,
    RunOutcome,
    append_action_reasoning,
    interrupted_run_report,
    last_message_text,
    run_output_text,
    run_usage,
    tool_event_info,
)
from core.steering import Steering, SteerMessage
from schemas import AgentExecution
from utils.exceptions import AgentError, ContextError
from utils.logger import Logger
from utils.path_utils import reset_current_factory, set_current_factory
from core.credentials import CredentialError, credential_error_in
from core.revisions import ContextCompatibilityError, admit_turn

logger = logging.getLogger("grid.agent_factory")

# Сентинел «снимок на этот ход ещё не брали»: явный None у повторного хода
# означает «снимок уже был, и его нет» — заново у хоста не спрашиваем.
_SNAPSHOT_NOT_TAKEN = object()

# Messages of other agents an agent is shown when it takes the conversation back.
_MISSED_MESSAGE_CHARS = 6000
_MISSED_EXCHANGE_CHARS = 16000

# Sent to a dynamic agent whose model stopped without an answer after its tool
# calls: its session holds what it did.
_MISSING_FINAL_ANSWER = (
    "Your previous response ended without a final answer. Use the saved tool "
    "results; do not repeat completed actions. Finish the remaining work and "
    "write a concrete final report."
)

# Sent, with tools off, to a dynamic agent that used up its turns: the caller
# gets its report rather than its last half-sentence.
_TURN_LIMIT_REPORT = (
    "You have used up your turn limit: no more tool calls. Write your report "
    "now from the saved tool results: what you did, what you found (with the "
    "sources and paths it rests on), and what is left undone."
)

# The same for an agent whose time ran out: the work it did stays in its
# session, and the caller can continue it there.
TIMEOUT_REPORT = (
    "Your time for this task is up: no more tool calls. Write your report now "
    "from the saved tool results: what you did, what you found (with the "
    "sources and paths it rests on), what is left undone, and the next step "
    "you would take."
)


def new_run_id(prefix: str) -> str:
    """A run's own identity, the owner of the tracker claims it makes.

    Short, printable and unique per run: two runs of one user must be two
    owners in the task journal (core.tracker_lifecycle), never one shared name.
    """
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def outcome_for_stop(reason: StopReason) -> str:
    """How the runtime ended a run, as the task journal records it."""
    if reason == StopReason.TIMEOUT:
        return "timeout"
    if reason == StopReason.MAX_TURNS:
        return "attempt_limit"
    if reason in (StopReason.USER_STOP, StopReason.CRASH):
        return "cancelled"
    return "error"


def _ending_detail(outcome: str) -> str:
    """One line for the task journal: how the run ended, without guessing."""
    if outcome == "completed":
        return "the run finished; its executor did not close the task"
    return f"the run ended ({outcome}) before the executor closed the task"


def settle_task_bindings(run_ctx: Any, outcome: str, detail: str = "") -> None:
    """Leave every task this run claimed with how the run actually ended.

    Called in a run's ``finally`` - the one place every ending passes through
    (an answer, a timeout, the turn limit, a cancellation, an error). It never
    raises and never consults the model's last message: a claimed task is only
    ``completed`` when the executor's own close was confirmed, otherwise the
    journal says ``interrupted`` or ``needs_review`` (see core.tracker_lifecycle).
    """
    if run_ctx is None:
        return
    try:
        from core.tracker import lifecycle as tracker_lifecycle

        written = tracker_lifecycle.settle_run(run_ctx, outcome=outcome, detail=detail)
    except Exception:  # noqa: BLE001 - a run that is already ending must not fail harder
        logger.warning("could not record the tracker tasks this run held", exc_info=True)
        return
    if written:
        logger.info(
            "task bindings of run %s settled as %s: %s",
            getattr(run_ctx, "run_id", None),
            outcome,
            ", ".join(f"{entry['bead_id']}={entry['state']}" for entry in written),
        )


def start_lease_keeper(run_ctx: Any) -> Optional[Any]:
    """Start the run's background lease heartbeat, or None if it cannot.

    The runtime owns its stop: every run path calls ``keeper.stop()`` in its
    ``finally`` before settling bindings, so a normal end leaves no thread
    behind, and a hard kill leaves no refresh (the lease then runs out -
    see core.tracker_lifecycle.LeaseKeeper). A run without an identity has
    nothing to keep alive.
    """
    if run_ctx is None or not getattr(run_ctx, "run_id", None):
        return None
    try:
        from core.tracker import lifecycle as tracker_lifecycle

        return tracker_lifecycle.LeaseKeeper(run_ctx).start()
    except Exception:  # noqa: BLE001 - a heartbeat is not the run
        logger.warning("could not start the task lease heartbeat", exc_info=True)
        return None


def limit_report_seconds(timeout: float) -> float:
    """Seconds an agent its time limit stopped gets to write that report: a
    tenth of the limit, from half a minute to two."""
    return max(30.0, min(120.0, timeout / 10))


# Sent after an answer that wrote tool calls as text instead of calling tools.
TOOL_CALL_CORRECTION = """Your last answer wrote tool calls as text, for example:
<tool_call><function=function_name><parameter=parameter_name>value</parameter></function></tool_call>

Text like that runs nothing. Call the tools themselves, then answer.
Repeat the last step that way."""

# A provider's stream showed tool calls its final response did not contain, so
# none of them ran. A rerun of the same request would lose them again.
LOST_TOOL_CALLS = (
    "the provider's stream showed tool calls that its final response did not contain; "
    "none of them ran"
)

def last_output_tokens(result: Any) -> int:
    """Output tokens of the run's last model response; 0 when unknown."""
    responses = getattr(result, "raw_responses", None) or []
    usage = getattr(responses[-1], "usage", None) if responses else None
    return int(getattr(usage, "output_tokens", 0) or 0)


# A run that ended without an answer; rerun once (TurnRunner._run_attempt).
NO_REPORT = "Model returned no final written report"
# The same, when the last response filled the model's max_tokens: it spent its
# answer budget thinking. The detail names the limit, so it starts like this.
ANSWER_CUT_OFF = "the model spent its whole answer budget"


class _AttemptTools(RunHooks):
    """Track calls that could have effects even if the SDK never saved them."""

    def __init__(self, previous: SessionMark) -> None:
        self.previous = previous
        self.started: set[Optional[str]] = set()

    async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
        self.started.add(getattr(context, "tool_call_id", None))

    def kwargs(self, run: Callable) -> dict:
        # The SDK accepts hooks; lightweight runner adapters can expose only
        # the original run arguments. Don't probe by re-running on TypeError.
        try:
            parameters = inspect.signature(run).parameters
        except (TypeError, ValueError):
            return {"hooks": self}
        if "hooks" in parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            return {"hooks": self}
        return {}

    def uncertain(self, mark: SessionMark) -> bool:
        """Whether a tool that may have acted has no saved result yet.

        The results this attempt saved are the ones the mark gained over the
        previous one; a mark taken with the cursor API knows them without the
        session being read.
        """
        return not self.started <= (mark.outputs - self.previous.outputs)


_UNSAVED_TOOLS = "Tool effects may already be in place, but their results were not saved; verify before retrying."


class TurnRunner:
    """Runs the turns of the factory's conversations.

    Mixed into AgentFactory (core.agent_factory); relies on the whole factory:
    config, context manager, sessions, models, tools, journal, policy.
    """

    MALFORMED_TOOL_CALL_RETRIES = 2

    async def _consume_stream(
        self,
        result: Any,
        *,
        observer: Any,
        agent_key: str,
        action_state: Any,
        on_event: Optional[Callable[[Any], None]] = None,
        on_fragment: Optional[Callable[[str], None]] = None,
    ) -> List[str]:
        """Feed a streamed run to its observer; return the text fragments it rendered.

        ``on_fragment`` receives each answer fragment as the stream renders it:
        what the page is showing when the run is stopped mid-answer is what
        the turn then keeps (see ``_record_interruption``).

        Rendering and bookkeeping never stop a run: their failures are logged.
        """
        fragments: List[str] = []
        async for event in result.stream_events():
            append_action_reasoning(action_state, event)
            fragment = None
            try:
                # The observer gets the event first: what the browser is shown
                # must not wait for the run record to reach the disk.
                fragment = observer.handle_event(event, agent_key=agent_key)
            except Exception:
                logger.exception("Stream observer failed for %s", agent_key)
            try:
                if on_event is not None:
                    on_event(event)
            except Exception:
                logger.exception("Stream bookkeeping failed for %s", agent_key)
            if fragment:
                fragments.append(fragment)
                if on_fragment is not None:
                    on_fragment(fragment)
        return fragments

    def _run_config(
        self,
        agent_key: Optional[str] = None,
        *,
        steering: Optional[Steering] = None,
        session: Optional[SQLiteSession] = None,
        observer: Any = None,
        context_id: Optional[str] = None,
    ) -> RunConfig:
        """What every model call of a run of *agent_key* passes through.

        First the messages the user sent while the turn runs (core.steering;
        only for the top-level run of a turn, which passes its ``steering`` and
        ``session``), then the image budget (core.image_window), then the
        context budget (core.context_budget): old compactable tool outputs are
        cleared from the request once it would pass the auto-compact threshold,
        and *observer* is told so. A request that would still pass the
        threshold after clearing is compacted in flight: the session itself is
        summarized (``compact_session``) and this call reads the compacted
        session - a turn of many tool calls cannot grow its context unchecked
        until the turn ends. The compaction is shown as any compaction's is:
        the step (*observer*) and the marker in the stored chat.
        """
        max_images = self.config.config.settings.image_processing.max_images_per_request
        threshold = self.models.compact_threshold(agent_key, self.compact_config)
        clear_outputs = context_budget_filter(
            threshold,
            self.compact_config,
            on_cleared=getattr(observer, "handle_outputs_cleared", None),
        )
        # Only a configured agent's own run can compact its session mid-run: a
        # dynamic agent has no threshold of its own, and a run without its
        # session has nothing to compact.
        compact_in_turn = bool(agent_key and session is not None and context_id)

        def budget(items: List[Any], instructions: Optional[str]) -> ModelInputData:
            """The request to send - or, past the threshold, a coroutine that
            compacts the session mid-run and resolves to the request to send.
            The SDK awaits an awaitable filter result; a caller that has one
            synchronously (tests) only ever sees the plain request, for no
            request of theirs passes the threshold."""
            original = items
            items = limit_images(items, max_images)
            if clear_outputs is not None:
                items = clear_outputs(items, instructions)
            if compact_in_turn and request_tokens(items, instructions) > threshold:
                return self._compact_in_turn(
                    agent_key, context_id, session, observer, items, instructions,
                    original=original, max_images=max_images,
                )
            return ModelInputData(input=items, instructions=instructions)

        if steering is None:
            def apply(data: CallModelData) -> ModelInputData:
                # Synchronous while nothing async is on the way: the messages
                # the user sent meanwhile are what made the run async.
                return budget(data.model_data.input, data.model_data.instructions)
        else:
            async def apply(data: CallModelData) -> ModelInputData:
                items = await steering.apply(data.model_data.input, session)
                result = budget(items, data.model_data.instructions)
                return await result if inspect.isawaitable(result) else result

        return RunConfig(call_model_input_filter=self._guarded_filter(apply))

    def _guarded_filter(
        self, apply: Callable[[CallModelData], Any]
    ) -> Callable[[CallModelData], Any]:
        """Never let a bug in the filter chain hide the turn's real failure.

        The SDK raises its own UserError - shown to the user in place of the
        model's error - when the filter returns anything but ModelInputData.
        That UserError once masked the actual "all models failed" of a turn:
        a swallowed summary-model failure had left the old chain returning
        None. Guard the whole class once, here: a wrong result is logged,
        the request goes as it was, and the turn fails - or answers - on its
        own merits.
        """
        if inspect.iscoroutinefunction(apply):
            @functools.wraps(apply)
            async def guarded(data: CallModelData) -> ModelInputData:
                return self._filter_result(await apply(data), data)
        else:
            @functools.wraps(apply)
            def guarded(data: CallModelData) -> Any:
                # budget() may hand back a coroutine (mid-turn compaction)
                # even from a plain def: follow it and only then check.
                result = apply(data)
                if inspect.isawaitable(result):
                    async def done() -> ModelInputData:
                        return self._filter_result(await result, data)
                    return done()
                return self._filter_result(result, data)
        return guarded

    @staticmethod
    def _filter_result(result: Any, data: CallModelData) -> ModelInputData:
        """What the filter gave the SDK: a ModelInputData, or the untouched
        request when the chain returned anything else."""
        if isinstance(result, ModelInputData):
            return result
        logger.error(
            "model input filter returned %s, not ModelInputData; "
            "the request goes as it was",
            type(result).__name__,
            exc_info=True,
        )
        return data.model_data

    async def _compact_in_turn(
        self,
        agent_key: str,
        context_id: str,
        session: SQLiteSession,
        observer: Any,
        items: List[Any],
        instructions: Optional[str],
        *,
        original: Optional[List[Any]] = None,
        max_images: Optional[int] = None,
    ) -> ModelInputData:
        """Compact the session mid-run; the request the current call then reads.

        Called between the steps of a turn, once a request still passes the
        auto-compact threshold with its oldest tool outputs cleared: the
        session is compacted in turn (``compact_session``, which also drops
        the marker into the stored chat) and re-read, so this call - and the
        run after it - works from the summary, the dialogue beside it and the
        newest tool results of the very steps it is running. The step is shown
        as any compaction's is (*observer*). A session that cannot be compacted (the summary model
        failed, the breaker is locked out) leaves the request as it was: a real
        overflow reaches the turn's own forced compaction and retry.
        """
        if original is not None:
            # The provider request can contain input that the SDK has not yet
            # written. Don't replace such a request with a stale session.
            saved = await session.get_items()
            active = self._active_user_suffix(original)
            if active and self._active_user_suffix(saved) != active:
                return ModelInputData(input=items, instructions=instructions)
        compacted = await self.compact_session(agent_key, context_id, in_turn=True)
        if compacted:
            self._report_compaction(observer, compacted)
            try:
                fresh = await session.get_items()
            except Exception:
                logger.warning(
                    "Reading the compacted session of %s failed; the request goes as it was",
                    agent_key, exc_info=True,
                )
                fresh = []
            if fresh:
                return ModelInputData(
                    input=limit_images(fresh, max_images) if max_images is not None else fresh,
                    instructions=instructions,
                )
        return ModelInputData(input=items, instructions=instructions)

    @staticmethod
    def _active_user_suffix(items: list) -> list:
        normalized = [item.model_dump(exclude_unset=True) if hasattr(item, "model_dump") else item
                      for item in items]
        for i in range(len(normalized) - 1, -1, -1):
            if isinstance(normalized[i], dict) and normalized[i].get("role") == "user":
                return normalized[i:]
        return []

    @staticmethod
    def _report_compaction(observer: Any, compacted: Optional[Dict[str, int]]) -> None:
        """Show a compaction in the running turn; the stored marker shows it later."""
        handle = getattr(observer, "handle_compaction", None)
        if compacted and handle is not None:
            try:
                handle(compacted["tokens_before"], compacted["tokens_after"])
            except Exception:
                logger.exception("Stream observer failed to show a compaction")

    @staticmethod
    def _report_skipped_models(observer: Any, skipped: Optional[List[Tuple[str, str]]]) -> None:
        """Say which of the agent's models this user cannot use now: a fallback
        that silently drops out leaves the turn with fewer models than its list."""
        handle = getattr(observer, "handle_models_skipped", None)
        if skipped and handle is not None:
            try:
                handle(skipped)
            except Exception:
                logger.exception("Stream observer failed to show skipped models")

    @staticmethod
    def _final_text(result: Any, fragments: List[str]) -> str:
        """The answer of a finished run: its final output, else what it streamed.

        An answer that is only generated images has no text, and says nothing
        about a missing report.
        """
        final = getattr(result, "final_output", None)
        if final is not None and str(final).strip():
            return str(final)
        streamed = "".join(fragments).strip()
        if streamed or generated_so_far():
            return streamed
        return str(run_output_text(result))

    async def run_agent_object_simple(self, agent: Any, input_message: str, **kwargs: Any) -> str:
        """Run an Agent instance in its own session and return its answer text
        (:meth:`run_agent_object`, keeping only the text)."""
        return (await self.run_agent_object(agent, input_message, **kwargs)).text

    async def run_agent_object(
        self,
        agent: Any,
        input_message: str,
        context_id: Optional[str] = None,
        pipeline_id: Optional[str] = None,
        stream_observer: Optional[Any] = None,
        action_state: Optional[Any] = None,
        action_depth: int = 0,
        user_id: Optional[str] = None,
        run_control: Optional[Any] = None,
        timeout: Optional[float] = None,
        max_turns: Optional[int] = None,
        run_id: Optional[str] = None,
        parent_run_id: Optional[str] = None,
        task_bindings: Optional[List[Dict[str, Any]]] = None,
        orchestrate_model_override: Optional[Any] = None,
        tool_overrides: Optional[Any] = None,
        project_instructions_snapshot: Optional[ProjectInstructionsSnapshot] = None,
        system_access_active: bool = False,
    ) -> RunOutcome:
        """Run an Agent instance in its own session: its answer and what it took.

        Used for dynamic and background agents. The run has its own SDK session
        (agent name + context id) and never reads or changes the factory's
        conversation history.

        ``stream_observer`` is the view the run reports into - the caller's, so a
        dynamic agent shows up in the trace of the turn that launched it rather
        than on the server console. Defaults to the factory's own observer.

        ``action_state`` is the policy state of a run started by another agent
        (see ``core.action_policy.delegated_state``). Without it the run is its own
        task: the input message becomes the trusted instruction, which is right
        only for callers that speak for the user (background workers, the CLI).

        ``user_id`` and ``run_control`` come from the caller's run: the agent acts
        for the same user, and the user's Stop reaches it too.

        ``timeout`` bounds the whole run in seconds; past it the caller gets
        what the agent did so far. None is ``settings.agent_timeout``, as for a
        turn; 0 is no limit, for a caller that keeps a deadline of its own.
        ``max_turns`` bounds its turns the same way; None is ``settings.max_turns``.

        ``system_access_active`` is the caller's cross-system boundary: only
        the caller that owns a trusted run context passes it (orchestrate),
        and this run carries it unchanged so its descendants keep
        re-checking the snapshot audience and cannot re-delegate. The
        factory never invents it on its own.

        ``run_id`` is this run's own identity (generated when omitted): a task
        it claims in the tracker is bound to it (core.tracker_lifecycle), so a
        second run cannot finish work it took. Whatever ends the run - its
        answer, the timeout, the turn limit, a cancellation - settles those
        bindings in the ``finally``, before the caller sees the outcome.
        ``parent_run_id`` names the run that started this one.
        """
        observer = stream_observer or self._stream_observer
        agent_label = getattr(agent, "name", None) or "dynamic-agent"
        run_id = run_id or new_run_id("run")
        context_id = context_id or self.context_manager.get_current_context_id()
        session = self._get_agent_session(agent_label, context_id)
        # A legacy session may still hold answers with the service footer.
        await self._strip_legacy_context_footers(session)
        if action_state is None:
            action_state = self._action_state(
                self._policy_task(input_message, context_id), context_id=context_id, observer=observer
            )
        run_ctx = GridRunContext(
            factory=self,
            context_id=context_id,
            session=session,
            user_id=user_id,
            # Tools that run commands in the user's container (beads) read it
            # from the run; without it they would run on the host instead.
            container_id=self.container_id,
            pipeline_id=pipeline_id,
            action_state=action_state,
            action_depth=action_depth,
            # Граница межсистемного дерева вызывающего запуска: ставит только
            # вызывающий из своего доверенного контекста (orchestrate).
            system_access_active=bool(system_access_active),
            run_control=run_control,
            # Agents this one delegates to report into the same view.
            stream_observer=stream_observer,
            # This run's own identity: the owner of the tasks it claims, and the
            # bindings its finally settles (core.tracker_lifecycle).
            run_id=run_id,
            parent_run_id=parent_run_id,
            # A caller that already made a claim for this run (an executor's
            # preparation) hands its list over, so one finally settles both.
            task_bindings=list(task_bindings or []),
            # Снимок tool_settings вызывающего хода: вложенный orchestrate
            # наследует manual-выбор и generic-значения, как обещано в _run_turn.
            orchestrate_model_override=orchestrate_model_override,
            tool_overrides={
                k: (dict(v) if isinstance(v, dict) else v)
                for k, v in (tool_overrides or {}).items()
            },
            # Пин инструкций вызывающего дерева: тот же неизменяемый объект,
            # внутренний исполнитель компилирует его как корень; для
            # broker-дерева объект уже сужен, расширить его нечем.
            project_instructions_snapshot=(
                project_instructions_snapshot
                if isinstance(project_instructions_snapshot, ProjectInstructionsSnapshot)
                else None
            ),
            # Система этого запуска (доверенная, от фабрики): ключ для
            # перепроверки аудитории на межсистемной границе и диагностики.
            system_key=system_key_of_factory(self),
        )
        # Финальная перепроверка границы перед Runner. Отзыв аудитории мог
        # случиться в любом окне после подготовки агента, а переданный
        # вызывающим снимок уже может быть None или уже суженным
        # относительно секции, собранной в create_dynamic_agent тогда.
        # Поэтому свежая секция сравнивается с точной формой-штампом на
        # агенте, а не только с переданным снимком; перестройка — на клоне
        # и только суффиксом, объект вызывающего не трогаем.
        if run_ctx.system_access_active:
            stale_snapshot = run_ctx.project_instructions_snapshot
            refreshed = refreshed_snapshot_of_context(
                run_ctx,
                audience_fn=getattr(self, "_project_instruction_audience", None),
            )
            run_ctx.project_instructions_snapshot = refreshed
            instructions = getattr(agent, "instructions", None)
            if isinstance(instructions, str):
                system_key = system_key_of_context(run_ctx)
                fresh_section = (
                    refreshed.render_root() if refreshed is not None else None
                )
                unstamped = object()
                stamped = getattr(
                    agent, "_grid_project_instructions_section", unstamped)
                if stamped is unstamped:
                    # Агент собран вне create_dynamic_agent: точной формы
                    # нет, известна лишь форма переданного снимка.
                    needs_rebuild = refreshed is not stale_snapshot
                    rebuild_kwargs: Dict[str, Any] = {}
                else:
                    needs_rebuild = fresh_section != stamped
                    rebuild_kwargs = {
                        "old_section": stamped if isinstance(stamped, str) else None}
                if needs_rebuild:
                    rebuilt = replace_snapshot_section(
                        instructions, stale_snapshot, refreshed, system_key,
                        **rebuild_kwargs,
                    )
                    if rebuilt != instructions:
                        clone = getattr(self, "_per_turn_agent", None)
                        agent = clone(agent) if callable(clone) else copy.copy(agent)
                        agent.instructions = rebuilt
        # While the run lives, the tasks it holds stay its own even through a
        # long model turn; the finally below stops it before settling.
        lease_keeper = start_lease_keeper(run_ctx)

        attempt = 0
        recovered = False
        result: Any = None
        # Порядковый номер фактических провалов запуска в Runner (включая
        # recovery-повтор без смены attempt): наблюдаемость доставки
        # метит им каждую реальную попытку запроса.
        request_no = 0
        # What the attempts before the current one used: a retry starts a new
        # SDK run, which counts from zero, so each attempt adds its predecessor.
        spent = (0, 0, 0)

        def used() -> tuple[int, int, int]:
            calls, tokens_in, tokens_out = run_usage(result)
            return spent[0] + calls, spent[1] + tokens_in, spent[2] + tokens_out

        # settings.agent_timeout bounds the whole run, as it bounds a turn: a
        # model that never finishes its answer must not hold the caller forever.
        if timeout is None:
            timeout = self.config.get_agent_timeout(agent_label)
        if max_turns is None:
            max_turns = self.config.get_max_turns(agent_label)
        deadline = Deadline(timeout)  # paused while a call waits for the user (core.deadlines)
        set_current_factory(self)
        # How this run ended, for the tasks it holds: an exception leaves the
        # default, every path below that returns sets its own.
        ending = "error"
        # What the run and its tools write without naming a conversation goes
        # into its own, never into one another turn made active.
        binding = self.context_manager.bind(context_id)
        try:
            async with deadline:
                while True:
                    spent = used()
                    saved_before = await self._session_mark(session)
                    tools = _AttemptTools(saved_before)
                    run_streamed = get_runner().run_streamed
                    # Включение секции пина в запрос фиксируется здесь, в
                    # момент передачи агента Runner, а не на сборке: метаданные
                    # без текстов; соблюдение моделью не утверждается.
                    record_instruction_delivery(
                        self, snapshot_of_context(run_ctx), path="run_agent_object",
                        agent=agent, context=run_ctx, agent_key=agent_label,
                        prefer_root=True, attempt=request_no,
                    )
                    request_no += 1
                    result = run_streamed(
                        starting_agent=agent,
                        input=input_message,
                        context=run_ctx,
                        session=session,
                        max_turns=runner_max_turns(max_turns),
                        run_config=self._run_config(None),
                        **tools.kwargs(run_streamed),
                    )
                    try:
                        fragments = await self._consume_stream(
                            result,
                            observer=observer,
                            agent_key=agent_label,
                            action_state=action_state,
                        )
                    except (MaxTurnsExceeded, ModelBehaviorError, AgentsUserError) as exc:
                        if (
                            not recovered
                            and session is not None
                            and isinstance(exc, ModelBehaviorError)
                            and "did not produce a final response" in str(exc)
                            and not getattr(run_control, "stop_requested", False)
                        ):
                            # An empty answer after tool calls, as in a top-level
                            # turn: the session keeps the tool results, so ask once
                            # for the report instead of losing the step.
                            if tools.uncertain(await self._session_mark(session, tools.previous)):
                                raise AgentError(_UNSAVED_TOOLS) from exc
                            recovered = True
                            logger.warning("Agent %s: recovering a missing final answer once", agent_label)
                            input_message = _MISSING_FINAL_ANSWER
                            continue
                        # Not transient: retrying would repeat the work. The caller
                        # gets what the agent did so far.
                        logger.warning("Agent %s stopped: %s: %s", agent_label, type(exc).__name__, exc)
                        if (
                            isinstance(exc, MaxTurnsExceeded)
                            and session is not None
                            and not getattr(run_control, "stop_requested", False)
                        ):
                            # The turn limit ends a run between turns: its session
                            # holds every result, so one answer more, without
                            # tools, is the report the caller needs.
                            report, report_run = await self._report_after_turn_limit(
                                agent, run_ctx, session, observer, agent_label, action_state
                            )
                            if report:
                                spent, result = used(), report_run
                                ending = "attempt_limit"
                                return RunOutcome(
                                    f"[Agent {agent_label} reached its turn limit; its report "
                                    f"of the work so far:]\n{report}",
                                    STOPPED_MAX_TURNS,
                                    *used(),
                                )
                        stopped = STOPPED_MAX_TURNS if isinstance(exc, MaxTurnsExceeded) else STOPPED_ERROR
                        ending = "attempt_limit" if isinstance(exc, MaxTurnsExceeded) else "error"
                        return RunOutcome(
                            interrupted_run_report(result, f"Agent {agent_label}", exc), stopped, *used()
                        )
                    except Exception as exc:
                        if not is_retriable(exc):
                            raise
                        saved = await self._session_mark(session, saved_before)
                        if tools.uncertain(saved):
                            raise AgentError(_UNSAVED_TOOLS) from exc
                        if saved != saved_before:
                            input_message = Interruption(
                                reason=StopReason.ERROR, task="", agent=agent_label,
                                detail=f"{type(exc).__name__}: {safe_preview(str(exc), max_length=700)}",
                            ).resume_input()
                        attempt += 1
                        delay = retry_backoff_seconds(attempt)
                        logger.warning(
                            "Retriable failure of agent %s (attempt %d, retry in %.1fs): %s",
                            agent_label,
                            attempt,
                            delay,
                            exc,
                        )
                        if run_control is None:
                            await asyncio.sleep(delay)
                        elif await run_control.wait(delay):
                            raise asyncio.CancelledError
                        continue
                    ending = "completed"
                    return RunOutcome(self._final_text(result, fragments), None, *used())
        except asyncio.CancelledError:
            # The hard Stop or the runtime going down: the task is cancelled
            # wherever it was, and the tasks it claimed are left interrupted.
            ending = "cancelled"
            raise
        except TimeoutError:
            ending = "timeout"
            if timeout <= 0 or not deadline.expired():
                ending = "error"
                raise
            logger.warning("Agent %s stopped after %s s", agent_label, timeout)
            if session is not None and not getattr(run_control, "stop_requested", False):
                # The steps it finished are in its session: one answer more,
                # without tools, says what they came to.
                report, report_run = await self._report_after_turn_limit(
                    agent, run_ctx, session, observer, agent_label, action_state,
                    message=TIMEOUT_REPORT, seconds=limit_report_seconds(timeout),
                )
                if report:
                    spent, result = used(), report_run
                    return RunOutcome(
                        f"[Agent {agent_label} ran out of time ({timeout:g} s); its report "
                        f"of the work so far:]\n{report}",
                        STOPPED_TIMEOUT,
                        *used(),
                    )
            report = interrupted_run_report(
                result, f"Agent {agent_label}",
                TimeoutError(f"no answer within the agent timeout ({timeout:g} s)"),
            )
            return RunOutcome(report, STOPPED_TIMEOUT, *used())
        finally:
            # Before the caller sees the outcome and on every way out: the tasks
            # this run claimed now say how it ended, not "running" forever.
            if lease_keeper is not None:
                lease_keeper.stop()
            settle_task_bindings(run_ctx, ending, _ending_detail(ending))
            self.context_manager.unbind(binding)
            reset_current_factory()

    async def _report_after_turn_limit(
        self,
        agent: Any,
        run_ctx: Any,
        session: Any,
        observer: Any,
        agent_label: str,
        action_state: Any,
        *,
        message: str = _TURN_LIMIT_REPORT,
        seconds: Optional[float] = None,
    ) -> Tuple[str, Any]:
        """The report of a run its limit stopped: one answer with tools off.

        *message* asks for it - after the turn limit by default; *seconds*
        bounds the answer. Returns the report ("" when the model gave none in
        time) and the run, whose usage counts toward the agent's. A failure
        here only means the caller gets the plain summary of the stopped run.
        """
        result = None
        try:
            reporter = agent.clone(model_settings=replace(agent.model_settings, tool_choice="none"))
            # Отчёт после лимита — отдельный фактический запрос того же
            # агента: его инструкции с секцией уходят модели ещё раз.
            record_instruction_delivery(
                self, snapshot_of_context(run_ctx), path="turn_limit_report",
                agent=reporter, context=run_ctx, agent_key=agent_label,
                prefer_root=True,
            )
            result = get_runner().run_streamed(
                starting_agent=reporter,
                input=message,
                context=run_ctx,
                session=session,
                max_turns=1,
                run_config=self._run_config(None),
            )
            async with asyncio.timeout(seconds if seconds and seconds > 0 else None):
                await self._consume_stream(
                    result, observer=observer, agent_key=agent_label, action_state=action_state
                )
        except Exception as exc:
            logger.warning("Agent %s wrote no report after its limit: %s", agent_label, exc or type(exc).__name__)
            return "", result
        final = getattr(result, "final_output", None)
        return (str(final).strip() if final is not None else ""), result

    def _open_context(self, context_id: Optional[str], use_active_context: bool) -> str:
        """The conversation this request belongs to: named, active, or new."""
        try:
            if context_id:
                return self.context_manager.activate_context(context_id)
            if use_active_context and self.context_manager.get_current_context_id():
                return self.context_manager.get_current_context_id()
            return self.context_manager.start_new_context()
        except ContextError as exc:
            raise AgentError("Failed to prepare conversation context") from exc

    def _record_invocation(
        self, agent_key: str, context_id: str, user_id: Optional[str], message: str
    ) -> Optional[Any]:
        """Note the invocation; with agent logging on, start this turn's session
        log and return its token for Logger.deactivate_session_log."""
        self.context_manager.set_metadata("context_id", context_id, context_id=context_id)
        self.context_manager.set_metadata(
            "last_invocation", {"agent": agent_key, "timestamp": time.time()}, context_id=context_id
        )
        if user_id:
            self.context_manager.set_metadata("user_id", user_id, context_id=context_id)
        agent_logging = self.config.config.settings.agent_logging
        if agent_logging is None or not agent_logging.enabled:
            return None
        # This factory's own settings travel with the turn: another turn -
        # another user's, on a web server - logs to its own directory at once.
        token = Logger.activate_session_log(
            context_id,
            log_dir=str(self._logs_directory_path()),
            level=agent_logging.level,
            enabled=True,
        )
        if agent_logging.save_conversations and message:
            Logger("agent_factory").log_verbose(f"USER INPUT: {agent_key}", message)
        return token

    def _per_turn_agent(self, agent: Any) -> Any:
        """Отдельный экземпляр агента на ход - кеш фабрики ход не мутирует.

        ``create_agent`` возвращает кешированный экземпляр агента, общий
        для всех чатов пространства. Установка ``instructions`` со снимком
        инструкций проекта этого хода на нём протекала бы в ходы других
        чатов (а при параллельных ходах - затирала чужой снимок до запуска
        модели). Поэтому ход сразу после создания работает с мелким
        клоном, и лишь на него встают инструкции хода.

        ``Agent.clone`` - это ``dataclasses.replace``: динамические
        ``_grid_*`` атрибуты (ключ агента, пропущенные модели,
        ручной override), которые фабрика ставит уже после построения,
        он теряет, а ходу они нужны - переносим их вручную. Агенты без
        ``clone`` (лёгкие заглушки в тестах) клонируем ``copy.copy``.
        """
        clone = getattr(agent, "clone", None)
        if callable(clone):
            try:
                turn_agent = clone()
            except Exception:  # noqa: BLE001 - заглушка с чужим clone: мелкий снимок словаря
                return copy.copy(agent)
            try:
                own = vars(turn_agent)
                for key, value in vars(agent).items():
                    if key not in own:
                        own[key] = value
            except TypeError:
                pass
            return turn_agent
        return copy.copy(agent)

    def project_instructions_snapshot_for(
        self, context_id: Optional[str]
    ) -> Optional[ProjectInstructionsSnapshot]:
        """Снимок инструкций проекта чата на корневой ход (пин на всё дерево).

        Снимок даёт только доверенная привязка хоста
        (``factory.project_instructions_snapshot``, ставит web_chat.space;
        хост собирает его из опубликованных активных правил реестра).
        Здесь он берётся один раз на ход и дальше едет в ``GridRunContext``:
        дочерние запуски провайдера не спрашивают и кэш не трогают.
        Битый или непригодный вывод хоста — снимка нет, ход не падает,
        а текст правил в лог не пишется.
        """
        provider = getattr(self, "project_instructions_snapshot", None)
        if not callable(provider):
            return None
        try:
            state = provider(context_id)
        except Exception:
            # Без текстов в логе: содержимое проекта в диагностику не пишем.
            logger.warning("Project instructions unavailable", exc_info=True)
            return None
        return coerce_snapshot(state)

    def project_instructions_section(self, context_id: Optional[str]) -> Optional[str]:
        """Корневая секция из снимка чата на ход (прежняя точка совместимости)."""
        snapshot = self.project_instructions_snapshot_for(context_id)
        return snapshot.render_root() if snapshot is not None else None
    def _prepare_instructions(
        self,
        agent_key: str,
        context_path: Optional[str],
        include_transcript: bool,
        memory_section: Optional[str] = None,
        project_instructions: Optional[str] = None,
    ) -> str:
        """Assemble the agent's instructions and record exactly what was sent."""
        assembly = self.instructions_builder.assemble_model_context(
            agent_key,
            context_path,
            include_conversation_context=include_transcript,
            include_path_context=True,
            memory_section=memory_section,
            project_instructions=project_instructions,
        )
        instructions = assembly.instructions
        self.context_manager.set_metadata("last_context_assembly", assembly.to_debug_payload())
        # Секции с redact_in_debug (инструкции проекта владельца) текстом
        # ни в metadata, ни в лог не попадают: там только длина. Полный
        # текст уходит одним ходом только модели, в память не пишется.
        shown_parts: List[str] = []
        for section in assembly.sections:
            if not section.content or not section.content.strip():
                continue
            if section.redact_in_debug:
                shown_parts.append("[" + section.key + " redacted: " + str(len(section.content)) + " chars]")
            else:
                shown_parts.append(section.content.strip())
        shown_instructions = "\n\n".join(shown_parts)
        # Shown by the context inspector and by the review evidence, which
        # present it as the prompt of the latest answer: after a switch that
        # must be the running agent's prompt, never the first agent's.
        self.context_manager.set_metadata("agent_instructions", shown_instructions)
        if agent_key not in self._logged_agents:
            Logger("agent_factory").log_verbose(f"FULL PROMPT STARTUP: {agent_key}", shown_instructions)
            self._logged_agents.add(agent_key)
        return instructions

    async def _seed_session(self, session: Any, context_id: str, agent_key: str) -> bool:
        """Put the conversation's dialogue into a session that holds none of it.

        History reaches the model through the agent's own session
        (core.managers.session_manager), so an agent that joins a conversation
        - routed to it for the first time, or back with a session that no
        longer holds it - would otherwise learn the past from this turn's
        instructions alone, and the next turn would have nothing.

        Only an empty session is seeded: that is the idempotency marker, and a
        compacted session already holds a summary of this conversation, which
        a second copy would duplicate. Everything the conversation still holds
        is seeded: nothing is trimmed here. A conversation that was compacted
        seeds from its last marker: the summary the marker holds, then the
        dialogue the compaction kept beside it (the compaction preserves the
        user's and the assistant's own words) and the dialogue stored since -
        never the tool calls and results the summary replaced. A session past
        the auto-compact threshold is summarized by
        the turn's own ``compact_session`` right after seeding - the normal
        path, which keeps a summary of the whole history instead of silently
        dropping its earliest messages.
        """
        if await session.get_items(limit=1):
            return False
        messages = self.context_manager.get_conversation_history_as_sdk_messages(
            context_id=context_id, from_last_compacted=True
        )
        if not messages:
            return False
        await session.add_items(messages)
        logger.info(
            "Seeded the session of %s in %s with %d stored messages",
            agent_key,
            context_id,
            len(messages),
        )
        return True

    def _missed_exchange(self, context_id: str, agent_key: str) -> str:
        """What other agents and the user said here after this agent's last turn.

        A conversation can pass between agents (and systems): each keeps its
        own session, so an agent coming back would answer without what was
        said meanwhile - and act on "go on" without knowing what it refers to.
        Newest messages are kept when the exchange is long.
        """
        snapshot = self.context_manager.get_context_messages(
            context_id, limit=200, preview_limit=_MISSED_MESSAGE_CHARS, include_full=True
        )
        messages = (snapshot or {}).get("messages") or []
        last_own = None
        for index, item in enumerate(messages):
            if (item.get("metadata") or {}).get("agent") == agent_key:
                last_own = index
        if last_own is None:
            return ""
        lines: List[str] = []
        for item in messages[last_own + 1:]:
            other = (item.get("metadata") or {}).get("agent")
            if not other or other == agent_key:
                continue
            content = item.get("content")
            text = content if isinstance(content, str) else item.get("preview") or ""
            if item.get("role") == "assistant":
                # A legacy answer's service footer never reaches the model.
                text = strip_service_context_footer(text)
            text = text.strip()
            if len(text) > _MISSED_MESSAGE_CHARS:
                text = text[:_MISSED_MESSAGE_CHARS] + " [...]"
            speaker = f"User (to {other})" if item.get("role") == "user" else f"Agent {other}"
            lines.append(f"{speaker}:\n{text}")
        while lines and sum(len(line) for line in lines) > _MISSED_EXCHANGE_CHARS:
            lines.pop(0)
        if not lines:
            return ""
        return (
            "[Meanwhile in this conversation - you did not see these messages; "
            "the user talked to another agent:]\n\n" + "\n\n".join(lines)
        )

    def _add_user_message(
        self,
        message: str,
        agent_input: AgentInput,
        agent_key: str,
        context_id: str,
        turn_id: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        content = (
            message if agent_input.is_text else context_content(agent_input.items[0])
        )
        self.context_manager.append_message_to(
            context_id,
            "user",
            content,
            metadata={
                **(extra or {}),
                "context_id": context_id,
                "agent": agent_key,
                "type": "user_input",
                "turn_id": turn_id,
            },
        )

    async def _run_attempt(
        self,
        agent: Agent,
        agent_key: str,
        run_input: Union[str, List[Any]],
        run_ctx: "GridRunContext",
        session: Optional[SQLiteSession],
        *,
        stream: bool,
        observer: Any,
        progress: "RunProgress",
        streamed: Optional[List[str]] = None,
        attempt_tools: _AttemptTools,
    ) -> Tuple[str, Any]:
        """Recover a missing model result once within the original deadline/session."""
        # ``streamed`` collects the answer fragments this attempt renders:
        # what the page is showing if the run stops mid-answer, and what the
        # turn then keeps as its message (see _record_interruption).
        timeout = self.config.get_agent_timeout(agent_key)
        # 0 means no timeout: a coordinating agent runs as long as it needs.
        deadline = Deadline(timeout)  # paused while a call waits for the user (core.deadlines)
        try:
            async with deadline:
                for recovery in range(2):
                    try:
                        return await self._run_attempt_once(
                            agent, agent_key, run_input, run_ctx, session,
                            stream=stream, observer=observer, progress=progress,
                            streamed=streamed, attempt_tools=attempt_tools,
                        )
                    except TurnStopped as stop:
                        recoverable = stop.reason == StopReason.ERROR and (stop.detail.startswith(ANSWER_CUT_OFF) or stop.detail in {
                            "ModelBehaviorError: Model did not produce a final response!",
                            NO_REPORT,
                        })
                        if not recoverable or recovery or session is None:
                            raise
                        if run_ctx.run_control is not None and run_ctx.run_control.stop_requested:
                            raise TurnStopped(StopReason.USER_STOP) from None
                        saved = await self._session_mark(session, attempt_tools.previous)
                        if attempt_tools.uncertain(saved):
                            raise TurnStopped(StopReason.ERROR, _UNSAVED_TOOLS) from stop
                        attempt_tools.previous = saved
                        attempt_tools.started.clear()
                        logger.warning("Agent %s: recovering missing model result once (%s)", agent_key, stop.detail)
                        run_input = Interruption(
                            reason=StopReason.ERROR, task="", agent=agent_key,
                            detail=stop.detail, in_flight=progress.ledger.in_flight,
                        ).resume_input() + (
                            "\nUse saved tool results; do not repeat completed actions. "
                            "Finish the remaining work and write a concrete final report."
                        )
        except TimeoutError:
            if timeout <= 0 or not deadline.expired():
                raise
            raise TurnStopped(StopReason.TIMEOUT, f"no answer within the agent timeout ({timeout} s)") from None

    async def _run_attempt_once(
        self,
        agent: Agent,
        agent_key: str,
        run_input: Union[str, List[Any]],
        run_ctx: "GridRunContext",
        session: Optional[SQLiteSession],
        *,
        stream: bool,
        observer: Any,
        progress: "RunProgress",
        streamed: Optional[List[str]] = None,
        attempt_tools: Optional[_AttemptTools] = None,
    ) -> Tuple[str, Any]:
        """One run of the agent. Returns its answer text and the SDK result.

        A run that ends without an answer and without failing raises
        TurnStopped - settings.agent_timeout, max_turns, a model-side error
        that a retry would repeat, the user's graceful Stop. Other errors
        propagate for _run_with_retries to judge.
        """
        if streamed is not None:
            # Only this attempt's rendered fragments stand in a stopped turn's
            # message (see _record_interruption): the ones of an attempt
            # before a retry do not.
            del streamed[:]
        timeout = self.config.get_agent_timeout(agent_key)
        max_turns = self.config.get_max_turns(agent_key)
        control = run_ctx.run_control
        fragments: List[str] = []
        result: Any = None
        streamed_calls = 0
        runner = get_runner()
        run = runner.run_streamed if stream else runner.run
        hook_kwargs = attempt_tools.kwargs(run) if attempt_tools is not None else {}

        # Наблюдаемость корневого хода: секция пина уже в instructions агента
        # (_prepare_instructions выше); фиксируем включение в запрос попытки,
        # а не соблюдение. Без снимка события нет (см. record_* в snapshot).
        record_instruction_delivery(
            self, snapshot_of_context(run_ctx), path="root_turn", agent=agent,
            context=run_ctx, agent_key=agent_key, prefer_root=True,
            attempt=progress.attempt,
        )

        def record_tool_event(event: Any) -> None:
            nonlocal streamed_calls
            if not isinstance(event, RunItemStreamEvent):
                return
            if event.name not in ("tool_called", "tool_output"):
                return
            info = tool_event_info(event.item)
            tool_name = info.get("tool_name") or "tool"
            if event.name == "tool_called":
                streamed_calls += 1
                progress.ledger.called(info.get("call_id"), tool_name, info.get("arguments"))
            else:
                progress.ledger.returned(info.get("call_id"), tool_name)
            self.journal.record_event(
                event_type=event.name,
                tool_name=tool_name,
                arguments=info.get("arguments") if event.name == "tool_called" else None,
                output=info.get("output") if event.name == "tool_output" else None,
                extra={"retry_count": progress.attempt, "call_id": info.get("call_id")},
                persist=event.name == "tool_called",
                context_id=run_ctx.context_id,
            )

        deadline = Deadline(timeout)  # paused while a call waits for the user (core.deadlines)
        try:
            async with deadline:
                if stream:
                    if hasattr(observer, "reasoning_text"):
                        observer.reasoning_text = ""
                        observer._reasoning_buf = []
                    steering = control.steering if control is not None else None
                    if steering is not None:
                        steering.new_run()
                    result = progress.result = run(
                        agent,
                        run_input,
                        context=run_ctx,
                        max_turns=runner_max_turns(max_turns),
                        session=session,
                        run_config=self._run_config(
                            agent_key,
                            steering=steering,
                            session=session,
                            observer=observer,
                            context_id=run_ctx.context_id,
                        ),
                        **hook_kwargs,
                    )
                    if control is not None:
                        control.attach(result)
                    try:
                        fragments = await self._consume_stream(
                            result,
                            observer=observer,
                            agent_key=agent_key,
                            action_state=run_ctx.action_state,
                            on_event=record_tool_event,
                            on_fragment=streamed.append if streamed is not None else None,
                        )
                    finally:
                        if control is not None:
                            control.detach(result)
                else:
                    result = progress.result = await run(
                        agent,
                        run_input,
                        context=run_ctx,
                        max_turns=runner_max_turns(max_turns),
                        session=session,
                        run_config=self._run_config(
                            agent_key,
                            session=session,
                            observer=observer,
                            context_id=run_ctx.context_id,
                        ),
                        **hook_kwargs,
                    )
        except TimeoutError:
            if timeout <= 0 or not deadline.expired():
                raise
            logger.warning("Agent %s stopped after %s s", agent_key, timeout)
            raise TurnStopped(
                StopReason.TIMEOUT, f"no answer within the agent timeout ({timeout} s)"
            ) from None
        except MaxTurnsExceeded:
            logger.warning("Agent %s reached max_turns (%s)", agent_key, max_turns)
            raise TurnStopped(
                StopReason.MAX_TURNS, f"settings.max_turns is {max_turns}"
            ) from None
        except (ModelBehaviorError, AgentsUserError) as exc:
            logger.warning("Agent %s stopped: %s: %s", agent_key, type(exc).__name__, exc)
            raise TurnStopped(StopReason.ERROR, f"{type(exc).__name__}: {exc}") from None
        # A graceful Stop ends the stream after a step. If that step was the
        # final answer, the turn is simply done.
        if control is not None and control.stop_requested and result.final_output is None:
            raise TurnStopped(StopReason.USER_STOP)
        if not str(getattr(result, "final_output", None) or "").strip() and not generated_so_far():
            items = getattr(result, "new_items", None) or []
            # Narration before a tool call is not a completed result. Keep the
            # legacy text-stream fallback only for runs without tool actions.
            has_tools = any(getattr(item, "type", "") == "tool_call_item" for item in items)
            if streamed_calls and not has_tools:
                # The calls never ran: the response the SDK received lacks them.
                progress.ledger.forget_open()
                raise TurnStopped(StopReason.ERROR, LOST_TOOL_CALLS)
            if has_tools or not "".join(fragments).strip():
                limit = self.models.answer_tokens(agent_key)
                if limit and last_output_tokens(result) >= limit:
                    raise TurnStopped(
                        StopReason.ERROR,
                        f"{ANSWER_CUT_OFF} (max_tokens {limit}) on reasoning and wrote nothing; "
                        "raise the model's max_tokens or lower its reasoning effort",
                    )
                raise TurnStopped(StopReason.ERROR, NO_REPORT)
        return self._final_text(result, fragments), result

    async def _run_with_retries(
        self,
        agent: Agent,
        agent_key: str,
        run_input: Union[str, List[Any]],
        run_ctx: "GridRunContext",
        session: Optional[SQLiteSession],
        *,
        stream: bool,
        observer: Any,
        progress: "RunProgress",
        streamed: Optional[List[str]] = None,
    ) -> Tuple[str, Any]:
        """Run until an answer: transient provider errors are retried with backoff.

        A context overflow is answered once by trimming the oldest history.

        A rerun never sends the request twice. The SDK stores the input in the
        session when a run starts, and each finished step after it; so once the
        session has moved, the rerun's input is a note to continue from there
        (Interruption.resume_input) naming the calls the failed attempt left in
        flight. When the session did not move, the request is sent again.
        """
        control = run_ctx.run_control
        trimmed = False
        set_current_factory(self)
        try:
            while True:
                if control is not None and control.stop_requested:
                    raise TurnStopped(StopReason.USER_STOP)
                self.journal.update_pending_run(
                    agent_key=agent_key,
                    active_context_id=run_ctx.context_id,
                    input_preview=progress.input_preview,
                    status="running",
                    retry_count=progress.attempt,
                )
                self.journal.record_event(
                    event_type="attempt_started",
                    extra={"retry_count": progress.attempt},
                    context_id=run_ctx.context_id,
                )
                attempt_mark = await self._session_mark(session)
                attempt_tools = _AttemptTools(attempt_mark)
                try:
                    return await self._run_attempt(
                        agent,
                        agent_key,
                        run_input,
                        run_ctx,
                        session,
                        stream=stream,
                        observer=observer,
                        progress=progress,
                        streamed=streamed,
                        attempt_tools=attempt_tools,
                    )
                except TurnStopped:
                    raise
                except Exception as exc:
                    saved = await self._session_mark(session, attempt_mark)
                    if (is_prompt_too_long_error(exc) or is_retriable(exc)) and attempt_tools.uncertain(saved):
                        raise TurnStopped(StopReason.ERROR, _UNSAVED_TOOLS) from exc
                    if not trimmed and is_prompt_too_long_error(exc) and session is not None:
                        trimmed = True
                        # Whether the failed attempt stored the request: then
                        # the summary holds it, else it is sent again.
                        stored_request = saved != attempt_mark
                        compacted = await self.compact_session(
                            agent_key, run_ctx.context_id, force=True, in_turn=stored_request,
                            overflow=True,
                        )
                        if compacted:
                            self._report_compaction(observer, compacted)
                            progress.ledger.forget_open()
                            if stored_request:
                                run_input = OVERFLOW_RETRY_NOTE
                            continue
                    # A credential refused while signing a request reaches here as a
                    # "connection error"; it is the credential's, and no retry helps.
                    exc = credential_error_in(exc) or exc
                    retriable = is_retriable(exc) and not isinstance(exc, CredentialError)
                    error_text = safe_preview(str(exc), max_length=700)
                    self.journal.update_pending_run(
                        agent_key=agent_key,
                        active_context_id=run_ctx.context_id,
                        input_preview=progress.input_preview,
                        status="retrying" if retriable else "failed",
                        retry_count=progress.attempt,
                        last_error=error_text,
                    )
                    self.journal.record_event(
                        event_type="attempt_error",
                        output=error_text,
                        extra={
                            "retry_count": progress.attempt,
                            "retriable": retriable,
                            "exception_type": type(exc).__name__,
                        },
                        context_id=run_ctx.context_id,
                    )
                    if not retriable:
                        progress.recorded_failure = True
                        raise AgentError(f"Agent execution failed: {exc}") from exc
                    # Against the mark this attempt started from (the imported
                    # session_mark function is not a mark: compared with one, it
                    # never reads as equal, so every retry resumed).
                    if saved != attempt_mark:
                        run_input = Interruption(
                            reason=StopReason.ERROR,
                            task="",
                            agent=agent_key,
                            detail=f"{type(exc).__name__}: {error_text}",
                            in_flight=progress.ledger.in_flight,
                        ).resume_input()
                    progress.ledger.forget_open()
                    progress.attempt += 1
                    delay = retry_backoff_seconds(progress.attempt)
                    logger.warning(
                        "Retriable failure of agent %s (attempt %d, retry in %.1fs): %s",
                        agent_key,
                        progress.attempt,
                        delay,
                        exc,
                        exc_info=exc,
                    )
                    # Stop ends the wait for the provider, too.
                    if control is not None:
                        if await control.wait(delay):
                            raise TurnStopped(StopReason.USER_STOP)
                    else:
                        await asyncio.sleep(delay)
        finally:
            reset_current_factory()

    @staticmethod
    async def _session_mark(
        session: Optional[SQLiteSession], previous: Optional[SessionMark] = None
    ) -> SessionMark:
        """Where the session stands now; equal consecutive messages are different appends.

        With *previous* - the mark this step started from - only the rows
        appended since it are read (core.managers.session_manager.session_mark):
        the tool results of the whole run are not loaded again at every step.
        """
        return await session_mark(session, previous)

    async def run_agent(
        self,
        agent_key: str,
        message: str,
        context_path: Optional[str] = None,
        context_id: Optional[str] = None,
        *,
        stream: bool = False,
        use_active_context: bool = False,
        user_id: Optional[str] = None,
        stream_observer: Optional[Any] = None,
        turn_id: Optional[str] = None,
        edit_of: Optional[str] = None,
        model_override: Optional[Any] = None,
        orchestrate_override: Optional[Any] = None,
        chain_override: Optional[Any] = None,
        tool_overrides: Optional[Any] = None,
    ) -> str:
        """Run an agent on a message within a conversation and return its answer.

        Args:
            agent_key: Agent to run
            message: The user's message: text, or a JSON SDK message with images
            context_path: Optional context path
            context_id: Conversation to continue; a new one when omitted
            stream: Stream events to the observer while the agent runs
            use_active_context: Continue the active conversation when no id is given
            user_id: User the run acts for (workspace isolation)
            stream_observer: View the run reports into; the factory's by default
            turn_id: Caller's id for this turn, stored on its messages
            edit_of: The slot of the message this one is a new version of, in a
                branch made by fork_conversation (ContextManager.message_versions)

        An answer written as
        text tool calls (``<tool_call><function=...>``) is retried with a
        correction, up to MALFORMED_TOOL_CALL_RETRIES times.

        When the conversation ends with an interrupted turn, this message resumes
        it (see core.interruption). A turn that stops early answers with the
        summary of its interruption - or, for an error or a cancelled task,
        raises after recording it.
        """
        return await self._run_turn_with_corrections(
            agent_key,
            message,
            context_path,
            context_id,
            stream=stream,
            use_active_context=use_active_context,
            user_id=user_id,
            stream_observer=stream_observer,
            turn_id=turn_id,
            edit_of=edit_of,
            model_override=model_override,
            orchestrate_override=orchestrate_override,
            chain_override=chain_override,
            tool_overrides=tool_overrides,
        )

    async def continue_agent(
        self,
        agent_key: str,
        context_id: str,
        *,
        context_path: Optional[str] = None,
        stream: bool = False,
        user_id: Optional[str] = None,
        stream_observer: Optional[Any] = None,
        turn_id: Optional[str] = None,
        model_override: Optional[Any] = None,
        orchestrate_override: Optional[Any] = None,
        chain_override: Optional[Any] = None,
        tool_overrides: Optional[Any] = None,
    ) -> str:
        """Continue the interrupted turn *context_id* ends with - the Continue button.

        The agent resumes the same request from its session, told why it
        stopped and which tool calls were in flight. Raises AgentError when the
        conversation has no interruption left to continue.
        """
        return await self._run_turn_with_corrections(
            agent_key,
            None,
            context_path,
            context_id,
            stream=stream,
            user_id=user_id,
            stream_observer=stream_observer,
            turn_id=turn_id,
            model_override=model_override,
            orchestrate_override=orchestrate_override,
            chain_override=chain_override,
            tool_overrides=tool_overrides,
        )

    def steer(self, context_id: str, message: SteerMessage) -> bool:
        """Give *message* to the turn running in *context_id*, for its next step.

        The agent reads it before its next model call without stopping
        (core.steering), and it is stored in the conversation as the user's.
        Returns False when no streamed turn of this conversation runs here.
        If the turn ends before a next call, ``message.on_undelivered`` gets it
        back.
        """
        control = self._run_controls.get(context_id)
        if control is None:
            return False
        reported = message.on_delivered

        def delivered(steer: SteerMessage) -> None:
            # The user's words widen the task the policy gate judges against.
            state = control.action_state
            if isinstance(state, ActionRunState):
                state.task = f"{state.task}\n\nUser instruction added during the task:\n{steer.text}"
            # The agent the user said it to - the turn running here - so the
            # next agent is told what was asked while this one worked.
            invocation = self.context_manager.get_metadata("last_invocation", context_id=context_id)
            running = invocation.get("agent") if isinstance(invocation, dict) else None
            self.context_manager.append_message_to(
                context_id,
                "user",
                steer.text,
                metadata={
                    "context_id": context_id,
                    "type": "steer",
                    "steer_id": steer.message_id,
                    "agent": running,
                },
            )
            if reported is not None:
                reported(steer)

        message.on_delivered = delivered
        control.steering.add(message)
        return True

    def withdraw_steer(self, context_id: str, message_id: str) -> bool:
        """Take back a message given by :meth:`steer` that the agent has not read.

        False when no turn of this conversation runs here or the message was
        already read - it is in the conversation then.
        """
        control = self._run_controls.get(context_id)
        return control is not None and control.steering.withdraw(message_id)

    def request_stop(self, context_id: str) -> bool:
        """Ask the turn running in *context_id* to stop after its current step.

        The step finishes - the model's response and the tool calls it made -
        and is saved; then the turn ends with a Stop interruption that Continue
        picks up. Returns False when no streamed turn of this conversation is
        running here; the caller can only cancel it then.
        """
        control = self._run_controls.get(context_id)
        if control is None:
            return False
        control.request_stop()
        # A call held for the user's answer would keep the step from ending.
        state = control.action_state
        if self.action_gate is not None and isinstance(state, ActionRunState):
            self.action_gate.cancel_reviews(state.run_id)
        return True

    async def _run_turn_with_corrections(
        self,
        agent_key: str,
        message: Optional[str],
        context_path: Optional[str],
        context_id: Optional[str],
        **options: Any,
    ) -> str:
        output, context_id, answered, snapshot = await self._run_turn(
            agent_key, message, context_path, context_id, **options
        )
        # Повтор с коррекцией — тот же ход: снимок инструкций проекта пинним,
        # у хоста заново не спрашиваем (правка применится со следующего хода).
        options["instruction_snapshot"] = snapshot
        options.pop("use_active_context", None)
        options.pop("edit_of", None)  # a correction is not another version
        for retry in range(1, self.MALFORMED_TOOL_CALL_RETRIES + 1):
            if not answered or not writes_tool_calls_as_text(output):
                break
            logger.warning(
                "Agent %s wrote tool calls as text; retrying with a correction (%d/%d)",
                agent_key,
                retry,
                self.MALFORMED_TOOL_CALL_RETRIES,
            )
            output, context_id, answered, snapshot = await self._run_turn(
                agent_key, TOOL_CALL_CORRECTION, context_path, context_id, **options
            )
            options["instruction_snapshot"] = snapshot
        return output

    def _turn_task(self, message: Optional[str], interrupted: Optional[Interruption]) -> str:
        """The user's request this turn works on, as the interruption record keeps it."""
        if message is None:
            return interrupted.task
        text = self._policy_message_text(message).strip()
        if interrupted is None:
            return text
        return f"{interrupted.task}\n\nThen the user wrote:\n{text}"

    @staticmethod
    def _resumed_input(
        agent_input: AgentInput, resumed: Interruption, message: Optional[str]
    ) -> Union[str, List[Any]]:
        """The model's input for a turn that resumes *resumed*."""
        if message is None:
            return resumed.resume_input()
        if agent_input.is_text:
            return resumed.resume_input(agent_input.items)
        # A message with images: the note goes in front of its own parts.
        first = dict(agent_input.items[0])
        note = {"type": "input_text", "text": resumed.resume_input("")}
        first["content"] = [note, *(first.get("content") or [])]
        return [first, *agent_input.items[1:]]

    def _record_interruption(
        self,
        *,
        context_id: str,
        agent_key: str,
        task: str,
        reason: StopReason,
        detail: str,
        progress: "RunProgress",
        turn_id: Optional[str],
        images: Optional[List[str]] = None,
        partial_answer: str = "",
    ) -> Interruption:
        """Store why the turn stopped and what was in progress; return the record.

        Runs on every early end, including a cancelled task, so it never awaits
        and never raises: a failure to store is logged, and the caller's own
        outcome - an answer, an error, a cancellation - goes on.
        """
        items = list(getattr(progress.result, "new_items", None) or [])
        interruption = Interruption(
            reason=reason,
            task=task,
            agent=agent_key,
            detail=detail,
            in_flight=progress.ledger.in_flight,
            completed=progress.ledger.completed or completed_names(items),
            last_text=last_message_text(items),
        )
        try:
            self.context_manager.append_message_to(
                context_id,
                "assistant",
                with_images(self._interruption_text(interruption, partial_answer), images or []),
                interruption.message_metadata(context_id=context_id, turn_id=turn_id),
            )
            self.journal.update_pending_run(
                agent_key=agent_key,
                active_context_id=context_id,
                input_preview=progress.input_preview,
                status="interrupted",
                retry_count=progress.attempt,
                last_error=detail or None,
            )
            progress.recorded_failure = True
        except Exception:
            logger.exception("Could not record the interruption of %s in %s", agent_key, context_id)
        logger.warning(
            "Turn of %s in %s interrupted: %s %s", agent_key, context_id, reason.value, detail
        )
        return interruption

    @staticmethod
    def _interruption_text(interruption: Interruption, partial_answer: str) -> str:
        """What a turn says when it is interrupted: the answer it had already
        written, else the summary of what it had done.

        A Stop mid-answer keeps the partial text as the turn's message - the
        same words the page is streaming, stored with the mark of the stop -
        so a reload, a reconcile or a resume finds them instead of a blank or
        a summary that repeats them; before a first word the summary stands.
        """
        if partial_answer.strip():
            return partial_answer.strip()
        return interruption.summary()

    async def _run_turn(
        self,
        agent_key: str,
        message: Optional[str],
        context_path: Optional[str],
        context_id: Optional[str],
        *,
        stream: bool,
        user_id: Optional[str],
        stream_observer: Optional[Any],
        use_active_context: bool = False,
        turn_id: Optional[str] = None,
        edit_of: Optional[str] = None,
        model_override: Optional[Any] = None,
        orchestrate_override: Optional[Any] = None,
        chain_override: Optional[Any] = None,
        tool_overrides: Optional[Any] = None,
        instruction_snapshot: Any = _SNAPSHOT_NOT_TAKEN,
    ) -> Tuple[str, str, bool, Optional[ProjectInstructionsSnapshot]]:
        """One request and answer of the conversation.

        Returns (answer, context id, answered, snapshot): ``answered`` is
        False when the text is the summary of an interruption rather than
        the agent's answer. Снимок инструкций проекта пинится на ход и
        возвращается вызывающему, чтобы повтор с коррекцией шёл с тем же.

        ``message`` None is Continue. Either way, when the conversation ends
        with an interruption this turn resumes it (core.interruption).

        Once the turn's request is stored, the conversation always says how the
        turn ended: its answer, or an interruption record - timeout, turn limit,
        model error, provider failure, Stop (graceful or a cancelled task).
        """
        observer = stream_observer or self._stream_observer
        shown_message = message if message is not None else CONTINUE_TEXT
        execution = AgentExecution(
            agent_name=agent_key,
            start_time=time.time(),
            input_message=shown_message,
            # The same id this turn's messages carry: the run and its answer
            # are joined by an explicit key, never by guessing.
            turn_id=turn_id,
        )
        progress = RunProgress(input_preview=safe_preview(shown_message, max_length=700))
        control = RunControl()
        # Images an image model generates during the turn: shown as they come,
        # stored with the answer (core.generated_images).
        generated = ImageCollector(on_image=getattr(observer, "handle_generated_image", None))
        active_context_id: Optional[str] = None
        task = ""
        stored = False  # the turn's request is in the conversation
        # The answer fragments the current attempt has rendered: what the
        # page is showing if the run stops mid-answer, and what the turn then
        # keeps as its last message (see _record_interruption).
        streamed: List[str] = []
        session_log = None
        binding = None
        run_ctx: Optional[GridRunContext] = None
        lease_keeper = None
        # How this turn ended, for the tasks it claimed: only an answer makes
        # it "completed"; every early end sets its own reason.
        ending = "error"
        try:
            active_context_id = self._open_context(context_id, use_active_context)
            # Everything this turn and the tasks it starts write without naming
            # a conversation goes into this one, whatever other turns activate.
            binding = self.context_manager.bind(active_context_id)
            execution.context_id = active_context_id
            # The revision gate runs here - after the conversation is known and
            # before anything leaves this process (no model call, no tool, no
            # journal write). Every entry point shares this turn core: web chat,
            # lazy agents, the CLI, Continue and a retried attempt alike.
            await asyncio.to_thread(admit_turn, self.context_manager, active_context_id, self.config)
            continuing = context_id is not None or use_active_context
            # Turns of a conversation start only here, one at a time, so a run
            # record that still says "running" was left by a process that ended.
            self.context_manager.recover_abandoned_turn(active_context_id)
            interrupted = self.context_manager.pending_interruption(active_context_id)
            if interrupted is not None and interrupted.agent and interrupted.agent != agent_key:
                # Only its own agent can resume it: the finished steps are in
                # that agent's session. Another agent's turn leaves it behind.
                interrupted = None
            if message is None and interrupted is None:
                raise AgentError("This conversation has no interrupted turn of this agent to continue.")
            task = self._turn_task(message, interrupted)
            # The trusted task includes the bounded user-authored conversation,
            # not only a context-free follow-up such as "commit" or "continue".
            # Continue is judged against the request it continues.
            action_state = self._action_state(
                self._policy_task(message if message is not None else interrupted.task, active_context_id),
                context_id=active_context_id,
                observer=observer,
            )
            session_log = self._record_invocation(agent_key, active_context_id, user_id, shown_message)
            user_id = user_id or self.context_manager.get_metadata("user_id", context_id=active_context_id)

            # Строгий manual-выбор чата: override пробрасывается и в повторы
            # за битыми tool-call-ами (_run_turn_with_corrections держит options).
            agent = await self.create_agent(
                agent_key,
                context_path,
                model_override=model_override,
                # Manual всегда главнее: замороженная цепочка — только для Auto.
                chain_override=chain_override if model_override is None else None,
            )
            # Отдельный экземпляр на ход ДО установки инструкций (и до
            # преамбулы): снимок проекта этого чата не должен оказаться
            # на общем кешированном агенте других чатов.
            agent = self._per_turn_agent(agent)
            self._report_skipped_models(observer, getattr(agent, "_grid_skipped_models", None))
            agent_config = self.config.get_agent(agent_key)
            agent_input = (
                parse_agent_input(message) if message is not None
                else AgentInput(CONTINUE_TEXT, multimodal=False)
            )

            # Снимок инструкций проекта берём один раз на ход здесь, по
            # доверенной привязке корневого чата; на повторе с коррекцией
            # вызывающий передаёт уже взятый (пин между попытками).
            project_snapshot = (
                self.project_instructions_snapshot_for(active_context_id)
                if instruction_snapshot is _SNAPSHOT_NOT_TAKEN
                else coerce_snapshot(instruction_snapshot)
            )

            run_ctx = GridRunContext(
                factory=self,
                context_id=active_context_id,
                user_id=user_id,
                agent_id=agent_key,
                container_id=self.container_id,
                action_state=action_state,
                stream_observer=observer,
                run_control=control,
                # The turn is a run of its own: a task its model claims belongs
                # to it, and is settled when the turn ends (core.tracker_lifecycle).
                run_id=new_run_id("turn"),
                # Предпочтение orchestrate чата: наследует и вложенный orchestrate.
                orchestrate_model_override=orchestrate_override,
                # Снимок generic tool_settings хода (тот же снимок, что очередь).
                tool_overrides={
                    k: (dict(v) if isinstance(v, dict) else v)
                    for k, v in (tool_overrides or {}).items()
                },
                # Пин инструкций проекта ставится ДО преамбулы: autorun и
                # init-подготовки этого хода, а также всё дерево потомков,
                # компилируют секции из того же снимка, а не спрашивают хост.
                project_instructions_snapshot=project_snapshot,
                # Система корневого хода (от фабрики, ставит хост при сборке).
                system_key=system_key_of_factory(self),
            )
            # Keep the tasks this turn claims live through a long model run;
            # the finally stops it before settling them.
            lease_keeper = start_lease_keeper(run_ctx)
            control.action_state = action_state
            preamble = await self._auto_run_preamble(
                agent_key,
                agent_config,
                agent,
                run_ctx,
                user_message=message if message is not None and agent_input.is_text else "",
            )

            # History reaches the model through the agent's SDK session: every
            # message, tool call and tool result, images included.
            session = self._get_agent_session(agent_key, active_context_id)
            # A legacy session may still hold answers or tool results with
            # the service footer; the model never reads it back.
            await self._strip_legacy_context_footers(session)
            # An agent that joins this conversation gets the stored dialogue in
            # its session, so history survives past the turn it joins on.
            seeded = await self._seed_session(session, active_context_id, agent_key)
            # Past the threshold, the session is summarized before the turn adds to it.
            self._report_compaction(observer, await self.compact_session(agent_key, active_context_id))
            # Where this turn starts in the agent's session: a branch forked at
            # this turn's message copies the session up to here (fork_conversation);
            # taken after seeding, so a branch carries the history the agent joined with.
            started = await fast(session, "acount_items")
            if started is None:
                started = len(await session.get_items())
            session_mark = {
                "agent": agent_key,
                "items": started,
                "epoch": self._session_epoch(active_context_id, agent_key),
            }
            # A transcript in the prompt only when the session could not take
            # the history: nothing stored to seed an empty session with.
            include_transcript = (
                continuing and not seeded and not await session.get_items(limit=1)
            )
            # What memory knows about this request, picked by meaning (core.factory.memory).
            memory_section = await self.memory_prompt_section(active_context_id, message)
            # Инструкции проекта владельца: компиляция пина этого хода
            # (снимок взят выше, у хоста второй раз не спрашиваем).
            project_instructions = (
                project_snapshot.render_root() if project_snapshot is not None else None
            )
            agent.instructions = self._prepare_instructions(
                agent_key, context_path, include_transcript, memory_section=memory_section,
                project_instructions=project_instructions,
            )

            # Claimed right before the request is stored, after the last await,
            # so an interruption is continued by exactly one turn.
            resumed = (
                self.context_manager.take_interruption(active_context_id)
                if interrupted is not None
                else None
            )
            if message is None and resumed is None:
                raise AgentError("The interrupted turn was already continued.")
            run_input: Union[str, List[Any]] = (
                self._resumed_input(agent_input, resumed, message)
                if resumed is not None
                else agent_input.items
            )
            # Messages other agents exchanged with the user since this agent's
            # last turn: its session never saw them. An agent new to the
            # conversation was seeded with the dialogue itself, so neither
            # the transcript nor this block is added for it.
            missed = (
                ""
                if include_transcript or seeded
                else self._missed_exchange(active_context_id, agent_key)
            )
            notes = "\n\n".join(part for part in (preamble, missed) if part)
            if notes and isinstance(run_input, str):
                run_input = f"{notes}\n\n[Current user request]\n\n{run_input}"
            if message is None:
                self.context_manager.append_message_to(
                    active_context_id,
                    "user",
                    CONTINUE_TEXT,
                    metadata={
                        "context_id": active_context_id,
                        "agent": agent_key,
                        "type": CONTINUATION_TYPE,
                        "turn_id": turn_id,
                        "session_mark": session_mark,
                    },
                )
            else:
                extra = {"session_mark": session_mark}
                if edit_of:
                    extra["edit_of"] = edit_of
                self._add_user_message(message, agent_input, agent_key, active_context_id, turn_id, extra)
            stored = True

            run_ctx.session = session
            run_ctx.metadata = self.context_manager.get_all_metadata(context_id=active_context_id)
            progress.input_preview = safe_preview(run_input, max_length=700)
            self.journal.update_pending_run(
                agent_key=agent_key,
                active_context_id=active_context_id,
                input_preview=progress.input_preview,
                status="running",
                clear_tool_events=True,
                task=task,
                turn_id=turn_id,
            )
            # Graceful Stop needs a streamed run: it ends the stream after a step.
            if stream:
                self._run_controls[active_context_id] = control
            answered = True
            try:
                with collecting(generated):
                    output, result = await self._run_with_retries(
                        agent,
                        agent_key,
                        run_input,
                        run_ctx,
                        session,
                        stream=stream,
                        observer=observer,
                        progress=progress,
                        streamed=streamed,
                    )
            except TurnStopped as stop:
                ending = outcome_for_stop(stop.reason)
                interruption = self._record_interruption(
                    context_id=active_context_id,
                    agent_key=agent_key,
                    task=task,
                    reason=stop.reason,
                    detail=stop.detail,
                    progress=progress,
                    turn_id=turn_id,
                    images=generated.images,
                    partial_answer="".join(streamed),
                )
                output, result, answered = self._interruption_text(interruption, "".join(streamed)), progress.result, False

            if answered:
                ending = "completed"
            if answered:
                self.context_manager.append_message_to(
                    active_context_id,
                    "assistant",
                    with_images(output, generated.images),
                    metadata={
                        "context_id": active_context_id,
                        "agent": agent_key,
                        "type": "agent_response",
                        "turn_id": turn_id,
                    },
                )
            if answered:
                # Not only at compaction: what the turn settled lands in memory, in the
                # background - a model writes it, and the answer need not wait for that.
                self.remember_turn_later(active_context_id, message, output, agent_key)
            execution.end_time = time.time()
            execution.output = output
            execution.tools_used = [
                name
                for item in getattr(result, "new_items", None) or []
                if getattr(item, "type", "") == "tool_call_item"
                and (name := tool_event_info(item).get("tool_name"))
            ]
            self.context_manager.add_execution(execution, context_id=active_context_id)
            self.journal.record_event(
                event_type="attempt_completed",
                output=output,
                extra={"retry_count": progress.attempt},
                context_id=active_context_id,
            )
            if answered:
                self.journal.update_pending_run(
                    agent_key=agent_key,
                    active_context_id=active_context_id,
                    input_preview=progress.input_preview,
                    status="completed",
                    retry_count=progress.attempt,
                )
            Logger("agent_factory").log_verbose(f"FULL RESPONSE: {agent_key}", output)
            return output, active_context_id, answered, project_snapshot
        except asyncio.CancelledError as cancelled:
            # The hard Stop, or the process shutting down: the task is cancelled
            # wherever it was. Record it and let the cancellation go on.
            ending = "cancelled"
            if stored:
                self._record_interruption(
                    context_id=active_context_id,
                    agent_key=agent_key,
                    task=task,
                    reason=cancel_reason(cancelled),
                    detail=cancel_detail(cancelled),
                    progress=progress,
                    turn_id=turn_id,
                    images=generated.images,
                    partial_answer="".join(streamed),
                )
            raise
        except ContextCompatibilityError:
            # The conversation was refused before the turn ran: nothing left
            # this process, so there is no execution and no journal entry to
            # record - only the refusal itself.
            raise
        except Exception as exc:
            execution.end_time = time.time()
            execution.error = str(exc)
            if stored:
                self._record_interruption(
                    context_id=active_context_id,
                    agent_key=agent_key,
                    task=task,
                    reason=StopReason.ERROR,
                    detail=str(exc),
                    progress=progress,
                    turn_id=turn_id,
                    images=generated.images,
                    partial_answer="".join(streamed),
                )
            if not progress.recorded_failure:
                try:
                    self.journal.update_pending_run(
                        agent_key=agent_key,
                        active_context_id=active_context_id,
                        input_preview=progress.input_preview,
                        status="failed",
                        retry_count=progress.attempt,
                        last_error=safe_preview(str(exc), max_length=700),
                    )
                    self.journal.record_event(
                        event_type="execution_failed",
                        output=str(exc),
                        extra={"exception_type": type(exc).__name__},
                        context_id=active_context_id,
                    )
                except Exception:
                    logger.debug("Failed to persist pending run failure state", exc_info=True)
            if active_context_id is not None:
                self.context_manager.add_execution(execution, context_id=active_context_id)
            raise
        finally:
            if active_context_id is not None and self._run_controls.get(active_context_id) is control:
                del self._run_controls[active_context_id]
            # Messages sent during the turn that no model call read go back.
            control.steering.hand_back()
            Logger.deactivate_session_log(session_log)
            if active_context_id is not None:
                # The devices the turn used are free again for the user's other chats.
                from core.devices.hub import hub as device_hub

                device_hub().release(active_context_id)
            # The tasks this turn claimed now say how it ended - an answer, a
            # stop, a timeout, a cancellation - never "running" forever.
            if lease_keeper is not None:
                lease_keeper.stop()
            settle_task_bindings(run_ctx, ending, _ending_detail(ending))
            if binding is not None:
                self.context_manager.unbind(binding)
