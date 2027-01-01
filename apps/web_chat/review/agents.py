"""The review agents at work: the context-review system on one review's workbench.

The analysis of a review is a conversation with the reviewer agent
(examples/context-review), kept in that review's workbench
(web_chat.review.workbench) together with the agents' SDK sessions, so no
review sees another's. An admin starts it and asks follow-up questions on the review
page; each question is one turn, run in the background while the page polls
:meth:`ReviewAgents.state`.

One turn runs at a time per review, and at most ``max_running`` across the
server: the agents use the operator's model keys. The first turn moves a new
review to ``in_review``; a turn that leaves proposals moves it to
``proposed``, and so does one that leaves a preliminary report
(``save_triage_report``). The agents read the workbench, write proposals and
one report, nothing else (examples/context-review/config.yaml).

Nothing about the system, its agent or its models is hardcoded here: the
deployment's review policy names the config, the agent and how many turns may
run, and the models come from that config's own catalog. When they do not
resolve - a fresh install whose catalog has moved on - the triage agents
borrow the main system's default model and provider, and every call spends the
operator's own key (``deployment.operator_credentials``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Optional

from core.context import ContextManager
from web_chat.review.evidence import PROJECT_ROOT
from web_chat.review.store import ReviewStore
from web_chat.review.workbench import Workbench

logger = logging.getLogger("grid.web_chat.review.agents")

CONFIG_PATH = PROJECT_ROOT / "examples" / "context-review" / "config.yaml"
AGENT = "reviewer"
#: The conversation's id inside its workbench's own ContextManager.
CONVERSATION = "review"
#: Used when neither the admin nor the policy names the opening message.
DEFAULT_FIRST_REQUEST = (
    "Разбери этот случай по материалам case/ и source/ и запиши предварительный "
    "отчёт через save_triage_report."
)


class AnalysisBusy(RuntimeError):
    """A turn of this review's analysis is running already."""


class ReviewProgress:
    """Bounded activity summary for the polling view; no tool arguments or outputs."""

    def __init__(self):
        self.tool_calls = 0
        self.last_event = "Waiting for model"
        self.updated_at = time.time()

    def handle_event(self, event, *, agent_key=None):
        from core.run_stream import is_output_delta, tool_event_info
        name = getattr(event, "name", None)
        if name in {"tool_called", "tool_output"}:
            tool = tool_event_info(event.item).get("tool_name") or "tool"
            if name == "tool_called":
                self.tool_calls += 1
            self.last_event = f"{agent_key or AGENT}: {tool} — {'started' if name == 'tool_called' else 'finished'}"
            self.updated_at = time.time()
        data = getattr(event, "data", None)
        if data is not None:
            self.updated_at = time.time()
            if is_output_delta(getattr(data, "type", None)):
                self.last_event = f"{agent_key or AGENT}: writing response"
                return getattr(data, "delta", None)
        return None

    def snapshot(self):
        return {"tool_calls": self.tool_calls, "last_event": self.last_event, "updated_at": self.updated_at}


class ReviewAgents:
    """Runs and records the analysis of reviews."""

    def __init__(
        self,
        store: ReviewStore,
        root: Path,
        *,
        config_path: Path = CONFIG_PATH,
        agent: str = AGENT,
        max_running: int = 2,
        policy: Optional[Callable[[], Any]] = None,
        credentials_factory: Optional[Callable[[], Any]] = None,
        default_config_getter: Optional[Callable[[], Any]] = None,
        build_factory: Optional[Callable[[Workbench, ContextManager], Any]] = None,
    ) -> None:
        """*root* holds the workbenches (``root/work/<id>``) and the agents'
        logs; *build_factory* makes the AgentFactory of one turn (tests).

        *policy* is the deployment's ReviewPolicy, read at every turn: it names
        the config and the agent and says whether a filed review is analysed at
        once. *credentials_factory* returns the operator's own keys
        (``core.credentials.OperatorCredentials``), so the agents spend the
        admin's key and never a user's plan. *default_config_getter* returns the
        main system's Config, whose default model the triage agents adopt when
        the review config's own models do not resolve."""
        self.store = store
        self.root = root
        self._config_path = config_path
        self._agent = agent
        self._policy = policy
        self._credentials_factory = credentials_factory
        self._default_config_getter = default_config_getter
        self._slots = asyncio.Semaphore(max_running)
        self._build_factory = build_factory or self._agent_factory
        self._turns: dict[str, asyncio.Task] = {}
        self._errors: dict[str, str] = {}
        self._progress: dict[str, ReviewProgress] = {}
        self._asking = asyncio.Lock()

    def workbench(self, review_id: str) -> Workbench:
        if not review_id.isalnum():
            raise ValueError(f"Not a review id: {review_id!r}")
        return Workbench(self.root / "work" / review_id)

    def running(self, review_id: str) -> bool:
        turn = self._turns.get(review_id)
        return turn is not None and not turn.done()

    @property
    def busy(self) -> bool:
        return self._asking.locked() or any(not task.done() for task in self._turns.values())

    async def ask(self, review_id: str, message: Optional[str] = None) -> None:
        """Start a turn of *review_id*'s analysis; the first by default asks for the review.

        Raises LookupError for an unknown review and AnalysisBusy while a turn runs.
        """
        # One ask at a time: preparing the workbench awaits, and a second ask in
        # between would otherwise start a second turn of the same review.
        async with self._asking:
            await self._ask(review_id, message)

    def autostart(self, review_id: str) -> None:
        """Analyse a freshly filed review in the background, without an admin's click.

        Never raises and never blocks the filing: a review already being
        analysed, an unknown id or a server without a running loop just leaves
        the analysis to an admin."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._autostart(review_id), name=f"review-autostart-{review_id}")

    async def _autostart(self, review_id: str) -> None:
        try:
            await self.ask(review_id)
        except (AnalysisBusy, LookupError):
            return
        except Exception:  # noqa: BLE001 - a background task must not die silently
            logger.exception("Review %s: the automatic analysis could not be started", review_id)

    async def _ask(self, review_id: str, message: Optional[str]) -> None:
        if self.running(review_id):
            raise AnalysisBusy("The review agents are still working on this review.")
        review = self.store.get(review_id)
        if review is None:
            raise LookupError("Review not found")
        workbench = self.workbench(review_id)
        if not workbench.ready:
            evidence = self.store.evidence(review_id) or {}
            await asyncio.to_thread(workbench.prepare, review.to_dict(), evidence)
        if review.status == "new":
            self.store.set_status(review_id, "in_review")
        self._errors.pop(review_id, None)
        self._progress[review_id] = ReviewProgress()
        self._turns[review_id] = asyncio.get_running_loop().create_task(
            self._turn(review_id, workbench, (message or "").strip() or self._opening()),
            name=f"review-{review_id}",
        )

    def _opening(self) -> str:
        """The first message of a filed review: the policy's, if it names one."""
        if self._policy is not None:
            try:
                configured = (self._policy().first_request or "").strip()
            except Exception:  # noqa: BLE001 - a broken policy falls back to the default
                configured = ""
            if configured:
                return configured
        return DEFAULT_FIRST_REQUEST

    def state(self, review_id: str) -> dict[str, Any]:
        """The analysis as the page shows it: the conversation, proposals, whether a turn runs."""
        workbench = self.workbench(review_id)
        return {
            "running": self.running(review_id),
            "error": self._errors.get(review_id),
            "progress": self._progress[review_id].snapshot() if review_id in self._progress else None,
            "messages": _conversation(workbench.root / "conversation.json"),
            "proposals": workbench.proposals(),
            "report": workbench.report(),
        }

    async def close(self) -> None:
        turns = [turn for turn in self._turns.values() if not turn.done()]
        for turn in turns:
            turn.cancel()
        await asyncio.gather(*turns, return_exceptions=True)

    # -- one turn --------------------------------------------------------------------
    async def _turn(self, review_id: str, workbench: Workbench, message: str) -> None:
        proposed_before = len(workbench.proposals())
        async with self._slots:
            manager = ContextManager(persist_path=str(workbench.root / "conversation.json"))
            manager.ensure_context(CONVERSATION)
            factory = self._build_factory(workbench, manager)
            try:
                await factory.run_agent(self._agent, message, context_id=CONVERSATION,
                                        stream=True, stream_observer=self._progress[review_id])
                interruption = manager.pending_interruption(CONVERSATION)
                if interruption is not None:
                    self._errors[review_id] = interruption.summary()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Review %s: the analysis turn failed", review_id)
                self._errors[review_id] = f"{type(exc).__name__}: {exc}"
            finally:
                await factory.cleanup()
        # A turn that left a change or a preliminary report is ready for the admins.
        if len(workbench.proposals()) > proposed_before or workbench.report() is not None:
            self.store.set_status(review_id, "proposed")

    def _agent_factory(self, workbench: Workbench, manager: ContextManager) -> Any:
        from core.agent_factory import AgentFactory
        from core.config.config import Config
        from core.model_access import ModelAccess

        config = Config(str(self._config_file()), str(workbench.root))
        self._adopt_operator_models(config)
        credentials = None
        if self._credentials_factory is not None:
            try:
                credentials = self._credentials_factory()
            except Exception:  # noqa: BLE001 - the environment may still hold the key
                logger.exception("The operator's credentials are not readable; the triage agents use the environment")
        return AgentFactory(
            config=config,
            working_directory=str(workbench.root),
            context_manager=manager,
            # In the workbench: the session id is the same for every review
            # (agent and conversation are), so one store for all would mix them.
            session_db_path=str(workbench.root / "agent_sessions.db"),
            logs_directory=str(self.root / "logs"),
            # The agents spend the operator's key, never a user's plan.
            model_access=ModelAccess(credentials=credentials) if credentials is not None else None,
        )

    # -- what the agents run on --------------------------------------------------------
    def _config_file(self) -> Path:
        """The system config the triage agents run: the policy's, else the default."""
        configured = ""
        if self._policy is not None:
            try:
                configured = self._policy().config or ""
            except Exception:  # noqa: BLE001 - a broken policy falls back to the default config
                configured = ""
        if not configured:
            return self._config_path
        path = Path(configured).expanduser()
        return path if path.is_absolute() else PROJECT_ROOT / path

    def _review_config_is_operator_owned(self) -> bool:
        """Whether the operator keeps their own copy of the review config (core.user_config)."""
        try:
            from core import user_config
        except Exception:  # noqa: BLE001
            return False
        overlay = user_config.overlay_for(self._config_file())
        return bool(overlay is not None and overlay.exists())

    def _adopt_operator_models(self, config: Any) -> None:
        """Run the triage agent on the main system's model when its own do not resolve.

        Nothing is adopted while the review config's models and providers (its
        catalog or the operator's overlay of it) resolve, so an operator who
        chose a model for the triage agents keeps it. Otherwise the main
        system's default agent's chain is copied in - the very model the admin's
        own system runs, spent on the operator's key."""
        if self._default_config_getter is None or self._review_config_is_operator_owned():
            return
        try:
            base = self._default_config_getter()
        except Exception:  # noqa: BLE001
            logger.exception("The main system's config is not readable; the triage agents keep their own models")
            return
        if base is None or getattr(base, "config", None) is None:
            return
        base_config, triage = base.config, config.config
        definition = triage.agents.get(self._agent)
        if definition is None or any(_model_ready(triage, key) for key in definition.model_keys()):
            return
        base_agent = base_config.settings.default_agent
        base_definition = base_config.agents.get(base_agent)
        if base_definition is None:
            return
        adopted = []
        for key in base_definition.model_keys():
            model = base_config.models.get(key)
            if model is None:
                continue
            if key not in triage.models:
                triage.models[key] = model.model_copy(deep=True)
            provider = getattr(model, "provider", "")
            if provider and provider not in triage.providers and provider in base_config.providers:
                triage.providers[provider] = base_config.providers[provider].model_copy(deep=True)
            if _model_ready(triage, key):
                adopted.append(key)
        if not adopted:
            logger.warning("No model of %s resolves for the triage agents; they keep %s", base_agent, definition.model)
            return
        definition.model = adopted[0] if len(adopted) == 1 else adopted
        logger.info("The triage agents run on %s, the model of %s", ", ".join(adopted), base_agent)


def _model_ready(config: Any, key: str) -> bool:
    """Whether model *key* resolves in *config* with a provider it knows."""
    model = config.models.get(key)
    if model is None:
        return False
    provider = getattr(model, "provider", "")
    return not provider or provider in config.providers


def _conversation(path: Path) -> list[dict[str, Any]]:
    """The analysis conversation, read from its file without opening a
    ContextManager (that could write the file a running turn is writing)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    history = ((data.get("contexts") or {}).get(CONVERSATION) or {}).get("conversation_history") or []
    return [
        {"role": message.get("role"), "content": _text(message.get("content")), "timestamp": message.get("timestamp")}
        for message in history
        if message.get("role") in ("user", "assistant") and (message.get("metadata") or {}).get("kind") != "tool_result"
    ]


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = (part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") in ("text", "input_text"))
        return "\n".join(parts)
    return ""
