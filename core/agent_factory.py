"""The factory that builds and runs Grid's agents.

AgentFactory reads a system's config and gives out its agents - models,
tools, MCP servers, instructions - and runs conversation turns with them. Its
parts live in core.factory (see there): the objects it holds (models, MCP
servers, the run journal) and the behaviour mixed into it (turns, tools,
auto-run tools, the policy wiring). This module keeps what ties them
together: construction, the agent builders, caches and the context API.
"""

import json
import logging
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

import agents
from agents import Agent, SQLiteSession
from dotenv import load_dotenv

from core import sdk_patches
from core.application.agent_runtime_support import AgentRuntimeSupport
from core.compact import AutoCompactTrackingState
from core.config.config import Config
from core.credentials import CredentialError
from core.conversation.context import ContextManager
from core.factory.auto_run import AutoRunTools, PreparationFailed
from core.factory.journal import RunJournal
from core.factory.mcp import McpServers
from core.factory.memory import MemoryUpkeep
from core.factory.models import ModelProvider
from core.factory.execution import ExecutionTargets
from core.factory.policy import PolicyWiring
from core.factory.run_context import (
    AutoRunToolContext,
    GridRunContext,
    layered_compact,
    with_images,
)
from core.factory.sessions import SessionUpkeep
from core.factory.tools import ToolAssembly
from core.factory.turns import TOOL_CALL_CORRECTION, TurnRunner
from core import key_health
from core.conversation.instruction_snapshot import (
    append_section,
    child_section_of_context,
    refreshed_snapshot_of_context,
    system_key_of_context,
    system_key_of_factory,
)
from core.models.fallback_model import FallbackModel, ModelCandidate
from core.interruption import RunControl
from core.managers.session_manager import FileSQLiteSession
from core.models.model_access import ModelAccess, ModelNotInPlan
from core.run_stream import ConsoleStreamObserver, StreamObserver
from core.system_access import is_cross_system_tool
from core.tracing.config import ImmediateTraceProcessor, get_tracing_config
from utils.exceptions import AgentError, ConfigError

#: What callers import from here; the parts live in core.factory.
__all__ = [
    "AgentFactory",
    "AutoRunToolContext",
    "ConsoleStreamObserver",
    "GridRunContext",
    "TOOL_CALL_CORRECTION",
    "layered_compact",
    "with_images",
]

sdk_patches.install()


def _load_env() -> None:
    """Read the environment files; an unreadable one is skipped, not fatal.

    The checkout's ``.env`` is what the machine was set up with. The operator's
    own ``~/.grid/.env`` wins over it (core.user_config), so the keys a running
    server uses do not depend on the working tree being where it was.
    """
    try:
        load_dotenv()
        from core import user_config

        layer = user_config.user_env_file()
        if layer.is_file():
            load_dotenv(layer, override=True)
    except PermissionError as exc:
        logging.getLogger("grid.agent_factory").warning(".env is not readable, skipped: %s", exc)


_load_env()
tracing_config = get_tracing_config()


logger = logging.getLogger("grid.agent_factory")

#: Project and chat memories a factory keeps open at once (AgentFactory.level_memory_manager).
LEVEL_MANAGERS = 32
verbose_logger = logging.getLogger("grid.verbose")
_TRACING_CONFIGURED = False
_TRACING_CONFIG_LOCK = threading.Lock()


def __getattr__(name: str) -> Any:
    """``core.agent_factory.Runner`` is the SDK's Runner as it is now (patched
    or not): runs resolve it at call time (core.factory.run_context.get_runner)."""
    if name == "Runner":
        return getattr(agents, "Runner")
    raise AttributeError(name)


class AgentFactory(
    TurnRunner, SessionUpkeep, MemoryUpkeep, ToolAssembly, AutoRunTools, PolicyWiring, ExecutionTargets
):
    """Builds a system's agents and runs its conversation turns.

    One factory per system config. It caches the agents it built, keeps each
    agent's SDK session per conversation, and shares one context manager with
    the other factories of a web space, so a conversation survives routing.
    """

    #: The workspace whose memory the agents keep; None: the working directory.
    memory_root: Optional[str] = None
    #: The file that memory lives in, outside the workspace (web_chat.space);
    #: None: the config's ``memory.storage_path`` inside it.
    memory_db: Optional[str] = None
    #: Spaces the agents reach besides the working directory, agent path -> host
    #: directory (utils.path_utils.extra_roots). Replaced, never changed in place.
    extra_roots: Dict[str, str] = {}
    #: The tracker the beads tools use by default (tools.beads_tools); None: the working directory.
    tracker_directory: Optional[str] = None
    #: The memory levels a chat has besides the user's (core.factory.memory):
    #: ``memory_scopes(context_id)`` -> {"chat": key, "project": key}. None: the user's only.
    memory_scopes: Optional[Callable[[Optional[str]], Dict[str, str]]] = None
    #: Снимок инструкций проекта владельца на ход: ``project_instructions_snapshot(context_id)``
    #: -> {"revision", "user_text", "agent_text"} | None. Ставит только хост
    #: (web_chat.space); None: секция в промпт не добавляется (гости, CLI).
    project_instructions_snapshot: Optional[Callable[[Optional[str]], Optional[Dict[str, Any]]]] = None
    #: Ключ системы этой фабрики (ставит хост при сборке — SystemRegistry/space,
    #: никогда аргумент модели): доверенная идентичность для явной аудитории
    #: правил проекта при дочерней доставке.
    system_key: Optional[str] = None
    #: Предложение агента по замене агентского блока проекта; ставит хост,
    #: автор строит хост. None: инструмент предложения недоступен.
    project_instructions_propose: Optional[Callable[..., Dict[str, Any]]] = None
    #: Точечное предложение агента (create/update/archive одного правила
    #: реестра); ставит хост, автор строит хост. None: точечные предложения
    #: недоступны, остаётся прежний whole-block путь выше.
    project_instructions_propose_rule: Optional[Callable[..., Dict[str, Any]]] = None
    #: Приёмник наблюдаемости доставки инструкций проекта: словарь только с
    #: метаданными включения секции в запрос (без текстов правил). Ставит
    #: только хост (web_chat.space, владелецское хранилище); None: событие
    #: уходит одной metadata-строкой в серверный лог, а не в трейс чата.
    project_instructions_delivery_sink: Optional[Callable[[Dict[str, Any]], None]] = None
    #: Protected-mode GRC2 codec for memory content/payload (None = legacy plaintext).
    memory_codec: Any = None
    #: Protected-mode GRC2 codec for agent SDK sessions (None = legacy plaintext).
    session_codec: Any = None

    def get_memory_manager(self):
        """Lazily share one host-bound memory manager across tools and runtime.

        None when the system's config leaves ``memory.enabled`` off.
        """
        with self._memory_lock:
            if not self.config.get_memory_config().enabled:
                return None
            return self._workspace_memory(force=False)

    def get_workspace_memory_manager(self):
        """The memory of this factory's workspace, even where ``memory.enabled`` is off.

        The memory tools, the turn hook and the web chat's memory panel all use it, so
        one ``.grid/memory.sqlite`` and one namespace (workspace + the configured tenant,
        never the system's key) serve everything that writes or shows memory. With
        ``memory.enabled`` on it is the very manager of :meth:`get_memory_manager`.
        """
        with self._memory_lock:
            return self._workspace_memory(force=True)

    def level_memory_manager(self, level: str, key: str, *, force: bool = False):
        """The memory of one level beside the user's - a project's, a chat's - in
        the same file, under a namespace of its own: ``<tenant>:<level>:<key>``.
        None where the user's memory is off (``force`` as in :meth:`get_workspace_memory_manager`)."""
        if not force and not self.config.get_memory_config().enabled:
            return None
        root = str(Path(self.memory_root or self.config.get_working_directory()).resolve())
        tenant = f"{self._memory_tenant or self.config.get_memory_config().tenant_id}:{level}:{key}"
        with self._memory_lock:
            managers = self.__dict__.setdefault("_level_managers", OrderedDict())
            cached = managers.get((root, tenant))
            if cached is not None:
                managers.move_to_end((root, tenant))
                return cached
            manager = self.config.create_memory_manager(
                tenant_id=tenant, force=True, root=self.memory_root, db_path=self.memory_db,
                codec=self.memory_codec)
            managers[(root, tenant)] = manager
            # A factory shared by many chats keeps the memories of the latest ones open.
            while len(managers) > LEVEL_MANAGERS:
                _key, old = managers.popitem(last=False)
                old.close()
            return manager

    def _workspace_memory(self, *, force: bool):
        # A chat with a space of its own remembers in its user's space (memory_root).
        root = str(Path(self.memory_root or self.config.get_working_directory()).resolve())
        if self._memory_manager is not None and root != getattr(self, "_memory_workspace", root):
            self._memory_manager.close()
            self._memory_manager = None
        if self._memory_manager is None:
            self._memory_manager = self.config.create_memory_manager(
                tenant_id=self._memory_tenant, force=force, root=self.memory_root, db_path=self.memory_db,
                codec=self.memory_codec)
            self._memory_workspace = root
        return self._memory_manager

    def __init__(
        self,
        config: Optional[Config] = None,
        working_directory: Optional[str] = None,
        *,
        tracing_level: Optional[str] = "INFO",
        stream_observer: Optional[StreamObserver] = None,
        context_manager: Optional[ContextManager] = None,
        container_id: Optional[str] = None,
        policy_config: Optional[Config] = None,
        session_db_path: Optional[str] = None,
        session_namespace: Optional[str] = None,
        logs_directory: Optional[str] = None,
        confine_tools: bool = False,
        model_access: Optional[ModelAccess] = None,
        review_listener: Optional[Callable[[dict], None]] = None,
        allow_system_policy: Optional[bool] = None,
        system_key: Optional[str] = None,
    ):
        """
        Initialize Agent Factory.

        Args:
            config: Configuration instance (creates default if None)
            working_directory: Working directory override
            tracing_level: Tracing level for debugging
            stream_observer: Observer for agent stream events
            context_manager: Conversation history to share with other factories
                (the web runtime keeps one across systems); a new one otherwise
            container_id: Docker container ID for isolation
            policy_config: Config whose action policy and model registry win over
                this factory's own config (the root routing config when the CLI
                routes a message between systems); its ``compact`` section is
                the base this config's own section refines (layered_compact)
            session_db_path: SQLite file of the agents' SDK sessions; the logs
                directory's ``agent_sessions.db`` by default. The web chat keeps
                each user's sessions in that user's space.
            logs_directory: Where the factory's runs write their session logs;
                the config's logs directory by default. The web chat gives each
                user's space its own.
            confine_tools: Give agents only the function tools that keep to the
                user's side - their container or their workspace
                (utils.tool_isolation). A space that must isolate its agents
                sets it; an undeclared tool is withheld.
            review_listener: Called with a call's metadata when the action
                policy holds it for the user's answer (core.action_policy
                ActionGate.review_listener). The web chat tells the user's
                phone there, where no page can (web_chat.push); it must not
                block - the telling is scheduled.
            allow_system_policy: Whether this factory's own config may enable
                the action policy and name its validator. True for a local run
                and an admin; False for a managed user's space, where only the
                operator's policy config may (core.factory.policy). None (the
                default) asks the factory: an unmanaged run, or a managed one
                whose user may spend this machine's CLI login (the local user
                and admins, web_chat.entitlements), is trusted with it.
        """
        if tracing_level is not None:
            self._configure_tracing_once(tracing_level)

        # Set up minimal logging for agents SDK to avoid spam
        agents_logger = logging.getLogger("openai.agents")
        agents_logger.setLevel(logging.WARNING)

        self.config = config or Config()
        self.container_id = container_id
        self._system_access_broker = None
        self._system_access_key = None
        # Ключ системы ставит только хост (SystemRegistry при сборке фабрики);
        # bind_system_access его затем подтверждает тем же значением.
        self.system_key = system_key or None
        self._logs_directory = Path(logs_directory) if logs_directory else None
        self.confine_tools = confine_tools
        #: The managed credentials and model filter of this factory's user
        #: (core.model_access); None in an unmanaged, local run. A host
        #: subprocess of a managed run gets a scrubbed environment.
        self.model_access = model_access
        self.allow_system_policy = (
            self._operator_trusted() if allow_system_policy is None else bool(allow_system_policy)
        )
        # core.system_store.BuilderAccess, set by an admin's web chat space: the
        # system builder's tools act only with it (tools/system_builder_tools.py).
        self.system_builder = None
        # The web chat user's ProjectStore, set by their space: the project tools
        # (tools/project_tools.py) act only on it, never on a model-named user or path.
        self.project_store = None
        # The web chat user's lazy tasks (web_chat.lazy.chat.LazyChat), set by
        # their space: the lazy tools act only on it, never on a model-named user.
        self.lazy_agents = None
        if working_directory:
            self.config.set_working_directory(working_directory)

        # Initialize image processing config
        from utils.image_utils import ImageUtils

        if hasattr(self.config.config, "settings"):
            ImageUtils.set_config(self.config.config.settings.image_processing)

        self.context_manager = context_manager or ContextManager(
            max_history=self.config.get_max_history(),
            persist_path=str(Path(self.config.get_logs_directory()) / "context.json"),
        )

        # What is recorded about the runs, for recovery after a crash and the timeline.
        self.journal = RunJournal(self.context_manager, self.config)
        self._agent_session_db_path = session_db_path or self._build_agent_session_db_path()

        self._runtime_support = AgentRuntimeSupport(
            config=self.config,
            context_manager=self.context_manager,
            container_id=self.container_id,
            session_factory=self._create_persistent_sqlite_session,
            session_namespace=session_namespace,
            session_db_path=self._agent_session_db_path,
            model_access=model_access,
        )
        self.instructions_builder = self._runtime_support.instructions_builder
        self._memory_manager = None
        self._memory_lock = threading.Lock()
        # Memory is the workspace's, shared by every system working in it: the
        # namespace comes from the config's tenant, not from the system's key.
        self._memory_tenant = None
        self.instructions_builder.memory_manager_provider = self.get_memory_manager
        # Where the tools act: on the server, or on the device the chat chose
        # (core.factory.execution, core.devices.execution).
        self.instructions_builder.execution_target_info = self.execution_device

        # Initialize ContainerManager
        from core.managers.container_manager import CONTAINER_WORKDIR, ContainerManager

        self.container_manager = ContainerManager(self.config)
        self._container_workdir = CONTAINER_WORKDIR
        # MCP servers, started once and shared by this factory's agents.
        self.mcp = McpServers(self.config, self.context_manager, self.container_id, CONTAINER_WORKDIR)
        if self.container_id:
            logger.info(
                "AgentFactory initialized with container isolation: %s",
                self.container_id,
            )

        # Caches
        self._agent_cache: Dict[str, Agent] = {}
        self._access_signature: Optional[tuple] = None
        self._tool_cache: Dict[str, List[Any]] = {}

        # Session management for agent memory (per agent/context pair)
        self._agent_sessions = self._runtime_support.agent_sessions
        self._stream_observer: StreamObserver = (
            stream_observer or ConsoleStreamObserver()
        )

        # One policy gate per factory, snapshotted from operator configuration.
        self.action_gate = self._build_action_gate(
            policy_config, allow_system_policy=self.allow_system_policy
        )
        # Who hears that a call is held - the web chat tells the user's phone
        # (web_chat.push): a page asleep in a pocket cannot.
        if self.action_gate is not None:
            self.action_gate.review_listener = review_listener

        # Track logged agents to log prompt only once
        self._logged_agents: set[str] = set()

        # Track initialized agents (auto_run_tools executed) per user
        self._initialized_agents: set[str] = set()
        # Stop switches of the top-level turns running now, by conversation.
        self._run_controls: Dict[str, RunControl] = {}

        # Per-session compact tracking state (circuit breaker lives here)
        self._compact_tracking = AutoCompactTrackingState()
        self.compact_config = layered_compact(policy_config, self.config)
        # Models, clients and call settings of this config.
        self.models = ModelProvider(self.config, self._runtime_support, self.compact_config)

        # Initialize pipeline registry for emergency shutdown
        from core.tracing.pipeline_registry import PipelineRegistry

        self._pipeline_registry = PipelineRegistry()
        logger.info("PipelineRegistry initialized")

    def _operator_trusted(self) -> bool:
        """Whether this factory runs as the operator, not as a managed user.

        An unmanaged run (the CLI, the one local user) is the operator's own. A
        managed run is trusted only when its credential source says this user
        may spend the machine's own login - locally, the one user; on a server
        with accounts, an admin (web_chat.entitlements.UserCredentials).
        """
        access = self.model_access
        if access is None or not getattr(access, "managed", False):
            return True
        return bool(getattr(access.credentials, "local_cli_login", False))

    def bind_system_access(self, broker: Any, system_key: str) -> None:
        """Host-only binding to the registry of this user space."""
        if self._system_access_broker is broker and self._system_access_key == system_key:
            return
        self._system_access_broker = broker
        self._system_access_key = system_key
        self.system_key = system_key
        self._agent_cache.clear()
        self._tool_cache.clear()

    def agent_author_key(self, agent_key: str) -> str:
        """The stable badge identity of one configured agent of this factory.

        The system this factory was built for qualifies the agent key, so the
        key is the same one routing writes for a direct answer from that
        agent (``system/agent`` in ``web_chat.session``) and a different one
        for a same-named agent of another system. A factory nobody bound to
        a system (a headless run) keeps the bare configured key: it is still
        the agent's own key, not a name derived from its display label.
        """
        system_key = self._system_access_key or ""
        return f"{system_key}/{agent_key}" if system_key else agent_key

    def _system_access_tools(self, agent_key: str | None) -> list[Any]:
        if self._system_access_broker is None or agent_key is None:
            return []
        broker = self._system_access_broker
        if not broker.is_key_agent(self._system_access_key, agent_key):
            # Only the system's key agent is given the cross-system tools.
            return []
        return broker.tools(self, self._system_access_key)

    def _build_agent_session_db_path(self) -> str:
        """Return durable SQLite path for agent sessions."""
        base_dir = self._logs_directory_path()
        base_dir.mkdir(parents=True, exist_ok=True)
        return str(base_dir / "agent_sessions.db")

    def _create_persistent_sqlite_session(self, session_id: str) -> SQLiteSession:
        """Create a file-backed SDK session so history survives process restarts."""
        return FileSQLiteSession(
            session_id, self._agent_session_db_path, codec=self.session_codec
        )


    def _logs_directory_path(self) -> Path:
        return self._logs_directory or Path(self.config.get_logs_directory())


    @staticmethod
    def _configure_tracing_once(level: str) -> None:
        global _TRACING_CONFIGURED
        if _TRACING_CONFIGURED:
            return
        with _TRACING_CONFIG_LOCK:
            if _TRACING_CONFIGURED:
                return
            tracing_config.configure_console_tracing(level)
            # Timeline tracer: same DB path as serve_timeline / configure_tracing_from_env
            if os.getenv("GRID_TIMELINE_ENABLED", "true").lower() not in (
                "0",
                "false",
                "no",
            ):
                try:
                    from core.tracing.tracer import get_tracer

                    # Fail-closed guard: глобальный timeline пишет payload
                    # спанов (вход/выход агента) plaintext. В protected+required
                    # режиме он не подключается без явного opt-in.
                    from core.crypto.settings import (
                        EncryptionSettings,
                        timeline_plaintext_allowed,
                    )

                    encryption_settings = EncryptionSettings.from_env(os.environ)
                    if (
                        encryption_settings.protected
                        and encryption_settings.required
                        and not timeline_plaintext_allowed(os.environ)
                    ):
                        logging.getLogger("grid.tracing").error(
                            "Plaintext timeline is disabled in protected+required mode; "
                            "set GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE=1 to accept "
                            "plaintext timeline (see docs/en/maintenance.md#encryption-and-keys)"
                        )
                    else:
                        timeline_exporter = get_tracer()
                        timeline_processor = ImmediateTraceProcessor(
                            timeline_exporter, export_span_start=True
                        )
                        tracing_config._processors.append(timeline_processor)
                except Exception as e:
                    logging.getLogger("grid.tracing").warning(
                        f"Timeline tracer init failed: {e}"
                    )
            tracing_config.apply()
            _TRACING_CONFIGURED = True

    async def initialize(self) -> None:
        """Async init hook for compatibility with API lifespan."""
        return None


    def _get_agent_session(self, agent_key: str, context_id: str) -> SQLiteSession:
        """Get or create a session scoped to an agent/context pair."""
        return self._runtime_support.get_agent_session(agent_key, context_id)


    def resolve_model_key(self, key: Optional[str]) -> str:
        """The model key *key* stands for (aliases, the default); see ModelProvider."""
        return self.models.resolve_key(key)

    def get_openai_client_for_model(self, model_key: str) -> tuple[Any, str]:
        """(client, model name) for *model_key*; see ModelProvider."""
        return self.models.client_for(model_key)

    async def create_agent(
        self,
        agent_key: str,
        context_path: Optional[str] = None,
        force_reload: bool = False,
        model_override: Any = None,
        chain_override: Any = None,
    ) -> Agent:
        """
        Create or retrieve cached agent.

        ``model_override`` (core.fallback_model.ModelOverride) — строгий
        ручной выбор одного хода: агент строится ровно на одном кандидате
        выбранной модели, и её недоступность — отказ, а не цепочка конфига.
        Кэш при этом отдельный: штатный (Auto) агент тем же ключом не тронут.

        Args:
            agent_key: Agent configuration key
            context_path: Optional context path for agent
            force_reload: Force recreation even if cached

        Returns:
            Configured Agent instance

        Raises:
            AgentError: If agent creation fails
            ConfigError: If configuration is invalid
        """
        # A turn runs the chain its config names on disk now: an edited model
        # list or catalog applies to this turn, not to the next restart.
        self._reload_config_if_changed()
        # Use agent_key only for caching to ensure consistent sessions
        if model_override is not None:
            cache_key = f"{agent_key}#manual:{model_override.key}@{model_override.effort or ''}"
        elif chain_override is not None:
            # Замороженный порядок Auto из снимка очереди: отдельный агент,
            # штатный кэш конфига не тронут и не перезаписан.
            cache_key = f"{agent_key}#chain:{','.join(chain_override)}"
        else:
            cache_key = agent_key
        # Agents are built for what the user's plan allows and for the model
        # chain its config names now; a change of either rebuilds them.
        signature = self.models.access.signature()
        chain = self._models_chain_signature(agent_key)
        if self._access_signature is not None and (signature, chain) != self._access_signature:
            self._agent_cache.clear()
        self._access_signature = (signature, chain)

        if not force_reload and cache_key in self._agent_cache:
            cached = self._agent_cache[cache_key]
            # Пропущенные модели главного агента хода — в снимок его ответа;
            # пишется один раз, субагент снимок не переписывает.
            from core.models.fallback_model import note_selected_skipped

            note_selected_skipped(getattr(cached, "_grid_skipped_models", []) or [])
            return cached

        try:
            # Get configurations
            agent_config = self.config.get_agent(agent_key)
            if model_override is not None:
                # Строгий manual: одна выбранная модель, цепочка конфига не участвует.
                model_keys = [model_override.key]
            elif chain_override is not None:
                # Порядок снимка очереди на приёме (членство и права уже
                # перепроверены вызывающим; построение перепроверит права).
                model_keys = list(chain_override)
            else:
                model_keys = agent_config.model_keys()
            candidates: list[ModelCandidate] = []
            unavailable: list[AgentError] = []
            skipped: list[tuple[str, str]] = []
            for model_key in model_keys:
                try:
                    built = self.models.sdk_models(model_key)
                except (ModelNotInPlan, CredentialError) as refusal:
                    # A fallback excluded by the plan or missing its own login
                    # must not prevent the available models from running.
                    # В strict-manual список кандидатов пуст, и отказ ниже —
                    # raise unavailable[0]: подмены выбранной модели нет.
                    unavailable.append(refusal)
                    skipped.append((model_key, str(refusal)))
                    logger.warning("Skipping unavailable model %s: %s", model_key, refusal)
                    continue
                # One candidate per key the provider lists: an exhausted key
                # hands the request to the next, as a dead model does.
                candidates.extend(
                    ModelCandidate(
                        key=model_key,
                        model=sdk_model,
                        settings=self.models.settings(
                            candidate_config,
                            agent_config.parallel_tool_calls,
                            effort=model_override.effort if model_override is not None else None,
                        ),
                        vision=getattr(candidate_config, "vision", None),
                        modalities=self.models.input_modalities(model_key),
                        label=key_label or "",
                        provider=getattr(candidate_config, "provider", ""),
                    )
                    for sdk_model, candidate_config, key_label in built
                )
            if not candidates and not unavailable:
                raise AgentError("No model in this turn's chain could be built")
            if not candidates:
                raise unavailable[0]
            from core.models.fallback_model import note_selected_skipped

            note_selected_skipped(skipped)
            model_config = self.config.get_model(candidates[0].key)
            # Even one model goes through FallbackModel: it keeps images away
            # from a model that cannot see them, and it names the models the
            # plan or a missing key kept out of the chain when all fail.
            model = FallbackModel(candidates, skipped)

            # Build instructions with context (include conversation context for agents)
            instructions = self._build_agent_instructions(
                agent_key,
                context_path,
                include_conversation_context=False,
            )

            # Get tools (function and agent tools only; MCP tools handled via mcp_servers)
            tools = await self._get_agent_tools(agent_config, agent_key=agent_key)

            # Prepare MCP servers for this agent (if enabled). A tool the config
            # declares as MCP but Grid serves in this process (the code index)
            # is not one: it arrived as function tools above.
            mcp_server_names: list[str] = self._mcp_server_names(agent_config.tools)

            mcp_servers_list: list[Any] = []
            if mcp_server_names and (
                agent_config.mcp_enabled or self.config.is_mcp_enabled()
            ):
                mcp_servers_list = await self.mcp.for_tools(mcp_server_names)

            # Create agent
            agent = Agent(
                name=agent_config.name,
                instructions=instructions,
                model=model,
                model_settings=self.models.settings(
                    model_config,
                    agent_config.parallel_tool_calls,
                    effort=model_override.effort if model_override is not None else None,
                ),
                tools=tools,
                mcp_servers=mcp_servers_list,
            )
            setattr(agent, "_grid_agent_key", agent_key)
            setattr(agent, "_grid_model_key", candidates[0].key)
            setattr(agent, "_grid_model_keys", model_keys)
            if model_override is not None:
                setattr(
                    agent,
                    "_grid_model_override",
                    {"key": model_override.key, "effort": model_override.effort},
                )
            # Models of its list this user cannot use now, and why: the turn says so.
            setattr(agent, "_grid_skipped_models", skipped)
            # Auto-run tools (beads_init, beads_ready, etc.) run only once per user/agent
            # in run_agent() when handling the first request — see _initialized_agents.

            self._agent_cache[cache_key] = agent

            return agent

        except Exception as e:
            error_msg = f"Failed to create agent '{agent_key}': {e}"
            raise AgentError(error_msg, details={"agent_key": agent_key}) from e


    def _reload_config_if_changed(self) -> None:
        """Read the config files again when they changed since the last build."""
        maybe_reload = getattr(self.config, "maybe_reload", None)
        if callable(maybe_reload):
            maybe_reload()

    def _models_chain_signature(self, agent_key: str) -> str:
        """Changes when the agent's model list or a model's binding changes.

        The access signature covers the plan and the vault; a cached agent also
        runs the ``models:`` its config named when it was built, each entry
        with its provider binding. An edit of either must reach the next turn,
        not the next restart - space.py makes the same promise for vault keys.
        """
        try:
            keys = self.config.get_agent(agent_key).model_keys()
        except Exception:  # noqa: BLE001 - an agent the config does not name fails where it always did
            return ""
        parts = [",".join(keys)]
        for key in keys:
            try:
                model = self.config.get_model(key)
                provider = self.config.get_provider(getattr(model, "provider", ""))
            except Exception:  # noqa: BLE001 - an unresolved entry still takes part in the signature
                parts.append(f"{key}:unresolved")
                continue
            parts.append(f"{key}:{self._stable_dump(model)}@{self._stable_dump(provider)}")
        # A key that just ran out moves behind its reserve when the agent is
        # rebuilt (core.key_health.healthy_first); the cache must see that.
        parts.append(f"keys:{key_health.signature()}")
        profile_sig = getattr(self.config, "model_profile_signature", None)
        if callable(profile_sig):
            try:
                parts.append(f"profiles:{profile_sig()}")
            except Exception:  # noqa: BLE001
                pass
        return ";".join(parts)

    @staticmethod
    def _stable_dump(value: Any) -> str:
        """A deterministic text for a config object, whatever its type."""
        dump = getattr(value, "model_dump", None)
        if callable(dump):
            try:
                return json.dumps(dump(), sort_keys=True, default=str)
            except Exception:  # noqa: BLE001 - a repr stays deterministic enough
                pass
        return repr(value)


    # Dynamic agents (not declared in config.yaml)
    async def create_dynamic_agent(
        self,
        *,
        name: str,
        instructions: str,
        model_key: Optional[str] = None,
        tool_names: Optional[List[str]] = None,
        mcp_tool_names: Optional[List[str]] = None,
        init_tools: Optional[List[Dict[str, Any]]] = None,
        system_skills: Optional[List[str]] = None,
        action_state: Optional[Any] = None,
        fallback_model_keys: Optional[List[str]] = None,
        effort: Optional[str] = None,
        run_context: Optional[GridRunContext] = None,
    ) -> Agent:
        """
        Create an ad-hoc Agent instance not backed by config.yaml.

        This is the core building block for orchestration/meta-agent patterns.
        ``action_state`` is the policy state the agent will run under; its
        ``init_tools`` are judged under it too, since an agent wrote them.
        ``run_context`` is the caller's run: the executor's init_tools inherit
        its user, container, session, observer, action state and stop control,
        so they act for the same user and report into the same view. Explicit
        init_tools are required: when one does not finish, PreparationFailed is
        raised and no agent is returned - the caller reports the real error
        instead of starting a model without its context.
        ``fallback_model_keys`` are tried in order when the model fails a
        request (a revoked login, an outage); only allowed models with a login
        are kept.
        """
        # Роль необязательна (новый orchestrate без agent_system_prompt):
        # пустая роль — валидный базовый текст, а не None для склейки.
        if not isinstance(instructions, str):
            instructions = ""
        resolved_model_key = self.resolve_model_key(model_key)

        allowed_models = self.config.config.settings.allowed_models or []

        # Log every dynamic agent creation attempt
        logger.info(
            f"Creating dynamic agent: name={name}, model_key_requested={model_key}, "
            f"model_key_resolved={resolved_model_key}, allowed_models={allowed_models}"
        )

        # CRITICAL: Validate that the model is in the allowed models whitelist
        if not self.models.is_allowed(resolved_model_key):
            error_msg = (
                f"❌ MODEL VALIDATION FAILED ❌\n"
                f"Model '{resolved_model_key}' is not in the allowed models whitelist.\n"
                f"Allowed models: {allowed_models}\n"
                f"Agent requested: {name}\n"
                f"Instructions preview: {instructions[:100]}..."
            )
            logger.error(
                f"❌ BLOCKED: Agent '{name}' tried to use non-whitelisted model '{resolved_model_key}'",
                extra={
                    "model_key_requested": model_key,
                    "model_key_resolved": resolved_model_key,
                    "agent_name": name,
                    "allowed_models": allowed_models,
                    "validation_status": "FAILED",
                },
            )
            raise AgentError(
                error_msg,
                details={
                    "model_key": resolved_model_key,
                    "agent_name": name,
                    "allowed_models": allowed_models,
                },
            )

        # Log successful validation
        logger.info(
            f"✅ MODEL VALIDATION PASSED: Agent '{name}' using model '{resolved_model_key}'"
        )

        # The same model, client and flags create_agent gives a configured agent,
        # with the caller's fallbacks behind it as in create_agent.
        candidates: List[ModelCandidate] = []
        unavailable: List[Exception] = []
        skipped: List[tuple[str, str]] = []
        model_cfg = None
        for candidate_key in dict.fromkeys([resolved_model_key, *(fallback_model_keys or [])]):
            try:
                if candidate_key != resolved_model_key:
                    candidate_key = self.resolve_model_key(candidate_key)
                    if candidate_key in {c.key for c in candidates}:
                        continue
                    if not self.models.is_allowed(candidate_key):
                        skipped.append((candidate_key, "not in this user's plan"))
                        logger.warning("Skipping model %s for '%s': not in this user's plan", candidate_key, name)
                        continue
                built = self.models.sdk_models(candidate_key)
            except (ModelNotInPlan, CredentialError, ConfigError) as refusal:
                unavailable.append(refusal)
                skipped.append((candidate_key, str(refusal)))
                logger.warning("Skipping unavailable model %s for '%s': %s", candidate_key, name, refusal)
                continue
            for candidate_model, candidate_cfg, key_label in built:
                if model_cfg is None:
                    model_cfg = candidate_cfg
                candidates.append(
                    ModelCandidate(
                        key=candidate_key,
                        model=candidate_model,
                        settings=self.models.settings(candidate_cfg, effort=effort),
                        vision=getattr(candidate_cfg, "vision", None),
                        modalities=self.models.input_modalities(candidate_key),
                        label=key_label or "",
                        provider=getattr(candidate_cfg, "provider", ""),
                    )
                )
        if not candidates:
            raise unavailable[0]
        resolved_model_key = candidates[0].key
        model = FallbackModel(candidates, skipped)

        tools: List[Any] = []
        mcp_servers_list: List[Any] = []
        requested_tool_names = list(tool_names or [])
        # Динамический агент (исполнитель orchestrate, делегированный worker)
        # никогда не бывает ключевым агентом системы: межсистемные инструменты
        # ему не выдаём, а честно сообщаем вызывающему как отсутствующие.
        cross_system_requested = [
            key for key in requested_tool_names if is_cross_system_tool(key)
        ]
        effective_tool_names = [
            key for key in requested_tool_names if not is_cross_system_tool(key)
        ]
        missing_tool_names: List[str] = []
        if cross_system_requested:
            logger.info(
                "Dynamic agent '%s' is not given cross-system tools: %s",
                name, ", ".join(dict.fromkeys(cross_system_requested)),
            )
            missing_tool_names.extend(dict.fromkeys(cross_system_requested))

        # Gather all tool names (including MCP)
        all_tool_names = list(effective_tool_names)
        if mcp_tool_names:
            all_tool_names.extend(mcp_tool_names)

        if effective_tool_names:
            tools, inferred_mcp, unresolved = await self._resolve_tools_for_names(
                effective_tool_names
            )
            missing_tool_names.extend(unresolved)
            if inferred_mcp:
                mcp_tool_names = list(
                    dict.fromkeys([*(mcp_tool_names or []), *inferred_mcp])
                )
                # Add inferred_mcp to all_tool_names, removing duplicates
                for mcp_name in inferred_mcp:
                    if mcp_name not in all_tool_names:
                        all_tool_names.append(mcp_name)

        unavailable_servers: List[str] = []
        if mcp_tool_names:
            # Only if enabled (globally or per caller)
            if self.config.is_mcp_enabled():
                for server_name in mcp_tool_names:
                    connected = await self.mcp.for_tools([server_name])
                    if connected:
                        mcp_servers_list.extend(connected)
                    else:
                        unavailable_servers.append(server_name)
            else:
                unavailable_servers = list(mcp_tool_names)
        if unavailable_servers:
            # A requested MCP tool is missing when its server did not start.
            for requested in effective_tool_names:
                server = (
                    requested if requested in unavailable_servers
                    else self._mcp_server_for_tool_name(requested)
                )
                if server in unavailable_servers and requested not in missing_tool_names:
                    missing_tool_names.append(requested)

        # A dynamic agent (an orchestrate executor, a delegated worker) speaks to
        # people the same way a configured one does: through the tool, never by
        # its prose, which is a report to whoever called it.
        tools = self._with_public_message_tool(tools)

        # Add prompt_addition from tool configuration to instructions
        enhanced_instructions = self._build_dynamic_agent_instructions(
            instructions, all_tool_names
        )

        # Load system_skills and prepend to instructions
        if system_skills:
            for skill_name in system_skills:
                skill_content = self._load_system_skill(skill_name)
                if skill_content:
                    enhanced_instructions = f"## System Skill: {skill_name}\n\n{skill_content}\n\n{enhanced_instructions}"

        # Внутренний исполнитель получает весь активный снимок как корень,
        # независимо от delivery_systems (без контекста секции как раньше нет).
        # Run init_tools and prepend results to instructions
        if init_tools:
            temp_ctx = self._init_tool_context(
                name, action_state, run_context
            )
            # init_tools are the caller's calls made before the agent starts
            # (e.g. beads_show, beads_update claim=true). A dynamic agent may
            # use only the tools it was issued: a name outside them is refused,
            # never resolved from the registry.
            init_pool = await self._resolve_init_tool_pool(init_tools, tools)
            init_info = await self._execute_init_tools(init_tools, init_pool, temp_ctx)
            if not init_info.ok:
                # Required context is missing: the model must not start on a
                # batch that raised, was missing a tool, returned a failure or
                # was refused by the policy. The caller gets the real reason.
                for failure in init_info.failures:
                    logger.error(
                        "init_tool '%s' %s for '%s': %s",
                        failure.name, failure.status, name,
                        failure.detail or "no reason reported",
                    )
                raise PreparationFailed(init_info, f"init_tools of agent '{name}'")
            if init_info:
                enhanced_instructions = str(init_info) + "\n\n" + enhanced_instructions
                logger.info(
                    f"init_tools: injected {len(init_tools)} context result(s) into '{name}'"
                )

        # Секция компилируется после подготовки как корневая: отзыв аудитории
        # во время разрешения инструментов/init_tools виден здесь; для
        # broker-контекста снимок уже сужен и пересекается с актуальной
        # аудиторией хоста вызывающей фабрики.
        project_section = child_section_of_context(
            run_context,
            audience_fn=getattr(self, "_project_instruction_audience", None))
        enhanced_instructions = append_section(enhanced_instructions, project_section)

        # Log final tool configuration
        function_tool_names = [getattr(t, "__name__", str(t)) for t in tools]
        logger.info(
            f"Dynamic agent '{name}' created with {len(tools)} function tools and {len(mcp_servers_list)} MCP servers"
        )
        verbose_logger.debug(
            f"\n{'='*80}\nDYNAMIC AGENT CREATED\n{'='*80}\n"
            f"Agent name: {name}\n"
            f"Model: {resolved_model_key}\n"
            f"Requested tool names: {effective_tool_names}\n"
            f"Resolved function tools: {function_tool_names}\n"
            f"MCP tool names: {mcp_tool_names}\n"
            f"MCP servers created: {len(mcp_servers_list)}\n"
            f"{'='*80}\n"
        )

        agent = Agent(
            name=name,
            instructions=enhanced_instructions,
            model=model,
            model_settings=self.models.settings(model_cfg, effort=effort),
            tools=tools,
            mcp_servers=mcp_servers_list,
        )
        setattr(agent, "_grid_model_key", resolved_model_key)
        # Requested tools the agent did not get: its caller reports them back.
        setattr(agent, "_grid_missing_tools", missing_tool_names)
        # Точная форма приклеенной секции: run_agent_object по ней (и только
        # суффиксом) перестроит инструкции, если аудитория успеет измениться
        # между сборкой здесь и передачей Runner (вплоть до уже переданного
        # вызывающим None/уже суженного снимка).
        setattr(agent, "_grid_project_instructions_section", project_section)
        return agent

    def _init_tool_context(
        self,
        name: str,
        action_state: Optional[Any],
        run_context: Optional[GridRunContext],
    ) -> GridRunContext:
        """The run context an executor's init_tools run under.

        It is the caller's run, not a blank one: the same user (a tracker call
        must not lose its owner), container, session, pipeline, observer, stop
        control and action state - and the same run identity and binding list,
        so a claim made by the preparation is owned by this executor run and is
        settled by the same ``finally`` as a claim its model later makes.
        Without a caller (a CLI or a background launcher) the context is the
        factory's own, still with the container the tools need to run in.
        """
        parent = run_context
        parent_state = getattr(parent, "action_state", None)
        parent_metadata = getattr(parent, "metadata", None)
        return GridRunContext(
            factory=self,
            context_id=(
                getattr(parent, "context_id", None)
                or self.get_active_context_id()
                or "init"
            ),
            session=getattr(parent, "session", None),
            user_id=getattr(parent, "user_id", None),
            agent_id=name,
            metadata=dict(parent_metadata) if isinstance(parent_metadata, dict) else None,
            container_id=(
                getattr(parent, "container_id", None)
                or getattr(self, "container_id", None)
            ),
            pipeline_id=getattr(parent, "pipeline_id", None),
            parent_step_id=getattr(parent, "step_id", None),
            execution_mode=getattr(parent, "execution_mode", None),
            system_access_active=bool(getattr(parent, "system_access_active", False)),
            action_state=action_state if action_state is not None else parent_state,
            action_depth=(getattr(parent, "action_depth", 0) or 0)
            + (1 if parent is not None else 0),
            stream_observer=(
                getattr(parent, "stream_observer", None)
                or getattr(self, "_stream_observer", None)
            ),
            run_control=getattr(parent, "run_control", None),
            # The preparation acts as the same run: without this the claim it
            # makes has no owner and no run to settle it (core.tracker_lifecycle).
            run_id=getattr(parent, "run_id", None),
            parent_run_id=getattr(parent, "parent_run_id", None),
            orchestrate_model_override=getattr(parent, "orchestrate_model_override", None),
            tool_overrides={
                k: (dict(v) if isinstance(v, dict) else v)
                for k, v in (getattr(parent, "tool_overrides", None) or {}).items()
            },
            # Тот же пин инструкций проекта: init-инструменты запускают
            # подготовку от имени вызывающего дерева, а не заново. Для
            # broker-контекста пин пересекается с актуальной аудиторией
            # хоста этой фабрики (fail-closed без checker'а).
            project_instructions_snapshot=refreshed_snapshot_of_context(
                parent, audience_fn=getattr(self, "_project_instruction_audience", None)),
            # Система запуска: подготовка идёт от имени того же дерева.
            system_key=system_key_of_context(parent) or system_key_of_factory(self),
            # The *same* list (not a copy): an executor's preparation and its
            # model settle their claims together in one finally.
            task_bindings=(
                getattr(parent, "task_bindings", None)
                if parent is not None and getattr(parent, "task_bindings", None) is not None
                else []
            ),
        )

    def _load_system_skill(self, skill_name: str) -> Optional[str]:
        """Load a system skill file, delegating to config."""
        return self.config._load_skill_file(skill_name)


    def _build_dynamic_agent_instructions(
        self, base_instructions: str, tool_names: List[str]
    ) -> str:
        """
        Build complete instructions for dynamic agent including tool prompt_additions.

        This mirrors the logic from Config.build_agent_prompt but for dynamic agents.
        """
        if not isinstance(base_instructions, str):
            base_instructions = ""
        # Combine parts
        parts = [base_instructions]

        if not tool_names:
            return "\n\n".join(parts)

        # Collect prompt_addition from tool configuration
        tool_descriptions = []
        for tool_name in tool_names:
            try:
                tool_config = self.config.get_tool(tool_name)
                if tool_config.prompt_addition:
                    tool_descriptions.append(tool_config.prompt_addition)
            except Exception:
                # Ignore unknown tools (for compatibility)
                logger.debug(
                    f"Tool '{tool_name}' not found in config, skipping prompt_addition"
                )
                continue

        # If no tool descriptions, return base instructions + memory
        if not tool_descriptions:
            return "\n\n".join(parts)

        # General rules for tools (if set)
        common_rules = getattr(self.config.config.settings, "tools_common_rules", None)
        if common_rules:
            parts.append("\nRules for using tools (general):")
            parts.append(str(common_rules))

        # Add tool descriptions
        parts.append("\nAvailable tools:")
        parts.extend(tool_descriptions)

        return "\n\n".join(parts)


    # ------------------------------------------------------------------
    # Running agents
    # ------------------------------------------------------------------


    def _build_agent_instructions(
        self,
        agent_key: str,
        context_path: Optional[str] = None,
        include_conversation_context: bool = True,
    ) -> str:
        """The agent's instructions, as the instructions builder assembles them."""
        return self.instructions_builder.assemble_model_context(
            agent_key,
            context_path,
            include_conversation_context=include_conversation_context,
            include_path_context=True,
        ).instructions

    # ------------------------------------------------------------------
    # SDK exception helpers
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Tool output truncation
    # ------------------------------------------------------------------


    # Context management methods
    def add_to_context(
        self, role: str, content: str, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        """Add message to conversation context."""
        if metadata is None:
            metadata = {"context_id": self.context_manager.get_current_context_id()}
        self.context_manager.add_message(role, content, metadata=metadata)

    def clear_context(self) -> str:
        """Clear conversation context and start a new session."""
        return self.context_manager.clear_history()

    def get_active_context_id(self) -> Optional[str]:
        """Return the current active context identifier."""
        return self.context_manager.get_current_context_id()

    def activate_context(self, context_id: str) -> str:
        """Activate a specific context session by identifier."""
        return self.context_manager.activate_context(context_id)

    def list_context_ids(self) -> List[str]:
        """Return the list of known context identifiers."""
        return self.context_manager.list_context_ids()

    def get_context_info(self) -> Dict[str, Any]:
        """Get context information."""
        return self.context_manager.get_context_stats()

    def get_recent_executions(self, limit: int = 3) -> List[Any]:
        """Get recent executions from context manager."""
        return self.context_manager.get_recent_executions(limit=limit)

    # Cache management
    def clear_cache(self) -> None:
        """Clear all caches."""
        self._agent_cache.clear()
        self._tool_cache.clear()

    def forget_agent(self, agent_key: str) -> None:
        """Drop the built agent *agent_key*: its next use builds it from the
        config as it is now. A run already using it is not affected."""
        self._agent_cache.pop(agent_key, None)
        self._logged_agents.discard(agent_key)

    async def cleanup(self) -> None:
        """Cleanup resources."""
        manager = getattr(self, "_memory_manager", None)
        if manager is not None:
            manager.close()
            self._memory_manager = None
        for level_manager in self.__dict__.pop("_level_managers", {}).values():
            level_manager.close()
        gate = getattr(self, "action_gate", None)
        if gate is not None:
            await gate.aclose()
        await self.mcp.close()

        # Release session connections; the history belongs to the conversation.
        await self._runtime_support.cleanup_sessions()

        # No blanket process cleanup here: `pkill -f dolt` inside the container
        # also kills a dolt server another run (or the UI) is using, and a
        # workspace's tracker is not this factory's to stop. A stuck process is
        # handled by its own caller, addressed to the call that started it.

        # Clear caches
        self.clear_cache()
        self._agent_sessions.clear()

    def delete_context_sessions(self, context_ids: Iterable[str]) -> int:
        """Forget the stored sessions of conversations that are gone.

        Their cached sessions close, and - unless a factory was given no session
        file - their rows go from it: an agent's history, tool calls included,
        must not outlive the chat it belongs to. Returns the rows deleted.
        """
        return self._runtime_support.delete_context_sessions(context_ids)

    def sessions_stats(self) -> Dict[str, Any]:
        """What the agents' session cache holds now (web_chat.server's
        /api/admin/server): how many sessions are open, and the bound."""
        return self._runtime_support.sessions_stats()

    @property
    def session_db_path(self) -> str:
        """The SQLite file the agents' sessions live in."""
        return self._agent_session_db_path

