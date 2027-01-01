"""One user's space: conversations, agent sessions, workspace and running turns.

The systems and their configs belong to the server (web_chat.deployment); a
space is what one user owns on top of them:

- the conversations (a ``ContextManager`` and its file),
- the agents' SDK sessions - everything each agent did, tool calls included,
- the workspace the agents work in, and the container when isolation is on,
- a factory per system, all sharing the space's conversations, so routing a
  follow-up to another system keeps the conversation intact,
- the turns running in the space (web_chat.turns),
- with a layout of its own, the user's personal agents (web_chat.personal_agents)
  and the systems built from them (web_chat.user_systems),
- for an admin, the created systems still in draft, to test them by hand
  (core.system_store),
- on a one-user server, the working directories chosen for single chats
  (:meth:`UserSpace.choose_workspace`): each has its own configs, factories
  and container, so chats working in different directories never share one;
- with chat spaces (a server with accounts), a space of its own for every new
  chat: a directory and a container of the chat's, in which the chat's project
  space and the user's space are mounted too (:class:`ChatRoots`).

Where the state lives is the space's :class:`SpaceLayout`. A server for one
person keeps the layout it always had: conversations and sessions in the base
system's logs directory, the workspace from the config or ``--path``. A server
for many users gives every user a directory of their own
(:meth:`SpaceLayout.under`), outside the workspace, so the agents' tools never
reach the records of their own conversations.

Chat spaces. A user's work comes in three spaces, each a directory beside the
others under the user's own (never one inside another, so a container sees only
the ones it mounts):

- the chat's (``chats/<id>``): new for each chat, its agents' working
  directory - ``/workspace`` in its container;
- the project's (``projects/<id>``): shared by the chats of a project, at
  ``/project``;
- the user's - the space's workspace, where every chat worked before chat
  spaces - shared by all of the user's chats, at ``/user``.

A project keeps its tracker in its space; a chat without one plans in the
user's tracker (:meth:`UserSpace.tracker_dir`). Memory is kept by level
(core.factory.memory) in a file beside the workspace (``SpaceLayout.memory``).

When a chat is deleted its space - unless a fork or continuation still uses
it - and its memory go with it; a deleted project's too
(:meth:`UserSpace.release_chats`, :meth:`UserSpace.release_project`). A space
goes to the trash first, kept :data:`TRASH_SECONDS`. What all the user's
spaces hold together is measured in the background (:meth:`UserSpace.storage_used`)
for ``user_limits.storage_mb``.

A chat made since gets its space when it is made (:meth:`UserSpace.assign_chat_space`);
its branches and forks keep it. A chat from before has none and works in the
user's space as it always did. Each chat with a space runs in a container of
its own, built on its first turn and dropped when it has been idle a while or
too many others are loaded (:data:`MAX_CHAT_RUNTIMES`).
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, TypeVar

from core.agent_factory import AgentFactory
from core.config import Config
from core.config.prompt_sections import PromptSection
from core.context import ContextManager
from core.checkpoints import Checkpoints
from core.conversation_catalog import ContextCatalog, catalog_path
from core.conversation_store import ConversationCodec, ConversationStore
from web_chat.encryption import (
    EncryptionUnavailable,
    SpaceEncryption,
    build_space_encryption,
    legacy_plaintext_artifacts,
)
from core.factory.execution import (
    CLOUD,
    EXECUTION_TARGET_KEY,
    EXECUTION_WORKDIR_KEY,
    EXECUTION_WORKDIRS_KEY,
    resolve_target,
    target_key,
    workdirs_of,
)
from core.factory.policy import POLICY_FILTER_KEY
from core.instruction_snapshot import ProjectInstructionsSnapshot, coerce_snapshot
from core.managers.container_manager import ContainerManager
from core.model_access import ModelAccess
from core.model_profiles import ModelProfiles
from core.system_store import BuilderAccess, SystemStore
from schemas import ProviderConfig
from core.tracker import store as tracker_store
from web_chat.deployment import Deployment, isolation_enabled
from web_chat.billing.entitlements import Entitlement, OwnCredentials, UserCredentials
from web_chat.billing.limits import TurnCounter, TurnLimits
from web_chat.personal_agents import PersonalAgentError, PersonalAgents, PersonalAgentStore
from web_chat.projects import ProjectNotFound, ProjectStore, ProjectUnavailable
from web_chat.search.service import SearchService
from web_chat.search.store import SearchStore
from web_chat import push
from web_chat.push import PushSender
from web_chat.billing.spend import SpaceMeter
from web_chat.system_activity import SystemActivity
from web_chat.systems import ExtraSystem, Resolution, SystemRegistry
from web_chat.trace_store import DB_NAME as TRACE_STEPS_DB, TraceStepStore, migrate_conversation
from web_chat.user_systems import UserSystemError, UserSystems, UserSystemStore
from web_chat.turns import TurnBoard

logger = logging.getLogger("grid.web_chat.space")

T = TypeVar("T")

#: The conversation metadata naming the working directory chosen for that chat.
WORKSPACE_KEY = "workspace"
#: The conversation metadata naming the chat's own space (a directory under
#: ``SpaceLayout.chats``); branches and forks keep it (core.context BRANCH_INHERITED).
CHAT_SPACE_KEY = "chat_space"
#: What a chat space, and a project's, may be named: a context or project id.
SPACE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
#: «Раздел не передан» для точечного предложения правила: отличает опущенный
#: section_id от явного None («Общие») в реестре инструкций проекта.
_SECTION_UNSET = object()
#: Where a chat's container mounts its project's space and its user's.
PROJECT_MOUNT = "/project"
USER_MOUNT = "/user"
#: How many chats a space keeps ready to run - config, factories, container -
#: at once; the least recently used idle ones go first.
MAX_CHAT_RUNTIMES = 6
#: A chat's runtime unused for this long is dropped (its container removed);
#: its next turn builds it again.
CHAT_RUNTIME_IDLE_SECONDS = 20 * 60
#: How long the spaces of deleted chats and projects stay in the trash.
TRASH_SECONDS = 7 * 24 * 3600
#: How long a measurement of what the user's spaces hold is used.
STORAGE_STALE_SECONDS = 10 * 60
#: An empty chat older than this goes (UserSpace.prune_empty_chats): a "New
#: chat" never written in, or one an older server made at every start.
EMPTY_CHAT_SECONDS = 24 * 3600


# Taught to every agent in every system of a space: the chat renders a
# markdown link to /api/workspace/files/<path> as a download of that
# workspace file, so files an agent produces can be handed over in its
# reply the way the user expects (see web_chat/files/uploads.py download_url).
FILE_LINKS_SECTION = PromptSection(
    key="workspace_file_links",
    scope="static",
    content="""## Handing files to the user

When you create or update a file the user should receive, link it in your
reply so the chat shows it as a download:

[Report.pdf](/api/workspace/files/report.pdf)

The link target is `/api/workspace/files/` followed by the file's path
relative to the workspace root - the same path file tools report. Keep the
link text human-readable and link each file once. Only link files that
exist in the workspace; never use this prefix for anything else.

To show a picture in the reply rather than linking it, use markdown image
syntax with the same path and add `?inline=1`, which tells the chat to render
the file instead of downloading it:

![bench.png](/api/workspace/files/bench.png?inline=1)

Only PNG, JPEG, GIF and WebP pictures render this way; every other file is a
download link. Write the path in full - a bare file name shows as plain text.""",
)


def _disk_usage(root: Optional[Path]) -> int:
    """Bytes the files under *root* take on disk, without following a link."""
    if root is None or not root.is_dir():
        return 0
    total, pending = 0, [str(root)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        else:
                            info = entry.stat(follow_symlinks=False)
                            total += getattr(info, "st_blocks", 0) * 512 or info.st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def chat_spaces_section(roots: "ChatRoots", project_title: Optional[str]) -> PromptSection:
    """What the agents of a chat with a space of its own are told about the spaces they reach."""
    project = (
        f"- `/project` - the space of the project \"{project_title or roots.project_id}\", shared by every "
        "chat of the project: its code, documents and lasting results.\n"
        if roots.project is not None
        else ""
    )
    keep = "the project's space" if roots.project is not None else "the user's space"
    links = (
        "[spec.pdf](/api/workspace/files/project/docs/spec.pdf) or "
        if roots.project is not None
        else ""
    )
    return PromptSection(
        key="chat_spaces",
        scope="static",
        content=f"""## Where you work

This chat has a directory of its own, new for this chat: your working
directory - `/workspace` in your shell, where relative paths and the file tools
start. You also reach:

{project}- `/user` - the user's own space, shared by all of their chats: their files,
  uploads and the work of earlier chats.

Keep scratch work and intermediate files in your directory. Put what should
outlive this chat - a deliverable, a change to lasting files - into {keep}.
The shell and the file tools take these paths alike (`/user/notes.md`).

To hand over a file of another space, link it with that space's name first:
{links}[notes.md](/api/workspace/files/user/notes.md). The names `project` and
`user` at the top of your own directory are taken by these spaces.""",
    )


def conversation_directory(conversations: Path) -> Path:
    """Where the conversations kept in *conversations* (the old single file) live now."""
    return conversations.with_name(conversations.stem)


@dataclass(frozen=True)
class SpaceLayout:
    """Where a space keeps its state."""

    #: The ContextManager file of the space's conversations.
    conversations: Path
    #: The SQLite file of the agents' SDK sessions.
    agent_sessions: Path
    #: The directory the agents work in.
    workspace: Path
    #: The user's personal agents.
    personal_agents: Path
    #: The session logs of the user's turns.
    logs: Path
    #: The user's own systems.
    user_systems: Path
    #: The user's projects: the hierarchy over their conversations.
    projects: Path
    #: The chats' own spaces, one directory per chat (chat spaces).
    chat_spaces: Optional[Path] = None
    #: The projects' spaces, one directory per project (chat spaces).
    project_spaces: Optional[Path] = None
    #: The agents' memory, beside the workspace: no agent command reaches the file.
    memory: Optional[Path] = None
    #: The spaces of deleted chats and projects, for TRASH_SECONDS.
    trash: Optional[Path] = None

    @classmethod
    def under(cls, root: Path) -> "SpaceLayout":
        """A space's own directory: its records beside, not inside, its workspace."""
        return cls(
            conversations=root / "conversations.json",
            agent_sessions=root / "agent_sessions.db",
            workspace=root / "workspace",
            personal_agents=root / "agents.json",
            logs=root / "logs",
            user_systems=root / "systems.json",
            projects=root / "projects.json",
            chat_spaces=root / "chats",
            project_spaces=root / "projects",
            memory=root / "memory.sqlite",
            trash=root / "trash",
        )


@dataclass(frozen=True)
class ChatRoots:
    """The spaces a chat with a space of its own works with (see the module docs)."""

    #: The chat's own directory: its agents' working directory.
    chat: Path
    #: The user's space, shared by all of their chats.
    user: Path
    #: The project's space, when the chat belongs to a project.
    project: Optional[Path] = None
    project_id: Optional[str] = None

    @property
    def key(self) -> tuple:
        """What a runtime is built for: another project means other mounts."""
        return (self.chat, self.project)

    def mounts(self) -> Dict[str, Path]:
        """The other spaces, by the path the container mounts them at."""
        mounts = {PROJECT_MOUNT: self.project} if self.project is not None else {}
        mounts[USER_MOUNT] = self.user
        return mounts

    def named(self) -> Dict[str, Path]:
        """The other spaces by the name links and the files page give them: ``project/...``."""
        return {path.strip("/"): host for path, host in self.mounts().items()}


def single_user_records(config: Config) -> tuple[Path, Path]:
    """Where a one-user server keeps its conversations and agent sessions:
    the config's ``logs/context.json`` and the logs directory's
    ``agent_sessions.db`` (AgentFactory's default)."""
    return (
        Path(config.get_absolute_path("logs")) / "context.json",
        Path(config.get_logs_directory()) / "agent_sessions.db",
    )


class IsolationUnavailable(RuntimeError):
    """A space that must isolate its agents cannot start its container."""


class WorkspaceChoiceError(ValueError):
    """A chat cannot work in the directory asked for."""


class WorkspaceBindingError(RuntimeError):
    """A space would work in a directory that is not its own.

    The space's config was bound to one directory and the space expects
    another: a stale relative path, a link out of the user's root, or a config
    whose ``working_directory`` won over the binding. Nothing is made or
    mounted there; the space fails closed instead of sharing a directory.
    """


@dataclass
class ChosenWorkspace:
    """A working directory chosen for some chats, and what runs there: the
    space's configs bound to it, its own container and its own factories."""

    path: Path
    config: Config
    container_id: Optional[str]
    manager: Optional[ContainerManager]
    registry: "SystemRegistry" = field(init=False)


class UserSpace:
    """Everything one user owns on a web chat server."""

    #: Whether new chats get spaces of their own; set by the constructor.
    chat_spaces = False

    def __init__(
        self,
        deployment: Deployment,
        *,
        user_id: str = "default_user",
        layout: Optional[SpaceLayout] = None,
        require_isolation: bool = False,
        turn_counter: Optional[TurnCounter] = None,
        activity: Optional[SystemActivity] = None,
        usage: Optional[Any] = None,
        admin: bool = False,
        on_systems_changed: Optional[Callable[[], None]] = None,
        entitlement: Optional[Callable[[], Entitlement]] = None,
        own_credentials: Optional[OwnCredentials] = None,
        local_cli_login: bool = False,
        chat_spaces: bool = False,
        lazy: Optional[Callable[[], Any]] = None,
    ) -> None:
        """``layout`` None keeps the single-user layout (see the module docs).

        ``require_isolation``: the agents' tools must run in the space's
        container, whatever the config's ``isolation.enabled`` says (a server
        with accounts). A space whose container cannot start is then not built
        at all, rather than letting its agents work on the host.

        ``turn_counter`` counts the user's turns per day; given one, the
        deployment's ``user_limits`` apply to the space (web_chat.limits).

        ``entitlement`` returns what the user's plan allows now (web_chat.entitlements):
        the key that pays for their calls, the models they may use, their limits.
        Without it the user is the operator: the providers' own keys, every model,
        the config's ``user_limits``. ``own_credentials`` holds the keys and tokens
        the user stored for themselves.

        ``activity`` counts the turns per system (web_chat.system_activity).
        ``admin``: the space of an admin, or of the one user: it offers the
        created systems in draft, to be picked by hand, the catalog's
        ``admins_only`` systems, and access to the shared builder store.
        Other users receive access to their private builder store.
        ``on_systems_changed`` is called for shared changes so every space picks them up.

        ``local_cli_login``: this space is the explicit local, single-user
        server, so the machine's Claude Code CLI login is that one user's own
        credential (web_chat.entitlements). On a server with accounts it is
        False, and the Claude provider is an admin's alone: the operator runs
        and debugs it there before it is opened to every user.

        ``chat_spaces``: every new chat works in a space of its own, beside its
        project's and the user's (see the module docs). Needs a layout with
        ``chat_spaces``; without one it is off.
        """
        self.deployment = deployment
        self.user_id = user_id
        self.layout = layout
        self.require_isolation = require_isolation
        self.turns = TurnBoard()
        #: This user's browsers, told by Web Push when the page cannot (web_chat.push).
        self._push_sender: Optional[PushSender] = None
        self.activity = activity
        self.usage = usage
        self.admin = admin
        self.on_systems_changed = on_systems_changed
        self.local_cli_login = local_cli_login
        self.chat_spaces = bool(chat_spaces and layout is not None and layout.chat_spaces is not None)
        #: The server's lazy agents, read when a factory is built: the lazy tools
        #: of this user's chats act on the user's own tasks (tools/lazy_tools.py).
        self._lazy_provider = lazy
        self.entitlement = entitlement
        policy = (lambda: entitlement().limits) if entitlement is not None else (lambda: deployment.user_limits)
        spend = usage if hasattr(usage, "spent_micro") else None
        self._storage_bytes: Optional[int] = None
        self._storage_at: Optional[float] = None
        self._measuring = False
        self.limits = (
            TurnLimits(user_id, policy, turn_counter, spend=spend,
                       storage=self.storage_used if layout is not None else None)
            if turn_counter is not None or spend is not None
            else None
        )
        #: Credentials in and spend out of every model call this space's agents make.
        self.model_access = self._model_access(entitlement, own_credentials)
        #: The accounts service this space counts its user's use through.
        self.turn_counter = turn_counter

        self._lock = asyncio.Lock()
        # (workspace, system, agent) of the agents built ahead of a turn.
        self._prepared: set[tuple[Path, str, str]] = set()
        # Профили моделей этого пространства (создаются после загрузки конфига).
        self._model_profiles: Optional[ModelProfiles] = None
        # The directories chosen for single chats, built on their first turn.
        self._chosen: Dict[Path, ChosenWorkspace] = {}
        self._choosing = asyncio.Lock()
        # The runtimes of chats with spaces of their own (ChatRoots.key), and when each was last asked for.
        self._chat_runtimes: Dict[tuple, ChosenWorkspace] = {}
        self._runtime_used: Dict[tuple, float] = {}
        self._background: set[asyncio.Task] = set()
        self._warmup: Optional[asyncio.Task] = None

        self.config: Config
        self.container_id: Optional[str]
        self.workspace_path: Path
        self.conversations_path: Path
        self.conversations: ContextManager
        self.search: Optional[SearchService]
        self.personal_agents: Optional[PersonalAgents]
        self.user_systems: Optional[UserSystems]
        self.registry: SystemRegistry

        self._build()

    # -- construction ------------------------------------------------------
    def _model_access(
        self, entitlement: Optional[Callable[[], Entitlement]], own: Optional[OwnCredentials]
    ) -> ModelAccess:
        credentials = (
            UserCredentials(
                self.user_id,
                entitlement,
                self.deployment.plans,
                own,
                # The machine's CLI login: the local user's, or else an admin's.
                local_cli_login=self.local_cli_login or bool(self.admin),
            )
            if entitlement is not None
            else None
        )

        def access_signature() -> str:
            """What the built agents depend on: the plan, and the keys in hand.

            The vault can gain a key while the server runs (Settings →
            Credentials). Without it here, an agent built before that key keeps
            the chain it could build then - a model skipped for want of a key
            never comes back before a restart.
            """
            plan = entitlement().signature() if entitlement is not None else ""
            extra = getattr(credentials, "signature", None)
            return f"{plan}|{extra()}" if callable(extra) else plan

        return ModelAccess(
            credentials,
            on_spend=SpaceMeter(self.user_id, self.usage),
            prices=self.deployment.price_book(),
            unknown_price=self.deployment.unknown_price(),
            permits=(lambda key, name: entitlement().permits_model(key, name)) if entitlement is not None else None,
            signature=access_signature if entitlement is not None else None,
        )

    def _build(self) -> None:
        config = self._workspace_config()
        if self.layout is not None:
            # Before anything is made or mounted: the config must work in this
            # user's own workspace, whatever the config's allow_path_override says.
            workspace = self._require_bound_directory(
                Path(config.get_working_directory()),
                self.layout.workspace.parent,
                "The user's workspace",
            )
            if workspace != self.layout.workspace.resolve():
                raise WorkspaceBindingError(
                    f"The workspace of user {self.user_id} is {workspace}, not {self.layout.workspace.resolve()}"
                )
        else:
            workspace = Path(config.get_working_directory()).resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        isolated = self.require_isolation or isolation_enabled(config)
        container_id = self._start_container(config, workspace) if isolated else None
        if self.require_isolation and container_id is None:
            raise IsolationUnavailable(
                f"The workspace container for user {self.user_id} could not be started, and this "
                "server runs agents only in containers. Check isolation settings and Docker."
            )

        self.config = config
        if self._model_profiles is None:
            self._model_profiles = self._make_model_profiles(config)
        self._attach_model_profiles(config)
        self.container_id = container_id
        self.workspace_path = workspace
        self._move_memory_out_of_workspace()

        if self.layout is not None:
            self.conversations_path = self.layout.conversations
        else:
            self.conversations_path, _ = single_user_records(config)
        self.conversations_path.parent.mkdir(parents=True, exist_ok=True)
        # Protected (GRC2) mode: one KeyProvider/Keyring/EnvelopeCodec for this
        # user space. None in the default legacy mode (behaviour unchanged).
        # Single-user: local_vault пишет secrets.key в settings.logs_directory,
        # поэтому ROOT ищется там же, а не обязательно рядом с разговорами.
        secrets_path = (
            self.conversations_path.parent / "secrets.key"
            if self.layout is not None
            else Path(config.get_logs_directory()) / "secrets.key"
        )
        self.encryption: Optional[SpaceEncryption] = build_space_encryption(
            user_id=self.user_id,
            root=self.conversations_path.parent,
            environ=os.environ,
            secrets_path=secrets_path,
        )
        # What the workspace looked like before each turn, for Restore.
        self.checkpoints = Checkpoints(self.conversations_path.parent / "checkpoints")
        # One file per conversation, compressed and - with GRID_SECRETS_KEY -
        # encrypted, written in the background (core.conversation_store). The
        # old single file, if any, is moved into it on first load. In protected
        # mode the store writes GRC2 through the space's shared EnvelopeCodec
        # and the catalog shares the same chat-scope codec.
        # Legacy GRC1-кодек нужен и в protected-режиме: при явном
        # GRID_ENCRYPTION_LEGACY_READ=1 запечатанные GRC1-файлы должны читаться,
        # а не падать из-за отсутствия legacy-кодека — и для multi-user env,
        # и для single-user secrets.key.
        # GRC1 и GRC2 выводят разные ключи из исходного секрета, поэтому для
        # legacy reader нужен сам secret material, а не уже выведенный ROOT.
        legacy_secret = os.environ.get("GRID_SECRETS_KEY")
        if not legacy_secret and self.encryption is not None and secrets_path.is_file():
            try:
                legacy_secret = secrets_path.read_text(encoding="utf-8")
            except OSError:
                legacy_secret = None
        legacy_codec = ConversationCodec.from_secrets(legacy_secret)
        conv_store = ConversationStore(
            conversation_directory(self.conversations_path),
            legacy_codec,
            **(
                {
                    "envelope_codec": self.encryption.chat_codec,
                    "legacy_read": self.encryption.settings.legacy_read,
                }
                if self.encryption is not None
                else {}
            ),
        )
        catalog = (
            ContextCatalog(catalog_path(conv_store.directory), codec=self.encryption.chat_codec)
            if self.encryption is not None
            else None
        )
        try:
            self._guard_required_mode(catalog)
        except Exception:
            try:
                if catalog is not None:
                    catalog.close()
                conv_store.close()
                if self.encryption is not None:
                    self.encryption.close()
            except Exception:  # noqa: BLE001 - исходная ошибка важнее
                logger.warning("Could not clean up after required-mode guard", exc_info=True)
            raise
        self.conversations = ContextManager(
            max_history=config.get_max_history(),
            # Every chat is named by its id: starting the space must not add an empty one.
            create_initial_context=False,
            persist_path=str(self.conversations_path),
            # A chat with a turn on it is never let go of memory: the turn writes
            # into that bucket (core.context.ContextManager.evict).
            busy_probe=self.turns.is_busy,
            store=conv_store,
            catalog=catalog,
        )
        self._build_search(config)
        # The heavy half of every turn's trace, beside the conversations: what a
        # step holds and the message only names (web_chat.trace_store). A chat
        # keeps its steps' identity and timings; the payloads are read per step.
        self.trace_store = TraceStepStore(
            self.conversations_path.parent / TRACE_STEPS_DB,
            codec=self.encryption.chat_codec if self.encryption is not None else None,
        )
        # Chats whose stored traces were already checked for heavy steps.
        self._traces_settled: set[str] = set()

        self.personal_agents = (
            PersonalAgents(
                PersonalAgentStore(self.layout.personal_agents),
                lambda: self.deployment.personal_agents_policy,
            )
            if self.layout is not None
            else None
        )
        self.user_systems = (
            UserSystems(
                UserSystemStore(self.layout.user_systems),
                lambda: self.deployment.personal_agents_policy,
                self.fresh_config,
            )
            if self.layout is not None
            else None
        )
        self.built_systems = (
            SystemStore(self.layout.user_systems.parent / "built_systems")
            if self.layout is not None and not self.admin else None
        )
        self.registry = self._registry(config, self._configs_workdir, container_id)
        self._prepared.clear()

        logger.info(
            "Space ready: user=%s catalog=%s base=%s workdir=%s systems=%s",
            self.user_id,
            self.deployment.routing_path if self.deployment.catalog else "none",
            self.deployment.config_path,
            self.workspace_path,
            ", ".join(self.registry.keys()),
        )

    def _guard_required_mode(self, catalog: Optional[ContextCatalog]) -> None:
        """Fail-closed guard для GRID_ENCRYPTION_REQUIRED=1.

        В required-режиме нельзя молча стартовать поверх plaintext-остатков
        переписки: legacy single-file (и его .migrated-*/.migrating хвосты) и
        legacy-строки каталога должны быть сначала переведены явной миграцией
        (``python -m core.crypto.cli migrate ... --apply``). Явное окно
        GRID_ENCRYPTION_LEGACY_READ=1 снимает запрет на legacy-строки.
        Остальные plaintext-by-design пути перечислены в
        ``web_chat.encryption.PLAINTEXT_BY_DESIGN`` и docs/ru/maintenance.md#шифрование-и-ключи.
        """
        if self.encryption is None:
            return
        settings = self.encryption.settings
        if not (settings.protected and settings.required):
            return
        problems: list[str] = []
        artifacts = legacy_plaintext_artifacts(self.conversations_path)
        if artifacts and not settings.legacy_read:
            names = ", ".join(path.name for path in artifacts[:3])
            problems.append(
                f"legacy plaintext conversation file(s) present: {names}; "
                "run `python -m core.crypto.cli migrate --apply` first"
            )
        legacy_rows = catalog.legacy_plaintext_count() if catalog is not None else 0
        if legacy_rows and not settings.legacy_read:
            problems.append(
                f"chat catalog holds {legacy_rows} legacy plaintext row(s); "
                "run `python -m core.crypto.cli migrate --apply --stores catalog` "
                "or set GRID_ENCRYPTION_LEGACY_READ=1 for an explicit read window"
            )
        if problems:
            raise EncryptionUnavailable(
                "GRID_ENCRYPTION_REQUIRED=1 refuses to start: " + "; ".join(problems)
            )

    def _build_search(self, config: Config) -> None:
        """Создать производный индекс поиска рядом с разговорами (или None при отключении)."""
        self.search = None
        try:
            settings = getattr(self.deployment, "search", None) or config.get_search_config()
        except Exception:  # noqa: BLE001 - отсутствие search в конфиге не ломает space
            settings = config.get_search_config()
        if not settings.enabled:
            return
        conv_store = getattr(self.conversations, "store", None)
        if conv_store is None:
            return
        protected = None
        if self.encryption is not None:
            from web_chat.search.protected import ProtectedSearchProfile

            protected = ProtectedSearchProfile(
                provider=self.encryption.provider,
                user_id=self.user_id,
                codec=self.encryption.store_codec,
            )
        try:
            search = SearchService(
                SearchStore.path_of(conversation_directory(self.conversations_path)),
                settings,
                codec=None if protected is not None else getattr(conv_store, "codec", None),
                protected=protected,
                read_document=conv_store.read_one,
                exists_fn=lambda cid: conv_store.stat(cid) is not None,
                stat_fn=conv_store.stat,
                ids_fn=conv_store.ids,
                busy_probe=lambda: bool(self.turns.claimed_count),
                active_branch_provider=lambda root_id: self.conversations.get_context_metadata(root_id).get("active_branch"),
                catalog_search=lambda query, limit: self.conversations.search_conversations(query, limit=limit),
                config=config,
                start_worker=True,
            )
        except Exception:  # noqa: BLE001 - битый/недоступный индекс не должен мешать чатам
            logger.warning("Search index unavailable for %s", self.user_id, exc_info=True)
            if protected is not None and self.encryption is not None and self.encryption.settings.required:
                # Protected+required: a missing index must not silently fall back
                # to a plaintext search; surface the failure.
                raise
            return
        self.conversations.set_listener(search.on_event)
        self.search = search

    def _move_memory_out_of_workspace(self) -> None:
        """Move the memory a space kept in its workspace (``.grid/memory.sqlite``)
        to the layout's file beside it, once: the agents' commands reached it
        there. Done while the space is built, before anything opens it."""
        target = self.layout.memory if self.layout is not None else None
        if target is None or target.exists():
            return
        old = self.workspace_path / ".grid" / "memory.sqlite"
        if not old.is_file() or old.is_symlink():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            part = old.with_name(old.name + suffix)
            if part.is_file() and not part.is_symlink():
                os.replace(part, target.with_name(target.name + suffix))
        logger.info("Moved the memory of %s out of its workspace to %s", self.user_id, target)

    def _registry(
        self,
        config: Config,
        workdir: Optional[str],
        container_id: Optional[str],
        roots: Optional[ChatRoots] = None,
    ) -> SystemRegistry:
        """The systems of the space, loaded with *workdir*, their tools in
        *container_id*; for a chat with a space of its own, reaching *roots*."""
        build = functools.partial(self._build_factory, container_id=container_id, roots=roots)
        # The system configs of a laid-out space are bound to its workspace,
        # exactly like its base config; a one-user server keeps the CLI's
        # --path as an ordinary override, as it always was.
        binding = self._binding_for(roots)
        return SystemRegistry(
            base_config=config,
            catalog=self.deployment.catalog,
            build_factory=build,
            build_factory_for_key=build,
            working_directory=workdir,
            workspace_binding=binding,
            customize=self._customize_system_config,
            confined=self.require_isolation,
            credentials=lambda: self.model_access.credentials,
            extras=functools.partial(self._extra_systems, workdir, binding),
            admin=self.admin,
            rule_audience=self._current_rule_audience,
        )

    def _customize_system_config(self, system_key: str, config: Config) -> Any:
        """Подключить профили моделей и персональных агентов к конфигу системы."""
        self._attach_model_profiles(config)
        if self.personal_agents is not None:
            return self.personal_agents.apply(system_key, config)
        return None

    def _binding_for(self, roots: Optional[ChatRoots] = None) -> Optional[str]:
        """The directory the space's system configs are bound to, if any.

        A chat's own space wins over the user's; a one-user server binds
        nothing and keeps taking the CLI's ``--path`` as an override."""
        if roots is not None:
            return str(roots.chat)
        if self.layout is not None:
            return str(self.layout.workspace)
        return None

    @property
    def _configs_workdir(self) -> Optional[str]:
        """The working directory the space's system configs are loaded with."""
        return str(self.workspace_path) if self.layout else self.deployment.working_directory

    # -- профили моделей (core.model_profiles) -----------------------------
    def _model_profiles_path(self, config: Config) -> Path:
        """Файл персональных профилей вне workspace агентов."""
        if self.layout is not None:
            return self.layout.conversations.parent / "model_profiles.json"
        return Path(config.get_logs_directory()) / "model_profiles.json"

    def _make_model_profiles(self, config: Config) -> ModelProfiles:
        def server_providers() -> Dict[str, Any]:
            base = getattr(self, "config", None) or config
            return dict((getattr(base.config, "providers", None) or {}))

        def server_models() -> Dict[str, Any]:
            base = getattr(self, "config", None) or config
            return dict((getattr(base.config, "models", None) or {}))

        return ModelProfiles(
            personal_path=self._model_profiles_path(config),
            is_admin=self.admin,
            user_id=self.user_id,
            server_providers=server_providers,
            server_models=server_models,
            connected=self._profile_provider_connected,
        )

    def model_profile_service(self) -> ModelProfiles:
        """Сервис профилей этого пространства (лениво после загрузки конфига)."""
        if self._model_profiles is None:
            base = getattr(self, "config", None)
            if base is None:
                base = self._workspace_config()
            self._model_profiles = self._make_model_profiles(base)
        return self._model_profiles

    def _attach_model_profiles(self, config: Optional[Config]) -> None:
        if config is None:
            return
        setter = getattr(config, "set_model_profile_resolver", None)
        if callable(setter):
            try:
                setter(self.model_profile_service())
            except Exception:  # noqa: BLE001 - конфиг без профилей продолжает работать
                logger.exception("Не удалось подключить профили моделей к %s", config)

    def sync_model_profiles(self) -> None:
        """Перечитать конфиги после изменения персональных моделей/провайдеров."""
        configs: list[tuple[Optional[str], Config]] = []
        base = getattr(self, "config", None)
        if base is not None:
            configs.append((None, base))
        for system_key, factory in self._built_factories():
            cfg = getattr(factory, "config", None)
            if cfg is not None and all(cfg is not existing for _, existing in configs):
                configs.append((system_key, cfg))
        for system_key, cfg in configs:
            try:
                # reload читает файл системы без секции memory: без повторного
                # наследования агент теряет общую память пользователя.
                self._attach_model_profiles(cfg)
                cfg.reload()
                self._inherit_memory(cfg, system_key)
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось перечитать конфиг профилей")
        # Профили изменили модели/провайдеров: предупреждения диагностики,
        # закэшированные на ISSUES_TTL_SECONDS, больше не актуальны.
        invalidate = getattr(self, "_invalidate_registry_issues", None)
        if callable(invalidate):
            invalidate()

    def _profile_provider_connected(self, provider_id: str, spec: Any) -> bool:
        """Есть ли у этого пользователя право/ключ для провайдера прямо сейчас."""
        provider = spec
        if not isinstance(provider, ProviderConfig):
            if isinstance(spec, Mapping):
                try:
                    provider = ProviderConfig(**{k: v for k, v in spec.items() if k in ProviderConfig.model_fields})
                except Exception:  # noqa: BLE001
                    provider = None
            else:
                provider = None
        if provider is not None:
            creds = getattr(self.model_access, "credentials", None)
            available = getattr(creds, "available", None)
            if callable(available):
                # У аккаунта источник ключей авторитетен: False значит, что у
                # пользователя нет ни своего ключа, ни пула его тарифа. Ключи
                # оператора из окружения не должны делать провайдера подключённым.
                try:
                    return bool(available(provider))
                except Exception:  # noqa: BLE001
                    return False
            # Single-user / прямой ключ в конфиге или окружении.
            if getattr(provider, "api_key", None):
                return True
            env_name = getattr(provider, "api_key_env", None)
            if env_name and os.environ.get(env_name):
                return True
            try:
                keys = provider.keys()  # type: ignore[attr-defined]
                for key in keys:
                    if getattr(key, "api_key", None) or (
                        getattr(key, "api_key_env", None) and os.environ.get(key.api_key_env)
                    ):
                        return True
            except Exception:  # noqa: BLE001
                pass
        return False

    def _profile_catalog_filter(self, catalog: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """Оставить модели подключённых персональных источников и профиля."""
        try:
            service = self.model_profile_service()
            admin = service.admin_state()
            personal = service.personal_state()
            active_id, profile = service.active_profile(admin, personal)
        except Exception:  # noqa: BLE001 - без профилей поведение прежнее
            return catalog
        personal_providers = personal.get("providers") or {}
        personal_models = personal.get("models") or {}
        service_admin = bool(getattr(service, "is_admin", False))
        if (
            service_admin
            and not personal_providers
            and not personal_models
            and not personal.get("personal")
        ):
            return catalog
        from core.model_profiles import _provider_token_match

        active_is_personal = active_id in (personal.get("personal") or {})
        allowed = set(profile.get("providers") or []) if active_is_personal else set()
        server_providers = {}
        try:
            server_providers = dict((getattr(self.config.config, "providers", None) or {}))
        except Exception:  # noqa: BLE001
            pass
        result: Dict[str, Dict[str, Any]] = {}
        for key, spec in catalog.items():
            provider_id = str(spec.get("provider") or "")
            provider_spec = personal_providers.get(provider_id) or server_providers.get(provider_id)
            personal_entry = provider_id in personal_providers or key in personal_models
            # У не-админа без подключений каталог не показывается целиком:
            # каждая модель остаётся только при реально доступном провайдере.
            if personal_entry or not service_admin:
                if not self._profile_provider_connected(provider_id, provider_spec or {}):
                    continue
            if allowed and not any(
                _provider_token_match(token, provider_id, provider_spec) for token in allowed
            ):
                continue
            result[key] = spec
        return result

    def fresh_config(self, system_key: str) -> Config:
        """A new load of a system's config as its file says, for this space."""
        config = Config(
            str(self.deployment.system_config_path(system_key)),
            self._configs_workdir,
            workspace_binding=self._binding_for(),
            model_profiles=self.model_profile_service(),
        )
        return config

    def _extra_systems(
        self, workdir: Optional[str] = None, binding: Optional[str] = None
    ) -> List[ExtraSystem]:
        """The systems of this space beside the catalog's (SystemRegistry.refresh_extras),
        loaded with *workdir* - the space's own when None."""
        workdir = workdir if workdir is not None else self._configs_workdir
        binding = binding if binding is not None else self._binding_for()
        extras: List[ExtraSystem] = []
        store = self.deployment.created_store
        if self.admin and store is not None:
            for manifest in store.list():
                if manifest.status != "draft":
                    continue
                path = store.config_path(manifest.key)
                extras.append(
                    ExtraSystem(
                        key=manifest.key,
                        name=manifest.name,
                        description=manifest.description,
                        config_path=path,
                        load=lambda path=path: Config(
                            str(path),
                            workdir,
                            workspace_binding=binding,
                            model_profiles=self.model_profile_service(),
                        ),
                        routable=False,
                        badge="draft",
                        requires=tuple(manifest.requires),
                    )
                )
        if self.user_systems is not None and self.user_systems.enabled:
            for system in self.user_systems.list():
                try:
                    path = self.deployment.system_config_path(system.base)
                except KeyError:
                    logger.error("User system %s is built on '%s', which is gone; left out", system.key, system.base)
                    continue
                extras.append(
                    ExtraSystem(
                        key=system.key,
                        name=system.name,
                        description=system.description,
                        config_path=path,
                        load=lambda key=system.key: self.user_systems.build(key),
                        routable=system.active,
                        badge="mine",
                    )
                )
        if self.built_systems is not None:
            access = self._builder_access()
            for manifest in self.built_systems.list():
                if manifest.status == "archived":
                    continue
                extras.append(ExtraSystem(
                    key=access.system_key(manifest.key),
                    name=manifest.name,
                    description=manifest.description,
                    config_path=self.built_systems.config_path(manifest.key),
                    load=lambda key=manifest.key, access=access: access.load(
                        key,
                        str(self.workspace_path),
                        model_profiles=self.model_profile_service(),
                    ).bind_workspace(binding),
                    routable=manifest.status == "published",
                    badge="customized" if manifest.override_of else "mine",
                    requires=tuple(manifest.requires),
                    overrides=manifest.override_of,
                ))
        return extras

    def _workspace_config(self) -> Config:
        """The base config bound to this space's workspace.

        The workspace is the space's own with a layout; on a one-user server it
        is ``--path``, else the config's - or, when the config isolates its
        agents, ``workspace/user_<id>`` beside the config, so the container
        never mounts the config's directory itself.

        The directories the server derives (a laid-out user's workspace, the
        isolated one-user one) are bound, not offered as an override: they are
        where the container mounts this space's files, so
        ``settings.allow_path_override: false`` must not send them elsewhere.
        """
        config_path = str(self.deployment.config_path)
        if self.layout is not None:
            # As written, not resolved: _require_bound_directory must still see
            # a symlinked user directory before it collapses onto a sibling.
            return Config(config_path, workspace_binding=str(self.layout.workspace))
        config = Config(config_path, self.deployment.working_directory)
        if not isolation_enabled(config) or self.deployment.working_directory is not None:
            return config
        workspace = self.deployment.config_path.parent / "workspace" / f"user_{self.user_id}"
        return Config(config_path, workspace_binding=str(workspace))

    @staticmethod
    def _require_bound_directory(path: Path, root: Path, what: str) -> Path:
        """*path*, resolved, as a directory directly under *root* - or refuse.

        A space is one directory beside its siblings, never the root itself
        and never another space's; a resolved parent that is not *root* means
        a link out of it or a path from another layout, and the caller must
        not make, mount or hand that directory to a container.
        """
        raw = Path(path)
        raw_root = Path(root)
        # Judge the links before they are collapsed. Resolving both sides
        # first lets a symlinked user directory (users/alice -> users/bob)
        # pass as bob's own tree: alice and bob resolve to the same directory,
        # so the parent check cannot tell them apart (S1's residual hole).
        if raw_root.is_symlink():
            raise WorkspaceBindingError(
                f"{what} {raw} lives under the symlink {raw_root}: refusing to use it"
            )
        try:
            relative = raw.relative_to(raw_root)
        except ValueError:
            relative = None
        if relative is not None:
            current = raw_root
            for part in relative.parts:
                current = current / part
                if current.is_symlink():
                    raise WorkspaceBindingError(
                        f"{what} {raw} goes through the symlink {current}: refusing to use it"
                    )
        expected = raw.resolve()
        expected_root = raw_root.resolve()
        if expected.parent != expected_root:
            raise WorkspaceBindingError(
                f"{what} {expected} is not a directory under {expected_root}: refusing to use it"
            )
        return expected

    def _start_container(self, config: Config, workspace: Path) -> Optional[str]:
        manager = self._container_manager = self._manager(config)
        return self._container_in(manager, workspace)

    def _manager(self, config: Config) -> ContainerManager:
        return ContainerManager(config, enabled=True if self.require_isolation else None)

    def _container_in(
        self, manager: ContainerManager, workspace: Path, *, mounts: Optional[Dict[str, Path]] = None
    ) -> Optional[str]:
        """The ID of the user's container working in *workspace* - with the
        other spaces *mounts* names mounted too; None without one."""
        if not manager.enabled:
            return None
        try:
            if mounts:
                container = manager.get_or_create_container(self.user_id, workspace=workspace, mounts=mounts)
            else:
                container = manager.get_or_create_container(self.user_id, workspace=workspace)
        except Exception as exc:
            logger.warning("Failed to initialize container isolation for %s: %s", self.user_id, exc)
            return None
        if container:
            logger.info("Container ready for %s: %s", self.user_id, container.name)
            return container.id
        return None

    def _build_factory(
        self,
        config: Config,
        system_key: Optional[str] = None,
        *,
        container_id: Optional[str] = None,
        roots: Optional[ChatRoots] = None,
    ) -> AgentFactory:
        """One factory per system and workspace; history is shared so
        conversations survive routing.

        Every factory carries access to the store this user may build in. The
        factory of a chat with a space of its own reaches its other spaces
        (*roots*), and keeps its plan and memory in the user's space.
        """
        self._attach_model_profiles(config)
        self._inherit_memory(config, system_key)
        factory = AgentFactory(
            config=config,
            working_directory=config.get_working_directory(),
            context_manager=self.conversations,
            container_id=container_id,
            policy_config=self.deployment.policy_config,
            # Only the operator of this machine (the local single user, or an
            # admin) may let a system's own policy judge its tools; a server
            # with accounts judges every user with the operator's own config.
            allow_system_policy=bool(self.admin or self.local_cli_login),
            session_db_path=str(self.layout.agent_sessions) if self.layout else None,
            # Preserve the default system's historical session IDs. Other
            # systems get distinct IDs even if they reuse its agent keys.
            session_namespace=(system_key if self.layout and system_key != self.registry.default_key() else None),
            # Ключ системы фабрики: доверенная идентичность для границы
            # межсистемной передачи правил проекта (ставит хост, не аргумент модели).
            system_key=system_key or None,
            logs_directory=str(self.layout.logs) if self.layout else None,
            confine_tools=self.require_isolation,
            model_access=self.model_access,
            # A held call is a person waiting: this space tells that person's
            # phone, because the page they are looking at may be asleep.
            review_listener=self._review_hold,
        )
        factory.system_builder = self._builder_access()
        factory.project_store = self.project_store
        # Whose devices a chat of this space may work on, and where its tools act
        # (core.factory.execution, core.devices.execution): this user's.
        factory.execution_user = self.user_id
        # The user's own lazy tasks, as their chats' agents may see and change them
        # (tools/lazy_tools.py). None in a server that runs no lazy agents.
        factory.lazy_agents = self.lazy_chat()
        # A chat remembers at its own level, its project's and the user's (core.factory.memory),
        # in a file beside the workspace that the agents' commands cannot open.
        factory.memory_scopes = self.memory_scopes
        # Инструкции проекта владельца: снимок на ход и предложение агента
        # читает только этот хост (trusted binding); у гостевых пространств
        # привязка та же владельческая, но гостевой чат (created_by_guest
        # в metadata его корня) резолвится в None - секция туда не попадает.
        factory.project_instructions_snapshot = self.project_instructions_snapshot_for_context
        # Потомки broker-запусков внутри этой фабрики перепроверяют
        # актуальный выбор систем межсистемной передачи этим хост-методом перед новым запуском
        # (checker живёт только на фабрике, в снимок не встраивается).
        factory._project_instruction_audience = self._current_rule_audience
        # Наблюдаемость доставки: это пространство — владелецский приёмник
        # метаданных включения секции в запрос для всех фабрик пространства
        # (включая фабрики его систем у брокера). Текстов в событиях нет.
        factory.project_instructions_delivery_sink = self.record_project_instruction_delivery
        factory.project_instructions_propose = self.propose_project_instructions
        factory.project_instructions_propose_rule = self.propose_project_rule
        # Protected mode: memory content/payload and agent sessions are written
        # as GRC2 through the space's shared codecs (opt-in; None = legacy).
        if self.encryption is not None:
            factory.memory_codec = self.encryption.store_codec
            factory.session_codec = self.encryption.store_codec
        if self.layout is not None and self.layout.memory is not None:
            factory.memory_db = str(self.layout.memory)
            if roots is None:
                # The space's own root: the shared user identity is this space's,
                # never the directory a particular system config resolved to.
                factory.memory_root = str(self.layout.workspace)
        elif roots is None:
            # No layout (one-user server): a factory built for a directory chosen
            # for a chat must still remember in the space's own memory - root,
            # file and namespace of the shared user level do not change when the
            # user picks a catalog to work in. Project/chat levels key off the
            # server-owned scope keys (project.id, the chat space) inside the
            # same stable file.
            try:
                root, path, _identity = self.config.memory_location()
            except Exception:  # noqa: BLE001 - a config memory cannot be located in: its own rules at build time
                logger.warning("Stable memory location of %s unavailable", self.user_id, exc_info=True)
            else:
                factory.memory_root = str(root)
                factory.memory_db = str(path)
        # Every agent in the space learns the workspace-file link convention.
        sections = [FILE_LINKS_SECTION]
        if roots is not None:
            factory.extra_roots = {path: str(host) for path, host in roots.mounts().items()}
            # The code index reaches every space too: init_codegraph's default
            # reads the factory's roots (tools/codegraph_tools), and the MCP
            # servers are told them (core.factory.mcp), so an agent starts in
            # context of the whole filesystem it can see.
            mcp = getattr(factory, "mcp", None)
            if mcp is not None:
                mcp.roots_factory = factory
            # A project's chats plan in its tracker; the others in the user's.
            factory.tracker_directory = str(roots.project or roots.user)
            factory.memory_root = str(roots.user)
            project = self.project_store.get(roots.project_id) if roots.project_id else None
            sections.append(chat_spaces_section(roots, project.title if project else None))
        factory.instructions_builder.platform_sections = sections
        return factory

    def _inherit_memory(self, config: Config, system_key: Optional[str]) -> None:
        """A system whose config says nothing about memory remembers as the default one does.

        Memory is the user's, not a system's: a chat routed to a system the
        builder made (no ``memory:`` section) would otherwise neither recall nor
        store anything. Its settings come from the default system, with the
        provider its embeddings need; the system's own config file is untouched.
        A system that sets ``memory:`` - even ``enabled: false`` - keeps its own.
        """
        if "memory" in config.config.model_fields_set:
            return
        try:
            base = self.registry.config(self.registry.default_key())
        except Exception:  # noqa: BLE001 - no default to inherit from: the system's own settings
            return
        if base is config or "memory" not in base.config.model_fields_set:
            return
        settings = base.get_memory_config()
        config.config.memory = settings.model_copy(deep=True)
        provider = settings.embeddings.provider
        if provider and provider not in config.config.providers and provider in base.config.providers:
            config.config.providers[provider] = base.config.providers[provider].model_copy(deep=True)

    def _builder_access(self) -> Optional[BuilderAccess]:
        store = self.deployment.created_store if self.admin else self.built_systems
        if store is None:
            return None
        activity = self.activity

        def record(key: str, event: str, note: str) -> None:
            if activity is not None:
                activity.record_event(access.system_key(key), event, by=self.user_id, note=note)

        def changed() -> None:
            self.refresh_extras()
            if self.admin and self.on_systems_changed is not None:
                self.on_systems_changed()

        access = BuilderAccess(
            store=store,
            catalog=self.deployment.catalog,
            base_config=self.deployment.config,
            user_id=self.user_id,
            image=self.config.config.isolation.image,
            record=record,
            changed=changed,
            shared=self.admin,
            max_systems=None if self.admin else self.deployment.personal_agents_policy.max_systems,
            count_other=lambda: len(self.user_systems.list()) if self.user_systems is not None else 0,
            model_access=self.model_access,
        )
        return access

    @property
    def agent_sessions_path(self) -> Path:
        """The SQLite file of the agents' SDK sessions (AgentFactory's session_db_path)."""
        if self.layout is not None:
            return self.layout.agent_sessions
        return single_user_records(self.config)[1]

    @property
    def workspace_label(self) -> str:
        """The workspace as shown to the user: its path on a one-user server;
        on a shared one, where it lives on the server is not the user's business."""
        return str(self.workspace_path) if self.layout is None else "your workspace"

    # -- working directories of single chats ---------------------------------
    @property
    def can_choose_workspace(self) -> bool:
        """Whether a chat may work in a directory of its own: only on a
        one-user server - its user owns the machine - whose config lets the
        working directory be overridden."""
        return self.layout is None and bool(self.config.config.settings.allow_path_override)

    def conversation_workspace(self, context_id: Optional[str]) -> Path:
        """The directory the agents of chat *context_id* work in."""
        roots = self.chat_roots(context_id)
        if roots is not None:
            return roots.chat
        if not context_id or not self.can_choose_workspace:
            return self.workspace_path
        chosen = self.conversations.get_context_metadata(context_id).get(WORKSPACE_KEY)
        return Path(chosen) if chosen else self.workspace_path

    def workspace_label_of(self, context_id: Optional[str]) -> str:
        roots = self.chat_roots(context_id)
        if roots is not None:
            spaces = ["this chat's own space"]
            if roots.project_id is not None:
                project = self.project_store.get(roots.project_id)
                spaces.append(f"project {project.title if project else roots.project_id}")
            return " · ".join([*spaces, "your files"])
        if self.layout is not None:
            return self.workspace_label
        return str(self.conversation_workspace(context_id))

    # -- chat spaces -------------------------------------------------------
    def assign_chat_space(self, context_id: str, *, like: Optional[str] = None) -> Optional[str]:
        """Give new chat *context_id* a space of its own - or the space of chat
        *like*, which it continues. None where chats have no spaces."""
        if not self.chat_spaces:
            return None
        inherited = self.conversations.get_context_metadata(like).get(CHAT_SPACE_KEY) if like else None
        space_id = inherited if inherited and SPACE_ID.fullmatch(str(inherited)) else context_id
        if not SPACE_ID.fullmatch(space_id):
            return None
        self.conversations.update_context_metadata(context_id, {CHAT_SPACE_KEY: space_id})
        return space_id

    def chat_roots(self, context_id: Optional[str]) -> Optional[ChatRoots]:
        """The spaces chat *context_id* works with; None for a chat without a
        space of its own (made before chat spaces, or chat spaces off)."""
        if not self.chat_spaces or not context_id:
            return None
        metadata = self.conversations.get_context_metadata(context_id)
        space_id = metadata.get(CHAT_SPACE_KEY)
        if not space_id or not SPACE_ID.fullmatch(str(space_id)):
            return None
        # A branch belongs to the project of its conversation.
        root = self.conversations.branch_root(context_id)
        project_id = metadata.get("project_id")
        if root != context_id:
            project_id = self.conversations.get_context_metadata(root).get("project_id") or project_id
        project = None
        if project_id and SPACE_ID.fullmatch(str(project_id)) and self.project_exists(project_id):
            project = (self.layout.project_spaces / project_id).resolve()
        else:
            project_id = None
        return ChatRoots(
            chat=(self.layout.chat_spaces / space_id).resolve(),
            # The layout's workspace, not whatever a config resolved to: the
            # user's root is the same one the space itself works in.
            user=self.layout.workspace.resolve(),
            project=project,
            project_id=project_id,
        )

    def file_spaces(self, context_id: Optional[str]) -> tuple[Path, Dict[str, Path]]:
        """Where the files of chat *context_id* are: the directory paths start
        in, and the other spaces by the name a path gives them (``project/...``)."""
        roots = self.chat_roots(context_id)
        if roots is None:
            return self.conversation_workspace(context_id), {}
        # A chat's space exists from its first file on: an upload may come before its first turn.
        for directory in (roots.chat, roots.project):
            if directory is not None:
                directory.mkdir(parents=True, exist_ok=True)
        return roots.chat, roots.named()

    def memory_scopes(self, context_id: Optional[str]) -> Dict[str, tuple[str, str]]:
        """The memory levels chat *context_id* has besides its user's
        (core.factory.memory): level -> (key, title). Its own - one per space,
        or per conversation for a chat without one - and its project's."""
        if not context_id or not self.conversations.has_context(context_id):
            return {}
        root = self.conversations.branch_root(context_id)
        metadata = self.conversations.get_context_metadata(context_id)
        own = metadata.get(CHAT_SPACE_KEY) or root
        scopes: Dict[str, tuple[str, str]] = {}
        if SPACE_ID.fullmatch(str(own)):
            scopes["chat"] = (str(own), str(metadata.get("title") or ""))
        project_id = self.conversations.get_context_metadata(root).get("project_id") or metadata.get("project_id")
        project = self.project_store.get(project_id) if project_id and SPACE_ID.fullmatch(str(project_id)) else None
        if project is not None:
            scopes["project"] = (project.id, project.title)
        return scopes

    def _project_instructions_module(self):
        """Модуль инструкций проекта, если он подключён и доступен этому пространству.

        Сам модуль делает соседняя часть (web_chat.project_instructions);
        пока его нет или is_available(space) ложно, проектных инструкций у
        пространства нет - и это не ошибка хода.
        """
        try:
            import web_chat.project_instructions as module
        except Exception:  # noqa: BLE001 - модуль соседней части может ещё отсутствовать
            return None
        try:
            if not module.is_available(self):
                return None
        except Exception:  # noqa: BLE001 - недоступность не должна ронять ход
            logger.warning("Project instructions module unavailable", exc_info=True)
            return None
        return module

    def _instruction_registry_module(self):
        """Реестр правил проекта (web_chat.instruction_registry), если доступен.

        Ленивый импорт, как у legacy-модуля: реестр зависит от того же
        хранилища и кодека, поэтому недоступность определяем по нему же.
        Подменённые в тестах legacy-модули без полного API реестра
        (apply_action/block_state) реестр не активируют - снимок тогда
        читается прежним legacy-путём.
        """
        try:
            import web_chat.instruction_registry as registry
            import web_chat.project_instructions as legacy
        except Exception:  # noqa: BLE001 - модуль/зависимость недоступны: прежний путь
            return None
        try:
            # Реестр импортирует legacy-имена при своей загрузке; подмена
            # sys.modules в тестах без полного API реестра не активирует,
            # а загрузка реестра поверх такой подмены просто падает выше.
            if not all(
                hasattr(legacy, name)
                for name in ("read_state", "apply_action", "propose", "db_path", "is_available")
            ):
                return None
            if not legacy.is_available(self):
                return None
        except Exception:  # noqa: BLE001 - доступность не проверить: прежний путь
            return None
        return registry

    def _instruction_delivery_module(self):
        """Модуль наблюдаемости доставки (web_chat.instruction_delivery).

        Ленивый импорт, как у соседних модулей инструкций: его отсутствие
        не должно ронять ход — наблюдаемость деградирует в серверный лог.
        """
        try:
            import web_chat.instruction_delivery as module
        except Exception:  # noqa: BLE001 - модуль соседней части может отсутствовать
            return None
        return module

    def record_project_instruction_delivery(self, event: Dict[str, Any]) -> None:
        """Приёмник фабрик: метаданные включения секции в запрос запуска.

        Пишет событие (только метаданные пина/запуска, без текстов правил)
        в приватное хранилище этого пространства. Сбой записи запуск не
        ломает: в служебный лог уходит только тип ошибки.
        """
        module = self._instruction_delivery_module()
        if module is None:
            # Приёмника нет по-настоящему: поднимем, чтобы core отправил
            # событие в серверный лог вызывающего запуска.
            raise RuntimeError("instruction delivery module unavailable")
        try:
            module.record_delivery(self, event)
        except Exception:  # noqa: BLE001 - наблюдаемость не ломает ход
            logger.warning(
                "Instruction delivery record failed (%s)", type(sys.exc_info()[1]).__name__
                if sys.exc_info()[1] is not None else "error",
            )

    def _is_guest_created_context(self, context_id: Optional[str]) -> bool:
        """Чат создан гостем публичной ссылки проекта, а не владельцем.

        Реальная маркировка гостевого чата: ``create_topic`` в
        web_chat.project_share_api открывает контекст в пространстве
        владельца и ставит ему в metadata ``created_by_guest`` с именем
        гостя. Ветки такого чата наследуют корень, поэтому проверяем
        корень ветки и сам контекст. Одно гостевое сообщение в чате
        владельца маркировкой не является: чат от этого не становится
        гостевым, и ход владельца в нём идёт обычным порядком.

        Fail-closed: заданный ``context_id``, который не удалось подтвердить
        (контекста или его корня нет в пространстве, чтение метаданных
        упало или вернуло не словарь), тоже даёт ``True`` - вызывающие
        трактуют это как блокировку выдачи снимка и предложений. Иначе
        временный сбой стора превращал проверку гостя в пропуск. Без
        ``context_id`` проверки нет (``False``): снимок без контекста и
        так не строится, а предложения с пустым ``context_id`` идут
        прежним путём доверенной привязки фабрики хоста.
        """
        if not context_id:
            return False
        try:
            if not self.conversations.has_context(context_id):
                return True
            root = self.conversations.branch_root(context_id)
            if not root or not self.conversations.has_context(root):
                return True
            for marked in (root, context_id):
                metadata = self.conversations.get_context_metadata(marked)
                if not isinstance(metadata, dict):
                    return True
                if marked == context_id:
                    # Ветка в реальном сторе объявляет корень в своих
                    # metadata. branch_root() при отсутствующем корне
                    # откатывается на сам контекст - тогда подтверждённого
                    # корня нет, а маркер гостя мог остаться на нём.
                    declared_root = metadata.get("branch_root")
                    if declared_root and declared_root != root:
                        return True
                if str(metadata.get("created_by_guest") or "").strip():
                    return True
        except Exception:  # noqa: BLE001 - проверку не подтвердили: fail closed
            return True
        return False

    def _project_instructions_project_id(self, context_id: Optional[str]) -> Optional[str]:
        # Тот же резолв проекта, что в memory_scopes: по метаданным чата,
        # и только среди проектов этого пространства (чужой id не резолвится).
        if not context_id:
            return None
        try:
            if not self.conversations.has_context(context_id):
                return None
            # Гостевой чат живёт в пространстве владельца и несёт его
            # project_id, но инструкции владельца в гостевую ветку не идут.
            # Проверка здесь fail-closed вместе с повторными чтениями ниже:
            # любой сбой подтверждения привязки означает «снимка нет»,
            # а не снимок по частично прочитанным метаданным.
            if self._is_guest_created_context(context_id):
                return None
            root = self.conversations.branch_root(context_id)
            if not root or not self.conversations.has_context(root):
                return None
            metadata = self.conversations.get_context_metadata(context_id)
            root_metadata = self.conversations.get_context_metadata(root)
            if not isinstance(metadata, dict) or not isinstance(root_metadata, dict):
                return None
            project_id = root_metadata.get("project_id") or metadata.get("project_id")
            project = self.project_store.get(project_id) if project_id and SPACE_ID.fullmatch(str(project_id)) else None
            return project.id if project is not None else None
        except Exception:  # noqa: BLE001 - привязку не подтвердили: снимка нет
            return None

    def project_instructions_for_context(self, context_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """Снимок {"revision","user_text","agent_text"} проекта чата для одного хода.

        Только чаты владельца этого пространства: контекста в пространстве
        нет, чат создан гостем (created_by_guest у корня ветки) или чужой
        project_id не находится в сторе - во всех случаях None, и секция
        в промпт не добавляется.

        Источник P0 - опубликованные активные правила реестра: в снимок
        идут только enabled-правила, сгруппированные по происхождению
        (тексты правил через "\\n\\n", как в _block_for реестра). Реестр
        недоступен - прежний legacy read path (read_state) как запасной.
        """
        project_id = self._project_instructions_project_id(context_id)
        if project_id is None:
            return None
        registry = self._instruction_registry_module()
        if registry is not None:
            state = registry.read_registry(self, project_id)
            if isinstance(state, dict):
                rules = state.get("rules") or []

                def _active_block(origin: str) -> str:
                    return "\n\n".join(
                        str(rule.get("content") or "")
                        for rule in rules
                        if rule.get("origin") == origin and rule.get("enabled")
                    )

                return {
                    "revision": state.get("revision"),
                    "user_text": _active_block("user"),
                    "agent_text": _active_block("agent"),
                }
        module = self._project_instructions_module()
        if module is None:
            return None
        state = module.read_state(self, project_id)
        if not isinstance(state, dict):
            return None
        # Ходу нужны только текущие тексты и ревизия: proposals и history
        # (все прошлые тексты) в фабрику и дальше не тащим.
        return {
            "revision": state.get("revision"),
            "user_text": state.get("user_text") or "",
            "agent_text": state.get("agent_text") or "",
        }

    def _current_rule_audience(self, project_id: str, rule_id: str):
        """Актуальный выбор систем межсистемной передачи правила для broker.

        Пин хода мог устареть: владелец мог убрать систему из списка
        передачи правила или удалить правило после начала хода. Broker
        пересекает пин с этим текущим состоянием перед межсистемной
        доставкой; пустой список означает лишь, что в эту систему правило
        больше не передаётся. Нет проекта/правила или реестр не читается —
        ``None`` (отозвано), доставка fail-closed.
        """
        if not project_id or not rule_id:
            return None
        registry = self._instruction_registry_module()
        if registry is None:
            return None
        try:
            state = registry.read_registry(self, project_id)
        except Exception:  # noqa: BLE001 - реестр недоступен: считаем отозванным
            return None
        if not isinstance(state, dict):
            return None
        for rule in state.get("rules") or []:
            if isinstance(rule, dict) and rule.get("id") == rule_id:
                # Disabled — прежний выбор не действует: снятое с активности
                # правило брокеру не доставляется, как и удалённое.
                if not rule.get("enabled") or rule.get("_removed"):
                    return ()
                return tuple(rule.get("delivery_systems") or ())
        return None

    def project_instructions_snapshot_for_context(
        self, context_id: Optional[str]
    ) -> Optional["ProjectInstructionsSnapshot"]:
        """Структурированный снимок проекта чата для корневого хода.

        Та же доверенная привязка, что у legacy-текстового снимка выше:
        гость, чат без проекта и чужой project_id снимка не дают, а
        реестр при этом даже не спрашиваем. Источник — опубликованные
        активные правила реестра; legacy-запасной путь даёт синтетические
        правила без выбора систем (без межсистемной передачи; внутренние
        исполнители получают их как обычные правила пина).
        """
        project_id = self._project_instructions_project_id(context_id)
        if project_id is None:
            return None
        registry = self._instruction_registry_module()
        if registry is not None:
            state = registry.read_registry(self, project_id)
            if isinstance(state, dict):
                # coerce_snapshot сам отфильтрует неактивные и битые записи.
                return coerce_snapshot(
                    {
                        "project_id": project_id,
                        "revision": state.get("revision"),
                        "rules": state.get("rules") or [],
                    }
                )
        module = self._project_instructions_module()
        if module is None:
            return None
        state = module.read_state(self, project_id)
        if not isinstance(state, dict):
            return None
        snapshot = coerce_snapshot(
            {
                "project_id": project_id,
                "revision": state.get("revision"),
                "user_text": state.get("user_text") or "",
                "agent_text": state.get("agent_text") or "",
            }
        )
        return snapshot

    def propose_project_instructions(
        self, project_id: str, *, base_revision, content: str, reason: str, author_agent: str,
        context_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Предложение агента по полной замене агентского блока проекта.

        Автор строит хост из доверенного контекста запуска, а не из
        аргументов модели; пользовательский текст этим путём не пишется -
        его меняет только владелец через свой интерфейс модуля.
        context_id хода (если хост его знает) отличает гостевую ветку:
        из чата, созданного гостем, предложений не принимаем.
        """
        if self._is_guest_created_context(context_id):
            raise ProjectUnavailable("Project instructions are not available in a guest chat")
        module = self._project_instructions_module()
        if module is None:
            raise ProjectUnavailable("Project instructions are not available in this session")
        if self.project_store.get(project_id) is None:
            raise ProjectNotFound("Project not found")
        author = "agent:" + (str(author_agent).strip() or "engineering")
        result = module.propose(
            self, project_id, base_revision=base_revision, content=content, reason=reason, author=author
        )
        # propose() модуля возвращает полное состояние с history и pending
        # предложениями; агенту в ответ идут только статус, ревизия и id
        # его предложения - тексты ревизий в результат инструмента не пишем.
        if not isinstance(result, dict):
            return {"status": "proposed"}
        out: Dict[str, Any] = {"status": "proposed"}
        if result.get("revision") is not None:
            out["revision"] = result["revision"]
        proposals = result.get("proposals") or []
        if proposals and isinstance(proposals[-1], dict) and proposals[-1].get("id"):
            out["proposal_id"] = proposals[-1]["id"]
            out["pending_proposals"] = len(proposals)
        return out

    def propose_project_rule(
        self, project_id: str, *, base_revision, operation: str, reason: str, author_agent: str,
        rule_id: Optional[str] = None, title: Optional[str] = None, content: Optional[str] = None,
        section_id=_SECTION_UNSET, enabled: Optional[bool] = None, context_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Точечное предложение агента: создать/изменить/архивировать одно правило.

        Как и whole-block путь выше: автор строит хост из контекста запуска,
        из гостевой ветки предложений нет, в ответ - только статус, ревизия,
        id предложения и затронутое правило, без текстов ревизий.
        section_id по умолчанию _SECTION_UNSET (раздел не тронут); явный
        None или "" означает раздел «Общие».
        """
        if self._is_guest_created_context(context_id):
            raise ProjectUnavailable("Project instructions are not available in a guest chat")
        registry = self._instruction_registry_module()
        if registry is None:
            raise ProjectUnavailable("Project instruction registry is not available in this session")
        if self.project_store.get(project_id) is None:
            raise ProjectNotFound("Project not found")
        author = "agent:" + (str(author_agent).strip() or "engineering")
        # Id уже висящих предложений - чтобы после вызова найти своё новое,
        # а не гадать по порядку сортировки полного состояния реестра.
        try:
            before_ids = {
                p.get("id") for p in (registry.read_registry(self, project_id).get("proposals") or [])
                if isinstance(p, dict)
            }
        except Exception:  # noqa: BLE001 - снимок id только для ответа; сам вызов важнее
            before_ids = set()
        if section_id is _SECTION_UNSET:
            registry_section = registry.UNSET
        elif section_id is None or section_id == "":
            registry_section = None
        else:
            registry_section = str(section_id)
        result = registry.propose_rule(
            self, project_id, base_revision=base_revision, operation=operation,
            rule_id=rule_id, title=title, content=content, section_id=registry_section,
            enabled=enabled, reason=reason, author=author,
        )
        if not isinstance(result, dict):
            return {"status": "proposed", "operation": operation}
        out: Dict[str, Any] = {"status": "proposed", "operation": operation}
        if result.get("revision") is not None:
            out["revision"] = result["revision"]
        proposals = [p for p in (result.get("proposals") or []) if isinstance(p, dict)]
        own = next((p for p in proposals if p.get("id") not in before_ids), None)
        if own is None and proposals:
            own = proposals[-1]
        if own is not None and own.get("id"):
            out["proposal_id"] = own["id"]
            out["pending_proposals"] = len(proposals)
            if own.get("rule_id"):
                out["rule_id"] = own["rule_id"]
        return out

    # -- what goes with a chat or a project ------------------------------------
    def chat_space_ids(self, context_ids: List[str]) -> set:
        """The spaces chats *context_ids* work in."""
        found = set()
        for context_id in context_ids:
            space_id = self.conversations.get_context_metadata(context_id).get(CHAT_SPACE_KEY)
            if space_id and SPACE_ID.fullmatch(str(space_id)):
                found.add(str(space_id))
        return found

    async def release_chats(self, deleted: List[str], space_ids: set) -> List[str]:
        """After chats *deleted* went, the spaces they used - *space_ids* - that no
        other chat uses go to the trash, their runtimes close and their memory -
        and the memory of the chats themselves - is forgotten. The spaces released."""
        in_use = {
            str((view.get("metadata") or {}).get(CHAT_SPACE_KEY))
            for view in self.conversations.conversation_rows()
        }
        released = [space_id for space_id in sorted(space_ids) if space_id not in in_use]
        if self.chat_spaces:
            async with self._choosing:
                for space_id in released:
                    chat = (self.layout.chat_spaces / space_id).resolve()
                    for key in [key for key in self._chat_runtimes if key[0] == chat]:
                        self._runtime_used.pop(key, None)
                        await self._close_runtime(self._chat_runtimes.pop(key), remove=True)
                    await asyncio.to_thread(self._to_trash, chat, "chats")
        forgotten = {*released, *(context_id for context_id in deleted if SPACE_ID.fullmatch(context_id))}
        forgotten -= in_use
        await asyncio.to_thread(self._forget_memory, "chat", forgotten)
        # The agents' own history of the chats is theirs alone: it goes with
        # them, from the caches and from the session file (SessionManager).
        await asyncio.to_thread(self._forget_sessions, deleted)
        return released

    async def release_project(self, project_id: str) -> None:
        """A project was deleted: its space goes to the trash, the runtimes built
        for it close and its memory is forgotten. Its chats moved elsewhere."""
        if not SPACE_ID.fullmatch(str(project_id)):
            return
        if self.chat_spaces:
            directory = (self.layout.project_spaces / project_id).resolve()
            async with self._choosing:
                for key in [key for key in self._chat_runtimes if key[1] == directory]:
                    self._runtime_used.pop(key, None)
                    await self._close_runtime(self._chat_runtimes.pop(key), remove=True)
                await asyncio.to_thread(self._to_trash, directory, "projects")
        await asyncio.to_thread(self._forget_memory, "project", {project_id})

    def _to_trash(self, directory: Path, kind: str) -> None:
        trash = self.layout.trash if self.layout is not None else None
        if trash is None or not directory.is_dir() or directory.is_symlink():
            return
        target = trash / kind / f"{directory.name}-{int(time.time())}"
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(directory, target)
        logger.info("Moved %s of %s to the trash: %s", directory.name, self.user_id, target)

    def _forget_memory(self, level: str, keys: set) -> None:
        if not keys:
            return
        factory = self.registry.factory(self.registry.default_key())
        for key in keys:
            try:
                manager = factory.level_memory_manager(level, key, force=True)
                if manager is not None:
                    manager.forget_all()
            except Exception:  # noqa: BLE001 - memory that cannot go now stays; the chat is gone anyway
                logger.warning("Could not forget the %s memory %s of %s", level, key, self.user_id, exc_info=True)

    def _forget_sessions(self, deleted: List[str]) -> int:
        """Delete the agents' stored sessions of chats *deleted*; the rows removed.

        Every factory this space built keeps its history in the same session
        file, and its manager closes the chats' cached sessions and deletes
        their rows (core.managers.session_manager.delete_context_sessions): the
        first one deletes, the rest find nothing left to delete. A chat nobody
        ran an agent in had no session, and costs nothing.
        """
        context_ids = [context_id for context_id in deleted if context_id]
        if not context_ids:
            return 0
        removed = 0
        for _system, factory in self._built_factories():
            drop = getattr(factory, "delete_context_sessions", None)
            if not callable(drop):
                continue
            try:
                removed += drop(context_ids)
            except Exception:  # noqa: BLE001 - a session left behind is small; the chat is gone anyway
                logger.warning(
                    "Could not delete the agent sessions of %s", context_ids, exc_info=True
                )
        return removed

    def runtime_stats(self) -> Dict[str, Any]:
        """What this space holds in memory now: its chats and the agents' sessions.

        The admin page reads it per live space beside the process's own memory
        (web_chat.server's /api/admin/server): a space whose chats are all cold
        is catalog rows, and one whose sessions are closed holds no history but
        the file's. ``databases`` names the files this space owns, for the page
        to measure.
        """
        chats = self.conversations.stats()
        cached, max_cached = 0, None
        for _system, factory in self._built_factories():
            stats_of = getattr(factory, "sessions_stats", None)
            if not callable(stats_of):
                continue
            try:
                stats = stats_of()
            except Exception:  # noqa: BLE001 - telemetry never fails a request
                logger.debug("Could not read the sessions of a factory", exc_info=True)
                continue
            cached += int(stats.get("cached") or 0)
            limit = stats.get("max_cached")
            max_cached = limit if max_cached is None else max_cached + int(limit or 0)
        databases: Dict[str, Any] = {"catalog": chats.get("catalog")}
        if self.layout is not None:
            databases["agent_sessions"] = str(self.layout.agent_sessions)
            if self.layout.memory is not None:
                databases["memory"] = str(self.layout.memory)
        search = getattr(self, "search", None)
        search_stats: Dict[str, Any]
        if search is not None:
            try:
                search_stats = search.stats()
            except Exception:  # noqa: BLE001
                search_stats = {"enabled": True, "mode": None, "last_error": "stats unavailable"}
            databases["search"] = str(search.path)
        else:
            search_stats = {"enabled": False, "mode": None}
        return {
            "user": self.user_id,
            "chats": chats,
            "sessions": {"open": cached, "max_cached": max_cached},
            "databases": databases,
            "search": search_stats,
        }

    def empty_trash(self, older_than: float = TRASH_SECONDS) -> int:
        """Remove the spaces in the trash longer than *older_than* seconds; how many."""
        trash = self.layout.trash if self.layout is not None else None
        if trash is None or not trash.is_dir():
            return 0
        now, removed = time.time(), 0
        for kind in trash.iterdir():
            if not kind.is_dir() or kind.is_symlink():
                continue
            for entry in kind.iterdir():
                if entry.is_symlink() or now - entry.lstat().st_mtime < older_than:
                    continue
                # rmtree never follows a link out of the trash.
                shutil.rmtree(entry, ignore_errors=True) if entry.is_dir() else entry.unlink(missing_ok=True)
                removed += 1
        return removed

    # -- disk ------------------------------------------------------------------
    def storage_used(self) -> Optional[int]:
        """The bytes all the user's spaces hold, as last measured; a stale or
        missing measurement is taken again in the background (None until then)."""
        stale = self._storage_at is None or time.monotonic() - self._storage_at > STORAGE_STALE_SECONDS
        if stale and not self._measuring and self.layout is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._measuring = True
                self._spawn(asyncio.to_thread(self._measure_storage), "measure-storage")
        return self._storage_bytes

    def _measure_storage(self) -> int:
        try:
            roots = [self.workspace_path]
            if self.layout is not None:
                roots += [path for path in (self.layout.chat_spaces, self.layout.project_spaces, self.layout.trash) if path]
            total = sum(_disk_usage(root) for root in roots)
            self._storage_bytes, self._storage_at = total, time.monotonic()
            return total
        finally:
            self._measuring = False

    async def maintain(self) -> None:
        """Periodic upkeep of a space in use: idle chat runtimes go, so do old
        empty chats, the trash is emptied of old spaces, and the disk is
        measured again when stale."""
        await self.sweep_chat_runtimes()
        await self.prune_empty_chats()
        # Chats nobody worked on for a while go back to being catalog rows: the
        # space of a working user holds a few open chats, not every chat ever
        # (core.context.ContextManager.evict; a turn's chat and a dirty one stay).
        await asyncio.to_thread(self.conversations.evict)
        await asyncio.to_thread(self.empty_trash)
        self.storage_used()

    async def prune_empty_chats(self, older_than: float = EMPTY_CHAT_SECONDS) -> List[str]:
        """Delete the empty chats the server made by itself - at once; their
        ids. Chats the user made (created_by_web) are never pruned here, empty
        or not, whatever their age.

        A chat stays while a turn holds it, while it is the root of branches,
        and while its own space holds files (an upload before the first
        message): only what holds nothing goes.
        """
        busy = set(self.turns.claimed()) | {context for context, _turn, _task in self.turns.running_turns()}
        # The catalog's rows, not the chats: which of them hold nothing is
        # answered by their counts, and no conversation is parsed to find out.
        rows = self.conversations.conversation_rows()
        roots = {
            (row.get("metadata") or {}).get("branch_root")
            for row in rows
            if (row.get("metadata") or {}).get("branch_root")
        }
        doomed: List[str] = []
        for row in rows:
            context_id, metadata = row["id"], row.get("metadata") or {}
            if (
                row["message_count"]
                or context_id in busy
                or context_id in roots
                or metadata.get("active_branch")
                # A user's chat, even an empty one: only the user deletes it.
                or metadata.get("created_by_web")
                # A reference-only conversation of core.migration is empty by
                # design: it is the recorded target of a bootstrap, not a chat
                # nobody wrote in, so pruning it would lose that record.
                or metadata.get("migration")
            ):
                continue
            spaces = self.chat_roots(context_id)
            if spaces is not None and spaces.chat.is_dir() and any(spaces.chat.iterdir()):
                continue
            doomed.append(context_id)
        if not doomed:
            return []
        spaces = self.chat_space_ids(doomed)
        for context_id in doomed:
            self.conversations.delete_context(context_id)
        # Pruned chats were empty, so they hold no steps - unless one was
        # lightened just before its last message went; the rows go with them.
        self.forget_trace_steps(doomed)
        await self.release_chats(doomed, spaces)
        logger.info("Deleted %d empty chat(s) of %s", len(doomed), self.user_id)
        return doomed

    def tracker_dir(self, project_id: Optional[str] = None) -> Path:
        """Where the tracker of project *project_id* is - its space, with chat
        spaces - or the user's (the workspace) for none, or without chat spaces."""
        if (
            project_id
            and self.chat_spaces
            and SPACE_ID.fullmatch(str(project_id))
            and self.project_exists(project_id)
        ):
            directory = (self.layout.project_spaces / project_id).resolve()
            directory.mkdir(parents=True, exist_ok=True)
            return directory
        return self.workspace_path

    def project_trackers(self) -> Dict[str, Path]:
        """The projects whose space holds a tracker of its own, by id."""
        if not self.chat_spaces or self.layout.project_spaces is None:
            return {}
        found = {}
        for project in self.project_store.list():
            directory = self.layout.project_spaces / project.id
            if tracker_store.is_native(directory):
                found[project.id] = directory.resolve()
        return found

    def file_space_labels(self, context_id: Optional[str]) -> Dict[str, str]:
        """How the files page titles the other spaces of chat *context_id*."""
        roots = self.chat_roots(context_id)
        if roots is None:
            return {}
        labels = {"user": "Your files"}
        if roots.project_id is not None:
            project = self.project_store.get(roots.project_id)
            labels["project"] = f"Project · {project.title}" if project else "Project"
        return labels

    def checkpoint_roots(self, context_id: Optional[str]) -> Dict[str, Path]:
        """The directories a turn of chat *context_id* may change, by the name
        its changes are listed under ("" for its own)."""
        primary, others = self.file_spaces(context_id)
        return {"": primary, **others}

    def snapshot(self, context_id: Optional[str]) -> dict:
        """A checkpoint of every space a turn of the chat may change."""
        roots = self.checkpoint_roots(context_id)
        if list(roots) == [""]:
            return self.checkpoints.snapshot(roots[""])
        return {"spaces": {name: self.checkpoints.snapshot(path) for name, path in roots.items() if path.is_dir()}}

    def checkpoint_changes(self, before: dict, after: dict) -> List[dict]:
        """The files that differ between two of the chat's checkpoints, each
        named as its space's links name it."""
        if "spaces" not in before:
            return self.checkpoints.changes(before, after)
        found: List[dict] = []
        for name, old in before["spaces"].items():
            new = (after.get("spaces") or {}).get(name)
            if new is None:
                continue
            for change in self.checkpoints.changes(old, new):
                found.append({**change, "path": f"{name}/{change['path']}" if name else change["path"]})
        return found

    def restore_checkpoint(
        self, context_id: Optional[str], checkpoint: dict, turns: Optional[List[dict]] = None
    ) -> List[dict]:
        """Bring the chat's spaces back to *checkpoint*; the files that came back.

        The chat's own space comes back whole. Its project's and its user's are
        shared with other chats, so only what this chat's turns since changed
        comes back there - *turns*, each ``{"before", "after"}``, oldest first -
        and only where nobody changed the file after the chat's last turn. A
        turn without its "after" (kept before this) gives no such list: nothing
        of a shared space is put back for it.
        """
        if "spaces" not in checkpoint:
            return self.checkpoints.restore(self.conversation_workspace(context_id), checkpoint)
        restored: List[dict] = []
        roots = self.checkpoint_roots(context_id)
        for name, old in checkpoint["spaces"].items():
            path = roots.get(name)
            if path is None or str(path) != old.get("workspace"):
                # The chat left that project since: its files are not the chat's to put back.
                logger.info("Checkpoint space %r of %s is not the chat's now; left as it is", name, context_id)
                continue
            only = None if not name else self._own_changes(path, name, turns or [])
            if only is not None and not only:
                continue
            for change in self.checkpoints.restore(path, old, only=only):
                restored.append({**change, "path": f"{name}/{change['path']}" if name else change["path"]})
        return restored

    def _own_changes(self, path: Path, name: str, turns: List[dict]) -> set:
        """The files of shared space *name* this chat's *turns* changed and
        nobody changed after its last one."""
        mine: set = set()
        last_after = None
        for turn in turns:
            before = (turn.get("before") or {}).get("spaces", {}).get(name)
            after = (turn.get("after") or {}).get("spaces", {}).get(name)
            if before is None or after is None:
                continue
            mine.update(change["path"] for change in self.checkpoints.changes(before, after))
            last_after = after
        if last_after is None or not mine:
            return set()
        since = {change["path"] for change in self.checkpoints.changes(last_after, self.checkpoints.snapshot(path))}
        return mine - since

    def choose_workspace(self, context_id: str, path: str) -> Path:
        """Have chat *context_id* work in directory *path* from its first turn on.

        Only before the chat's first message: the agents' sessions and what
        they said refer to the files of one directory. The space's own
        workspace clears the choice. Returns the directory, resolved.
        """
        if not self.can_choose_workspace:
            raise WorkspaceChoiceError(
                "This server gives every chat the same workspace"
                + (" (the config sets allow_path_override: false)." if self.layout is None else ".")
            )
        raw = (path or "").strip()
        if not raw:
            raise WorkspaceChoiceError("Name a directory.")
        directory = Path(raw).expanduser()
        if not directory.is_absolute():
            raise WorkspaceChoiceError(f"Give the full path of the directory, not '{raw}'.")
        directory = directory.resolve()
        if not directory.is_dir():
            raise WorkspaceChoiceError(f"No such directory: {directory}")
        if directory == Path(directory.anchor):
            raise WorkspaceChoiceError("The root of the file system cannot be a workspace.")
        view = self.conversations.conversation_view(context_id)
        if view is None:
            raise KeyError(context_id)
        if view["messages"] or self.turns.is_busy(context_id):
            raise WorkspaceChoiceError("The working directory is chosen before the chat's first message.")
        chosen = None if directory == self.workspace_path else str(directory)
        self.conversations.update_context_metadata(context_id, {WORKSPACE_KEY: chosen})
        return directory

    async def registry_for(self, context_id: Optional[str]) -> SystemRegistry:
        """The systems chat *context_id* runs on: the space's own, those of
        the directory chosen for it, or those of its own space - built,
        container included, on first use."""
        roots = self.chat_roots(context_id)
        if roots is not None:
            return await self._chat_runtime(roots)
        directory = self.conversation_workspace(context_id)
        if directory == self.workspace_path:
            return self.registry
        async with self._choosing:
            chosen = self._chosen.get(directory)
            if chosen is None:
                # Loading configs and starting a container block: off the loop.
                chosen = await asyncio.to_thread(self._choose, directory)
                self._chosen[directory] = chosen
        return chosen.registry

    def registry_of(self, context_id: Optional[str]) -> SystemRegistry:
        """The systems chat *context_id* runs on, once :meth:`registry_for`
        has built them; the space's own before."""
        roots = self.chat_roots(context_id)
        if roots is not None:
            runtime = self._chat_runtimes.get(roots.key)
            return runtime.registry if runtime is not None else self.registry
        chosen = self._chosen.get(self.conversation_workspace(context_id))
        return chosen.registry if chosen is not None else self.registry

    async def memory_registry(self, context_id: Optional[str]) -> SystemRegistry:
        """The systems whose memory chat *context_id* uses. A chat with a space
        of its own remembers in the user's space, as the space's own systems
        do: showing its memory never starts its container."""
        if self.chat_roots(context_id) is not None:
            return self.registry
        return await self.registry_for(context_id)

    async def _chat_runtime(self, roots: ChatRoots) -> SystemRegistry:
        async with self._choosing:
            runtime = self._chat_runtimes.get(roots.key)
            if runtime is None:
                # Making directories, loading configs and starting a container block: off the loop.
                runtime = await asyncio.to_thread(self._build_chat_runtime, roots)
                self._chat_runtimes[roots.key] = runtime
                # Closed under the lock: a chat's next runtime must not find the
                # container its last one is still removing.
                for old in self._take_idle_runtimes(keep=roots.key):
                    await self._close_runtime(old, remove=True)
            self._runtime_used[roots.key] = time.monotonic()
        return runtime.registry

    def _build_chat_runtime(self, roots: ChatRoots) -> ChosenWorkspace:
        """The config, container and systems of a chat with a space of its own."""
        if self.layout is None:
            raise WorkspaceBindingError(f"Chat space {roots.chat} has no layout to belong to")
        # Before anything is made or mounted: every directory this runtime
        # mounts is this user's own, and the chat's is one of their chats.
        bound = [
            (roots.chat, self.layout.chat_spaces, "The chat's space"),
            (roots.user, self.layout.workspace.parent, "The user's space"),
        ]
        if roots.project is not None:
            bound.append((roots.project, self.layout.project_spaces, "The project's space"))
        for directory, root, what in bound:
            self._require_bound_directory(directory, root, what)
        if roots.user.resolve() != self.layout.workspace.resolve():
            raise WorkspaceBindingError(
                f"The user's space {roots.user} is not the workspace of user {self.user_id}"
            )
        for directory in (roots.chat, roots.project):
            if directory is not None:
                directory.mkdir(parents=True, exist_ok=True)
        config = Config(str(self.deployment.config_path), workspace_binding=str(roots.chat.resolve()))
        manager: Optional[ContainerManager] = None
        container_id: Optional[str] = None
        if self.require_isolation or isolation_enabled(config):
            manager = self._manager(config)
            container_id = self._container_in(manager, roots.chat, mounts=roots.mounts())
            if self.require_isolation and container_id is None:
                raise IsolationUnavailable(f"The container of chat space {roots.chat.name} could not be started.")
        runtime = ChosenWorkspace(roots.chat, config, container_id, manager)
        runtime.registry = self._registry(config, str(roots.chat), container_id, roots)
        logger.info(
            "Chat space ready: user=%s chat=%s project=%s container=%s",
            self.user_id, roots.chat.name, roots.project_id, container_id,
        )
        return runtime

    def _busy_runtimes(self) -> set:
        """The runtimes a turn is claimed or running in now."""
        busy = set()
        contexts = set(self.turns.claimed()) | {context for context, _turn, _task in self.turns.running_turns()}
        for context_id in contexts:
            roots = self.chat_roots(context_id)
            if roots is not None:
                busy.add(roots.key)
        return busy

    def _take_idle_runtimes(
        self, *, keep: Optional[tuple] = None, idle_seconds: Optional[float] = None
    ) -> List[ChosenWorkspace]:
        """Take out the least recently used idle chat runtimes beyond
        :data:`MAX_CHAT_RUNTIMES`, and, given *idle_seconds*, every idle one
        unused that long; the caller closes them."""
        busy = self._busy_runtimes()
        now = time.monotonic()
        candidates = sorted(
            (key for key in self._chat_runtimes if key != keep and key not in busy),
            key=lambda key: self._runtime_used.get(key, 0.0),
        )
        excess = max(0, len(self._chat_runtimes) - MAX_CHAT_RUNTIMES)
        doomed = candidates[:excess]
        if idle_seconds is not None:
            doomed += [
                key for key in candidates[excess:] if now - self._runtime_used.get(key, 0.0) >= idle_seconds
            ]
        taken = []
        for key in doomed:
            runtime = self._chat_runtimes.pop(key)
            self._runtime_used.pop(key, None)
            self._prepared = {prepared for prepared in self._prepared if prepared[0] != runtime.path}
            taken.append(runtime)
        return taken

    async def sweep_chat_runtimes(self, idle_seconds: float = CHAT_RUNTIME_IDLE_SECONDS) -> int:
        """Drop the chat runtimes nobody used for *idle_seconds*; how many."""
        if not self._chat_runtimes:
            return 0
        async with self._choosing:
            doomed = self._take_idle_runtimes(idle_seconds=idle_seconds)
            for runtime in doomed:
                await self._close_runtime(runtime, remove=True)
        return len(doomed)

    async def _close_runtime(self, runtime: ChosenWorkspace, *, remove: bool = False) -> None:
        """Close a runtime's systems and stop - or, *remove*, remove - its container."""
        try:
            await self._drain_memory_tasks(runtime.registry)
            await runtime.registry.close()
        except Exception:
            logger.exception("Closing the systems working in %s failed", runtime.path)
        finally:
            if runtime.manager is not None and runtime.container_id:
                stop = runtime.manager.remove_container if remove else runtime.manager.stop_container
                await asyncio.to_thread(stop, self.user_id, runtime.container_id)

    async def _drain_memory_tasks(self, *registries: SystemRegistry) -> None:
        """Дождаться фоновых записей памяти фабрик до закрытия их backend'ов.

        Выгрузка пространства/чата во время извлечения памяти иначе закрывает
        SQLite manager под работающей задачей, и запись хода теряется.
        """
        tasks = []
        for registry in registries:
            if registry is None:
                continue
            try:
                factories = registry.built_factories().values()
            except Exception:  # noqa: BLE001 - закрытие не должно падать из-за статистики
                continue
            for factory in factories:
                tasks.extend(
                    task for task in list(getattr(factory, "__dict__", {}).get("_memory_tasks", ()))
                    if not task.done()
                )
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _choose(self, directory: Path) -> ChosenWorkspace:
        config = Config(str(self.deployment.config_path), str(directory))
        if Path(config.get_working_directory()).resolve() != directory:
            raise WorkspaceChoiceError(f"The config does not let the agents work in {directory}.")
        manager: Optional[ContainerManager] = None
        container_id: Optional[str] = None
        if self.require_isolation or isolation_enabled(config):
            manager = self._manager(config)
            container_id = self._container_in(manager, directory)
            if self.require_isolation and container_id is None:
                raise IsolationUnavailable(f"The container for {directory} could not be started.")
        chosen = ChosenWorkspace(directory, config, container_id, manager)
        chosen.registry = self._registry(config, str(directory), container_id)
        logger.info("Workspace ready: user=%s workdir=%s container=%s", self.user_id, directory, container_id)
        return chosen

    # -- systems -----------------------------------------------------------
    @property
    def factory(self) -> AgentFactory:
        """Factory of the default system - the entry point for warm-up and voice."""
        return self.registry.factory(self.registry.default_key())

    async def resolve_turn(
        self,
        message: str,
        *,
        system_key: Optional[str] = None,
        agent_key: Optional[str] = None,
        context_id: Optional[str] = None,
    ) -> Resolution:
        """Pick the system and agent for *message*; ``None`` means route it.
        The factory resolved works in the chat's directory."""
        previous = None
        if context_id:
            metadata = self.conversation_metadata(context_id)
            if metadata.get("routed_system") and metadata.get("routed_agent"):
                previous = (metadata["routed_system"], metadata["routed_agent"])
        registry = await self.registry_for(context_id)
        return await registry.resolve(
            message, system_key=system_key, agent_key=agent_key, previous=previous
        )

    async def warm_agent(
        self, agent_key: str, system_key: Optional[str] = None, *, context_id: Optional[str] = None
    ) -> None:
        """Build an agent ahead of the first message that needs it, for the
        directory chat *context_id* works in."""
        registry = await self.registry_for(context_id)
        system = system_key or registry.default_key()
        prepared = (self.conversation_workspace(context_id), system, agent_key)
        async with self._lock:
            if prepared in self._prepared:
                return
            await registry.factory(system).create_agent(agent_key)
            self._prepared.add(prepared)
            logger.info("Prepared agent for %s: %s/%s in %s", self.user_id, system, agent_key, prepared[0])

    async def warm_default_agent(self) -> None:
        system = self.registry.default_key()
        await self.warm_agent(self.registry.config(system).get_default_agent(), system)

    def schedule_warmup(self) -> None:
        """Warm the default agent in the background; a newer request replaces an older one."""
        if self._warmup is not None:
            self._warmup.cancel()
        self._warmup = self._spawn(self.warm_default_agent(), "warm-default-agent")

    def _spawn(self, coro: Any, name: str) -> asyncio.Task:
        """Run *coro* in the background, owned by the space until it finishes."""
        task = asyncio.get_running_loop().create_task(coro, name=name)
        self._background.add(task)
        task.add_done_callback(self._background_done)
        return task

    def _background_done(self, task: asyncio.Task) -> None:
        self._background.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning(
                "Background task %s failed", task.get_name(), exc_info=task.exception()
            )

    def admit_turn(self, turn: Any = None) -> Optional[str]:
        """None when the user may start a turn now (it is counted), or why not.

        *turn* is the turn asking for admission; its own claim is not counted
        against it (web_chat.turns.TurnBoard.running_turns_count).
        """
        if self.limits is None:
            return None
        return self.limits.admit(self.turns.running_turns_count(turn))

    def record_usage(self, tokens_in: int, tokens_out: int) -> None:
        """Add a finished turn's tokens to the user's day (web_chat.limits)."""
        if self.turn_counter is None or not (tokens_in or tokens_out):
            return
        try:
            self.turn_counter.count_tokens(self.user_id, tokens_in, tokens_out)
        except Exception:
            logger.exception("Adding the user's token usage for the day failed")

    # -- personal agents -----------------------------------------------------
    def change_personal_agents(self, edit: Callable[[PersonalAgents], T]) -> T:
        """Apply *edit* to the personal agents, then bring configs and factories
        up to date: the next turn uses the agents as they are now."""
        if self.personal_agents is None:
            raise PersonalAgentError("Personal agents need a server with accounts.")
        result = edit(self.personal_agents)
        factories = self.registry.built_factories()
        for system, keys in self.registry.recustomize().items():
            for key in keys:
                if system in factories:
                    factories[system].forget_agent(key)
                self._prepared.discard((self.workspace_path, system, key))
        return result

    # -- user systems --------------------------------------------------------
    def change_user_systems(self, edit: Callable[[UserSystems], T]) -> T:
        """Apply *edit* to the user's systems; the next turn runs them as they are now."""
        if self.user_systems is None:
            raise UserSystemError("Systems of your own need a server with accounts.")
        result = edit(self.user_systems)
        self.refresh_extras()
        return result

    def refresh_extras(self) -> None:
        """The space's own systems changed: the registry asks again, built agents go."""
        registries = self._registries()
        before = {system.key for system in self.registry.systems() if system.badge}
        for registry in registries:
            registry.refresh_extras()
        after = {system.key for system in self.registry.systems() if system.badge}
        self._prepared = {prepared for prepared in self._prepared if prepared[1] not in before | after}

    # -- action reviews ----------------------------------------------------
    def _registries(self) -> list[SystemRegistry]:
        """Все реестры пространства: основного и рабочих областей."""
        return [
            self.registry,
            *(chosen.registry for chosen in self._chosen.values()),
            *(runtime.registry for runtime in getattr(self, "_chat_runtimes", {}).values()),
        ]

    def _invalidate_registry_issues(self) -> None:
        """Сбросить кэш диагностики во всех реестрах после смены профиля."""
        for registry in self._registries():
            invalidate = getattr(registry, "invalidate_issues", None)
            if callable(invalidate):
                invalidate()

    def _built_factories(self) -> list[tuple[str, AgentFactory]]:
        """(system, factory) of every factory built so far, in every workspace."""
        registries = self._registries()
        return [item for registry in registries for item in registry.built_factories().items()]

    def pending_action_reviews(self) -> list[dict[str, Any]]:
        """Pending reviews from the factories that have handled a turn."""
        reviews: list[dict[str, Any]] = []
        for system_key, factory in self._built_factories():
            gate = getattr(factory, "action_gate", None)
            if gate is None:
                continue
            reviews.extend(
                {**review, "system_key": system_key}
                for review in gate.pending_reviews()
            )
        return sorted(reviews, key=lambda item: item["created_at"])

    def awaiting_approval(self) -> Dict[str, list[dict[str, Any]]]:
        """Calls held for the user's answer right now, by the chat they wait in.

        Only calls that wait (a turn is running and holds them) and that the user
        may answer from the chat (``approvals: user``): what the rail marks and
        the browser notifies about (web_chat/js/ui/alerts.js).
        """
        found: Dict[str, list[dict[str, Any]]] = {}
        for _, factory in self._built_factories():
            gate = getattr(factory, "action_gate", None)
            if gate is None or gate.config.approvals != "user":
                continue
            for review in gate.pending_reviews():
                if review["waiting"] and review.get("context_id"):
                    found.setdefault(review["context_id"], []).append(
                        {"approval_id": review["approval_id"], "tool": review["tool"],
                         "created_at": review["created_at"]})
        return found

    def resolve_action_review(self, approval_id: str, *, approve: bool) -> bool:
        """Resolve an action review without exposing this capability to agents."""
        for _, factory in self._built_factories():
            gate = getattr(factory, "action_gate", None)
            if gate is not None and gate.resolve_review(approval_id, approve=approve):
                return True
        return False

    def answer_action_review(
        self, context_id: str, approval_id: str, *, approve: bool, remember: bool = False
    ) -> bool:
        """The user's answer, from the chat of *context_id*, to a call held there.

        Only where the policy lets users answer (``approvals: user``), and only
        for a review that came from this conversation. Reaches no agent tool:
        the chat socket is the user's.
        """
        for _, factory in self._built_factories():
            gate = getattr(factory, "action_gate", None)
            if gate is None or gate.config.approvals != "user":
                continue
            if gate.resolve_review(approval_id, approve=approve, remember=remember, context_id=context_id):
                return True
        return False

    # -- telling a phone whose page is asleep ---------------------------------
    @property
    def push(self) -> PushSender:
        """This user's browsers, reached by Web Push (web_chat.push).

        Built on first use: a server nobody has subscribed on writes no key and
        opens no file.
        """
        if self._push_sender is None:
            self._push_sender = push.sender_for(
                self.deployment.config_path.parent, self.user_id, send=self._push_transport
            )
        return self._push_sender

    #: How a notification reaches the push service; tests put a recorder here.
    _push_transport: Optional[Callable[[dict[str, Any], str, Any], None]] = None

    def _chat_title(self, context_id: str) -> str:
        """What the user calls the chat a notification is about.

        Read from that chat's catalog row: telling a phone about an answer must
        not parse every conversation of the space to name one.
        """
        from web_chat.files.views import conversation_title

        row = self.context_manager().conversation_summary(context_id)
        return conversation_title(row) if row is not None else "New chat"

    def _tell(self, message: dict[str, Any]) -> None:
        """Send one notification beside the turn, if anyone is subscribed."""
        sender = self.push
        if not len(sender.store):
            return

        async def deliver() -> None:
            try:
                await sender.anotify(message)
            except Exception:  # a phone that cannot be told must not fail a turn
                logger.warning("Push notification failed", exc_info=True)

        try:
            self.turns.spawn(deliver(), name="push-notification")
        except RuntimeError:  # no loop (a test, a shutdown): nothing to tell
            pass

    def notify_answer(self, context_id: str, text: str = "", agent: str = "") -> None:
        """A turn of this space ended with an answer: tell the user's phone.

        This is the moment no page can see while a phone holds the browser in
        the background - the reason the notification starts here (web_chat.push).
        """
        self._tell(
            push.answer_message(
                context_id=context_id, title=self._chat_title(context_id), text=text, agent=agent
            )
        )

    def _review_hold(self, review: dict[str, Any]) -> None:
        """The action policy's listener: a call waits for this user's answer."""
        try:
            self.notify_approval(review)
        except Exception:  # telling a phone must never refuse an agent's call
            logger.warning("Could not notify about a held call", exc_info=True)

    def notify_approval(self, review: dict[str, Any]) -> None:
        """A call of a running turn waits for the user's Allow/Decline."""
        context_id = review.get("context_id")
        if not context_id:
            return
        self._tell(
            push.approval_message(
                context_id=context_id,
                title=self._chat_title(context_id),
                tool=str(review.get("tool") or "a tool"),
                approval_id=str(review.get("approval_id") or ""),
            )
        )

    def policy_filters(self) -> Optional[dict[str, Any]]:
        """The user's policy switch - every filter and the default - or None when
        the chat runs without an action policy."""
        policy = self.deployment.action_policy
        if policy is None:
            return None
        return {
            "default": policy.default_filter,
            "approvals": policy.approvals,
            "filters": [
                {"key": key, "label": item.label, "description": item.description}
                for key, item in policy.filters.items()
            ],
        }

    def set_policy_filter(self, context_id: str, name: str) -> bool:
        """Run conversation *context_id* under filter *name* from now on, its
        running turn included. False for a filter the policy does not offer."""
        policy = self.deployment.action_policy
        if policy is None or name not in policy.filters:
            return False
        self.conversations.update_context_metadata(context_id, {POLICY_FILTER_KEY: name})
        for _, factory in self._built_factories():
            if getattr(factory, "action_gate", None) is not None:
                factory.set_policy_filter(context_id, name)
        return True

    # -- предпочтение модели чата (web_chat.model_preference) ----------------
    def model_preferences(self, context_id: str) -> Any:
        """Карта предпочтений модели чата из его метаданных (v2, per system/agent).

        Порченная запись бросает ``ModelPreferenceError``: ход отказывается,
        а не подменяет выбор тихим Auto.
        """
        from web_chat.billing.model_preference import stored_preferences

        return stored_preferences(self.conversations.get_context_metadata(context_id))

    def set_model_preferences(self, context_id: str, preferences: Any) -> None:
        """Сохранить карту предпочтений чата (только этот чат, не конфиг)."""
        from web_chat.billing.model_preference import KEY

        self.conversations.update_context_metadata(context_id, {KEY: preferences.to_dict()})

    def _preference_catalog_specs(
        self,
        models: Dict[str, Any],
        context_id: Optional[str] = None,
        *,
        keep_keys: Any = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Спецификации моделей с аккаунтным фильтром предложения (общий фильтр).

        ``keep_keys`` — ключи цепочки агента: они не режутся фильтром корневого
        ``providers.use`` (иначе живая цепочка вида chatgpt-моделей при корневом
        openrouter пропадала из попапа целиком), но оператор-только провайдеры
        остаются реальным правом и исключаются всегда.
        """
        catalog: Dict[str, Dict[str, Any]] = {}
        for key, model in models.items():
            dump = getattr(model, "model_dump", None)
            if callable(dump):
                try:
                    catalog[key] = dict(dump(exclude_none=True))
                except TypeError:
                    catalog[key] = dict(dump())
            elif isinstance(model, dict):
                catalog[key] = dict(model)
        access = None
        builder = getattr(self, "_builder_access", None)
        if callable(builder):
            try:
                access = builder()
            except Exception:
                access = None
        if access is not None:
            try:
                offered = set(access.allowed_models())
                providers = set(access.providers())
            except Exception:
                offered, providers = set(), set()
            if offered:
                operator_only: set = set()
                operator_fn = getattr(access, "operator_only_providers", None)
                if callable(operator_fn):
                    try:
                        operator_only = set(operator_fn())
                    except Exception:
                        operator_only = set()
                keep = {
                    key
                    for key in (keep_keys or ())
                    if key in catalog
                    and catalog[key].get("provider") not in operator_only
                }
                filtered = {
                    key: spec
                    for key, spec in catalog.items()
                    if key in offered and spec.get("provider") in providers
                }
                # Ключи живой цепочки возвращаем с их настоящими спеками;
                # порядок восстанавливает вызывающий код (каталог цепочки).
                for key in keep:
                    filtered[key] = catalog[key]
                catalog = filtered
        return self._profile_catalog_filter(catalog)

    def model_preference_catalog(
        self, system_key: Optional[str] = None, context_id: Optional[str] = None
    ) -> Dict[str, Dict[str, Any]]:
        """Каталог моделей, реально разрешимых в системе чата, спецификациями.

        Источник — разрешённый набор моделей системы (``config.models``):
        ключ, которого там нет, strict-manual всё равно не построит.
        Аккаунту без админки набор дополнительно урезается до предложенного
        ему каталога общего реестра (``allowed_models`` и провайдеры вызова),
        как у редактора цепочек; без аккаунтов (single-user) фильтра нет —
        тарифный runtime-гейт фабрики остаётся последней проверкой.
        """
        # Реестр именно рабочей папки чата: ключ обязан разрешаться в его конфиге.
        registry = self.registry_of(context_id) if context_id else self.registry
        system = system_key or registry.default_key()
        resolved = registry.config(system)
        inner = resolved.config
        # Системный список (orchestrate) обязан содержать живую цепочку
        # дефолтного агента: иначе её модели режет корневой provider.use.
        keep: List[str] = []
        default_agent = getattr(getattr(inner, "settings", None), "default_agent", None)
        if not default_agent:
            agents = getattr(inner, "agents", None) or {}
            default_agent = next(iter(agents), None) if isinstance(agents, dict) else None
        if default_agent:
            keep = self._chain_of_agent(resolved, default_agent)
        models = inner.models or {}
        return self._preference_catalog_specs(models, context_id, keep_keys=keep)

    def _chain_of_agent(self, resolved: Any, agent_key: Optional[str]) -> List[str]:
        """Цепочка моделей агента в порядке конфига (свежая: config() уже перечитал файл)."""
        inner = resolved.config
        agent_cfg = None
        for getter_holder in (resolved, inner):
            getter = getattr(getter_holder, "get_agent", None)
            if callable(getter):
                agent_cfg = getter(agent_key)
                break
        if agent_cfg is None:
            agents = getattr(inner, "agents", None) or {}
            agent_cfg = agents[agent_key] if isinstance(agents, dict) else agents.get(agent_key)
        model_keys = getattr(agent_cfg, "model_keys", None)
        if callable(model_keys):
            return list(model_keys())
        raw = getattr(agent_cfg, "model", None)
        return list(raw) if isinstance(raw, (list, tuple)) else [raw] if raw else []

    def model_chain(
        self,
        system_key: Optional[str] = None,
        agent_key: Optional[str] = None,
        context_id: Optional[str] = None,
    ) -> List[str]:
        """Цепочка моделей пары (система, агент) в её порядке."""
        registry = self.registry_of(context_id) if context_id else self.registry
        system = system_key or registry.default_key()
        return self._chain_of_agent(registry.config(system), agent_key)

    def model_chain_revision(
        self,
        system_key: Optional[str] = None,
        agent_key: Optional[str] = None,
        context_id: Optional[str] = None,
    ) -> str:
        """Ревизия цепочки: штамп файла конфига + сама цепочка (для кэша UI)."""
        import hashlib

        from core import user_config

        registry = self.registry_of(context_id) if context_id else self.registry
        system = system_key or registry.default_key()
        resolved = registry.config(system)
        chain = self._chain_of_agent(resolved, agent_key)
        path = getattr(resolved, "config_path", None)
        stamp: Any = None
        if path is not None:
            try:
                stamp = user_config.stamp(path)
            except Exception:
                stamp = None
        return hashlib.sha256(repr((stamp, chain)).encode("utf-8")).hexdigest()

    def orchestrate_model_catalog(
        self, system_key: Optional[str] = None, context_id: Optional[str] = None
    ) -> Dict[str, Dict[str, Any]]:
        """Единый источник моделей области orchestrate для конкретной системы.

        Динамические агенты orchestrate строятся фабрикой именно этой
        (разрешённой маршрутом) системы из её ``config.models``, поэтому
        список для выбора, PUT-валидация и runtime-резолв пользуются одним
        системным каталогом активной/разрешённой системы — не default-системы.
        """
        # Исправление каталога области: собственные models/tiers инструмента
        # из конфига этой системы, а не цепочка основного агента. Пока
        # инструмент ничего своего не объявил — прежний системный каталог.
        registry = self.registry_of(context_id) if context_id else self.registry
        system = system_key or registry.default_key()
        inner = registry.config(system).config
        if "orchestrate" in (getattr(inner, "tools", None) or {}):
            return self.tool_model_catalog(system, "orchestrate", context_id=context_id)
        return self.model_preference_catalog(system_key, context_id=context_id)

    @staticmethod
    def _tool_own_model_keys(tool_cfg: Any) -> Optional[List[str]]:
        """Собственные ключи моделей инструмента из его models/tiers конфига.

        None — инструмент ничего своего не объявил (тогда каталог обычной
        системной области); список (возможно пустой) — только свои ключи
        в порядке models, затем tiers, без дублей.
        """
        models = getattr(tool_cfg, "models", None)
        tiers = getattr(tool_cfg, "tiers", None)
        if models is None and tiers is None:
            return None
        keys: List[str] = []

        def _add(key: Any) -> None:
            if isinstance(key, str) and key and key not in keys:
                keys.append(key)

        if isinstance(models, str):
            _add(models)
        elif models:
            for key in models:
                _add(key)
        if isinstance(tiers, dict):
            for tier_keys in tiers.values():
                if isinstance(tier_keys, str):
                    _add(tier_keys)
                elif tier_keys:
                    for key in tier_keys:
                        _add(key)
        return keys

    def tool_model_catalog(
        self,
        system_key: Optional[str],
        tool_key: str,
        context_id: Optional[str] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Каталог выбора модели инструмента: свой (models/tiers) или системный.

        Единый источник для опций попапа, PUT-валидации kind=model и
        runtime-резолва: инструмент со своими models/tiers никогда не
        показывает основную цепочку агента.
        """
        registry = self.registry_of(context_id) if context_id else self.registry
        system = system_key or registry.default_key()
        resolved = registry.config(system)
        inner = resolved.config
        tool_cfg = self._resolved_tool_cfg(resolved, tool_key)
        own = self._tool_own_model_keys(tool_cfg) if tool_cfg is not None else None
        if own is None:
            return self.model_preference_catalog(system, context_id=context_id)
        specs = self._preference_catalog_specs(
            inner.models or {}, context_id, keep_keys=own
        )
        return {key: specs[key] for key in own if key in specs}

    @staticmethod
    def _resolved_tool_cfg(resolved: Any, tool_key: str) -> Any:
        """ToolConfig с учётом активного профиля (тот же путь, что runtime/PUT).

        Сначала ``resolved.get_tool`` (применяет resolve_tool профилей к
        models/tiers), при недоступности — сырой конфиг. Источник один для
        каталога, tiers, деклараций и capabilities попапа.
        """
        inner = getattr(resolved, "config", None)
        getter = getattr(resolved, "get_tool", None)
        if callable(getter):
            try:
                tool_cfg = getter(tool_key)
            except Exception:  # noqa: BLE001
                tool_cfg = None
            if tool_cfg is not None:
                return tool_cfg
        return (getattr(inner, "tools", None) or {}).get(tool_key)

    @staticmethod
    def _tool_base_model_keys(tool_cfg: Any) -> List[str]:
        """Базовые (без tiers) ключи моделей инструмента из его ``models``."""
        models = getattr(tool_cfg, "models", None) if tool_cfg is not None else None
        keys: List[str] = []
        candidates = [models] if isinstance(models, str) else list(models or [])
        for key in candidates:
            if isinstance(key, str) and key and key not in keys:
                keys.append(key)
        return keys

    @staticmethod
    def _tool_tier_groups(
        tool_cfg: Any, catalog: Optional[Mapping[str, Any]] = None
    ) -> Dict[str, List[str]]:
        """Именованные tier-группы инструмента: {имя:[ключи]} в порядке конфига.

        catalog задан — ключи вне него отбрасываются (UI не предлагает и PUT
        не принимает того, чего нет в общем каталоге); имена tier при этом
        сохраняются, даже если список опустел после фильтра.
        """
        tiers = getattr(tool_cfg, "tiers", None) if tool_cfg is not None else None
        if not isinstance(tiers, dict) or not tiers:
            return {}
        groups: Dict[str, List[str]] = {}
        for name, tier_keys in tiers.items():
            if not isinstance(name, str):
                continue
            candidates = [tier_keys] if isinstance(tier_keys, str) else list(tier_keys or [])
            groups[name] = [
                key
                for key in candidates
                if isinstance(key, str) and key and (catalog is None or key in catalog)
            ]
        return groups

    def tool_tier_catalog(
        self,
        system_key: Optional[str],
        tool_key: str,
        context_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Tier-группы и базовая цепочка инструмента, отфильтрованные каталогом.

        Единый источник для capabilities попапа (tiers/chain) и PUT-валидации
        per-tier значений: {"base":[...без tier-only...], "tiers":{имя:[...]}}.
        """
        registry = self.registry_of(context_id) if context_id else self.registry
        system = system_key or registry.default_key()
        resolved = registry.config(system)
        tool_cfg = self._resolved_tool_cfg(resolved, tool_key)
        catalog = self.tool_model_catalog(system, tool_key, context_id=context_id)
        return {
            "base": [key for key in self._tool_base_model_keys(tool_cfg) if key in catalog],
            "tiers": self._tool_tier_groups(tool_cfg, catalog),
        }

    def tool_setting_declarations(
        self, system_key: Optional[str] = None, context_id: Optional[str] = None
    ) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """Декларации user_settings инструментов системы: {tool:{field:dict}}.

        Только инструменты, реально назначенные хотя бы одному агенту
        системы и объявившие user_settings в своём ToolConfig.
        """
        registry = self.registry_of(context_id) if context_id else self.registry
        system = system_key or registry.default_key()
        resolved = registry.config(system)
        inner = resolved.config
        declared: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for agent_cfg in (getattr(inner, "agents", None) or {}).values():
            for tool_key in getattr(agent_cfg, "tools", None) or []:
                if tool_key in declared:
                    continue
                tool_cfg = self._resolved_tool_cfg(resolved, tool_key)
                decl = getattr(tool_cfg, "user_settings", None) if tool_cfg else None
                if decl:
                    declared[tool_key] = {
                        name: field.model_dump() for name, field in decl.items()
                    }
        return declared

    def tool_capabilities(
        self,
        system_key: Optional[str] = None,
        context_id: Optional[str] = None,
        preferences: Any = None,
    ) -> Dict[str, Any]:
        """Capabilities попапа для КАЖДОГО агента системы чата.

        Инструмент попадает в агент только если назначен ему и объявил
        user_settings; имя инструмента здесь не хардкодится — декларацию
        читает конфиг. Опции kind=model — каталог инструмента, kind=effort —
        усилия выбранной (или первой доступной) его модели.
        """
        from web_chat.billing.model_preference import EFFORTS, efforts_for

        registry = self.registry_of(context_id) if context_id else self.registry
        system = system_key or registry.default_key()
        resolved = registry.config(system)
        inner = resolved.config
        if preferences is None and context_id:
            try:
                preferences = self.model_preferences(context_id)
            except Exception:
                preferences = None
        agents_out: Dict[str, Any] = {}
        for agent_key, agent_cfg in (getattr(inner, "agents", None) or {}).items():
            entries: List[Dict[str, Any]] = []
            for tool_key in getattr(agent_cfg, "tools", None) or []:
                # Резолв профиля обязателен: runtime и PUT-валидация берут
                # get_tool, поэтому сырые models/tiers расходились бы с ними.
                tool_cfg = self._resolved_tool_cfg(resolved, tool_key)
                decl = getattr(tool_cfg, "user_settings", None) if tool_cfg else None
                if not tool_cfg or not decl:
                    continue
                values = (
                    preferences.tool_values(system, tool_key) if preferences else {}
                )
                entries.append(
                    self._tool_capability_entry(
                        system, tool_key, tool_cfg, decl, values, context_id,
                        efforts_for, EFFORTS,
                    )
                )
            agents_out[agent_key] = {"tools": entries}
        return {"system_key": system, "agents": agents_out}

    def _tool_capability_entry(
        self, system, tool_key, tool_cfg, decl, values, context_id,
        efforts_for, all_efforts,
    ) -> Dict[str, Any]:
        """Один инструмент агента: схема полей, опции и текущие значения."""
        catalog: Optional[Dict[str, Dict[str, Any]]] = None
        model_chain: List[str] = []
        # Resolved tiers инструмента (с учётом активного профиля) решают
        # авто-scope полей model/effort; в выход группы попадают уже
        # отфильтрованными общим каталогом инструмента.
        raw_tiers = getattr(tool_cfg, "tiers", None)
        has_tiers = isinstance(raw_tiers, dict) and bool(raw_tiers)
        tiers_map = values.get("tiers") if isinstance(values.get("tiers"), dict) else None

        def _effective_value(fname: str, fdecl: Any) -> Any:
            # Значение поля для показа: tier-поле показывает запись Default
            # (""), отсутствующая запись наследует легаси-flat, а явный
            # tiers={} целиком — Auto (дефолт поля), сильнее flat.
            if fdecl.resolved_scope(raw_tiers) != "tier":
                return values.get(fname, fdecl.default)
            if tiers_map is None:
                return values.get(fname, fdecl.default)
            if "" in tiers_map:
                return tiers_map[""].get(fname, fdecl.default)
            if not tiers_map:
                return fdecl.default
            return values.get(fname, fdecl.default)

        model_field = next(
            (name for name, field in decl.items() if field.kind == "model"), None
        )
        settings_out: List[Dict[str, Any]] = []
        for fname, fdecl in decl.items():
            kind = fdecl.kind
            options: Optional[List[Dict[str, Any]]] = None
            if kind == "model":
                catalog = self.tool_model_catalog(system, tool_key, context_id)
                if has_tiers:
                    # Цепочка — только базовая (модели без tier): tier-only
                    # ключи живут в entry["tiers"], а не в плоской цепочке.
                    model_chain = [
                        key for key in self._tool_base_model_keys(tool_cfg) if key in catalog
                    ]
                else:
                    model_chain = list(catalog)
                options = [
                    {
                        "value": key,
                        "label": str(
                            spec.get("label") or spec.get("name") or key
                        ),
                    }
                    for key, spec in catalog.items()
                ]
            elif kind == "effort":
                if catalog is None:
                    catalog = self.tool_model_catalog(system, tool_key, context_id)
                chosen = (
                    _effective_value(model_field, decl[model_field]) if model_field else None
                )
                if chosen not in catalog:
                    chosen = next(iter(catalog), None)
                efforts = (
                    efforts_for(catalog, chosen)
                    if chosen in catalog
                    else list(all_efforts)
                )
                options = [{"value": e, "label": e} for e in efforts]
            elif kind == "enum":
                options = [dict(option) for option in (fdecl.options or [])]
            value = _effective_value(fname, fdecl)
            setting: Dict[str, Any] = {
                "name": fname,
                "kind": kind,
                "scope": fdecl.resolved_scope(raw_tiers),
                "label": fdecl.label or fname.replace("_", " ").title(),
                "description": fdecl.description or "",
                "default": fdecl.default,
                "options": options,
                "value": value,
                "strict": bool(fdecl.strict),
            }
            if fdecl.minimum is not None:
                setting["minimum"] = fdecl.minimum
            if fdecl.maximum is not None:
                setting["maximum"] = fdecl.maximum
            settings_out.append(setting)
        values_out: Dict[str, Any] = {
            s["name"]: s["value"] for s in settings_out if s["value"] is not None
        }
        if tiers_map is not None:
            # Явная карта tiers собеседника — часть текущих значений: попап
            # показывает per-tier выборы, не только Default/flat.
            values_out["tiers"] = {
                name: dict(tier_values) if isinstance(tier_values, dict) else tier_values
                for name, tier_values in tiers_map.items()
            }
        entry: Dict[str, Any] = {
            "tool_key": tool_key,
            "label": getattr(tool_cfg, "name", None) or tool_key,
            "description": getattr(tool_cfg, "description", "") or "",
            "settings": settings_out,
            "values": values_out,
        }
        if model_chain:
            entry["model_chain"] = model_chain
        if has_tiers:
            if catalog is None:
                catalog = self.tool_model_catalog(system, tool_key, context_id)
            entry["tiers"] = self._tool_tier_groups(tool_cfg, catalog)
        return entry

    def model_chain_catalog(
        self,
        system_key: Optional[str] = None,
        agent_key: Optional[str] = None,
        context_id: Optional[str] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Каталог manual-выбора пары: ТОЛЬКО модели цепочки агента, в её порядке.

        Общий источник для списка UI, PUT-валидации и runtime-резолва записи
        пары (v2/критерий QA): модель вне цепочки агента недоступна ручному
        выбору этого агента, даже если она есть в ``config.models`` системы.
        """
        registry = self.registry_of(context_id) if context_id else self.registry
        system = system_key or registry.default_key()
        resolved = registry.config(system)
        inner = resolved.config
        # config() выше перечитал файл при изменении: цепочка всегда свежая.
        chain = self._chain_of_agent(resolved, agent_key)
        specs = self._preference_catalog_specs(
            inner.models or {}, context_id, keep_keys=chain
        )
        return {key: specs[key] for key in chain if key in specs}

    def exact_model_catalog(
        self, context_id: Optional[str] = None
    ) -> Dict[str, Dict[str, Any]]:
        """Полный доступный пользователю каталог для Exact — как редактор цепочек.

        Та же форма, что у ``catalog`` в payload попапа (ключ → спецификация
        модели с ``name``), но без сужения до цепочки агента/инструмента:
        admin — общий реестр деплоя, не-админ — ``BuilderAccess.allowed_models``
        (уже отфильтрован по правам провайдеров пользователя).
        Ничего не расширяет: что не попало сюда, Exact выбрать не сможет;
        plan-гейт и наличие ключей по-прежнему проверяет runtime-фабрика.
        """
        # Admin: общий реестр деплоя (тот же источник, что каталог редактора).
        deployment = getattr(self, "deployment", None)
        model_registry = getattr(deployment, "model_registry", None)
        catalog: Dict[str, Dict[str, Any]] = {}
        if getattr(self, "admin", False) and callable(model_registry):
            try:
                entries = model_registry().models or {}
            except Exception:
                entries = {}
            if entries:
                for key, entry in entries.items():
                    catalog[key] = self._exact_spec(key, entry)
        # Не-админ (и admin без деплоя/реестра): каталог builder-доступа —
        # тот же, что отдаёт редактору цепочек для не-админа.
        if not catalog:
            builder = self._builder_access()
            if builder is not None:
                allowed = builder.allowed_models()
                if allowed:
                    catalog = {key: self._exact_spec(key, model) for key, model in allowed.items()}
        if not catalog:
            # Single-user без builder: системный preference-каталог дефолтной системы.
            catalog = self._preference_catalog_specs({}, context_id)
        # Права тарифа: каталог Exact не должен предлагать (и PUT не должен
        # принимать) модели вне plan-globs не-админа; runtime-фабрика при этом
        # остаётся второй линией (operator_only, ключи, лимиты).
        if not getattr(self, "admin", False):
            entitlement = getattr(self, "entitlement", None)
            if callable(entitlement):
                entitlement = entitlement()
            permits = getattr(entitlement, "permits_model", None)
            if callable(permits):
                catalog = {
                    key: spec
                    for key, spec in catalog.items()
                    if permits(key, str(spec.get("name") or key))
                }
        return catalog

    @staticmethod
    def _exact_spec(key: str, entry: Any) -> Dict[str, Any]:
        """Спецификация exact-каталога той же формы, что ``catalog`` попапа.

        Сырые записи реестра нормализуются через ModelConfig: только поля
        схемы (никаких extra-ключей из YAML в ответе пользователю), дефолты
        как у каталожных спецификаций, ``name`` — из записи или ключ.
        Непарсимая запись отдаётся срезом по полям схемы без дефолтов.
        """
        dump = getattr(entry, "model_dump", None)
        if callable(dump):
            spec = dump(exclude_none=True)
            spec.setdefault("name", getattr(entry, "name", None) or key)
            return spec
        if isinstance(entry, dict):
            from schemas.schemas import ModelConfig

            raw = dict(entry)
            raw.setdefault("name", key)
            try:
                return {**ModelConfig(**raw).model_dump(exclude_none=True), "name": raw["name"]}
            except Exception:
                allowed_fields = set(ModelConfig.model_fields)
                return {k: v for k, v in raw.items() if k in allowed_fields}
        return {"name": key}

    # -- where a chat works: the server or one of the user's devices ---------
    def device_choices(self) -> List[Dict[str, Any]]:
        """The devices this user has connected now: the targets a chat may pick.

        Only what is connected: a target nobody can serve would leave the
        chat's writes nowhere to go (core.factory.execution.resolve_target).
        """
        from core.devices.hub import hub as device_hub

        try:
            devices = device_hub().devices(self.user_id)
        except Exception:  # noqa: BLE001 - a server without devices offers none
            logger.debug("No devices to offer", exc_info=True)
            return []
        return [
            {
                "device": device.id,
                "name": device.name,
                "kind": device.kind,
                "platform": device.platform,
                "default_workdir": device.default_workdir,
                "capabilities": list(device.capabilities),
            }
            for device in devices
        ]

    def execution_target(self, context_id: str) -> Dict[str, Any]:
        """Where chat *context_id* works, and what it may switch to.

        The choice lives in the conversation's metadata (like the policy
        filter), so it survives a restart and shows up in the chat's state; the
        devices are the ones connected now.

        ``workdirs`` is the folder last chosen on **each** target, so the page
        can say what a node will open at before the chat is moved there:
        switching to the server and back keeps the folder the user chose, and
        one node's folder is never carried onto another.
        """
        metadata = self.conversation_metadata(context_id)
        target = metadata.get(EXECUTION_TARGET_KEY)
        chosen = target if isinstance(target, str) and target else CLOUD
        workdirs = workdirs_of(metadata)
        workdir = workdirs.get(chosen)
        return {
            "target": chosen,
            "workdir": workdir if isinstance(workdir, str) else "",
            "workdirs": workdirs,
            "devices": self.device_choices(),
        }

    def set_execution_target(self, context_id: str, target: Any, workdir: Optional[str] = None) -> bool:
        """Point conversation *context_id* at *target* from now on, its running
        turn included: ``"cloud"`` for the server, ``"device:<id>"`` for one of
        the user's devices. False - and nothing changed - for a device this user
        does not have connected now.

        *workdir* is the folder on that target, and it is what the three cases
        of the choice differ in: omitted (``None``) keeps what the chat last
        worked in on that target - so ``node -> cloud -> node`` comes back to
        the folder the user chose, not to the folder the node started in;
        ``""`` asks for the device's own folder; a path sets it.

        The user's choice only: the tools read it through the factory
        (core.factory.execution), and no agent tool reaches this.
        """
        metadata = self.conversation_metadata(context_id) or {}
        workdirs = workdirs_of(metadata)
        # An omitted folder is the one this target was left in. Never "" when a
        # path is remembered: an empty string is the explicit "device's own".
        # The map's keys are canonical ("cloud", "device:<id>"), so the target
        # the client sent is read under that key and not under its own spelling.
        folder_in = workdir if isinstance(workdir, str) else workdirs.get(target_key(target), "")
        resolved = resolve_target(self.user_id, target, folder_in)
        if resolved is None:
            return False
        value, folder = resolved
        workdirs[value] = folder
        self.conversations.update_context_metadata(
            context_id,
            {
                EXECUTION_TARGET_KEY: value,
                EXECUTION_WORKDIR_KEY: folder,
                EXECUTION_WORKDIRS_KEY: workdirs,
            },
        )
        # Every system this chat may run under follows at once; the running turn
        # reads the target per call, so it moves with the user's switch.
        for _, factory in self._built_factories():
            setter = getattr(factory, "set_execution_target", None)
            if callable(setter):
                setter(value, folder, context_id=context_id, user_id=self.user_id)
        return True

    # -- the heavy half of a turn's trace -----------------------------------
    async def lighten_traces(self, context_id: str) -> bool:
        """Move a stored chat's heavy trace steps out of RAM, once.

        A chat written before the step store existed kept whole tool payloads in
        its messages' ``metadata["trace"]`` - megabytes in RAM and in the
        conversation's file for steps nobody is reading. Opening it moves them
        into ``trace_steps.sqlite`` and leaves the slim copy the chat renders, the
        shape a turn written today gets (web_chat.session.AgentTurn._persist_trace).
        A chat already checked costs nothing; one a turn is writing in is left
        for the next open.
        """
        if context_id in self._traces_settled or self.turns.is_busy(context_id):
            return False
        return await asyncio.to_thread(self._lighten_traces, context_id)

    def _lighten_traces(self, context_id: str) -> bool:
        """lighten_traces off the event loop: it reads a chat and writes its steps."""
        try:
            changed = migrate_conversation(self.trace_store, self.conversations, context_id)
        except Exception:  # noqa: BLE001 - a chat must open even if lightening fails
            logger.exception("Could not lighten the trace steps of %s", context_id)
            return False
        self._traces_settled.add(context_id)
        return changed

    def copy_trace_steps(self, source_id: str, target_id: str) -> int:
        """Give a branch or fork the steps of the messages it inherited.

        Only the messages the new chat holds: a fork is a prefix of its parent,
        and a step of a message that is not there is a copy nobody can reach.
        """
        view = self.conversations.conversation_view(target_id)
        if view is None:
            return 0
        ids = {
            (getattr(message, "metadata", None) or {}).get("message_id")
            for message in view["messages"]
        }
        store = getattr(self, "trace_store", None)
        if store is None:
            return 0
        return store.copy_context(source_id, target_id, {str(i) for i in ids if isinstance(i, str) and i})

    def forget_trace_steps(self, context_ids: Iterable[str]) -> int:
        """Delete the steps of chats that are gone (delete_conversation, pruning)."""
        store = getattr(self, "trace_store", None)
        if store is None:
            return 0
        ids = list(context_ids)
        for context_id in ids:
            self._traces_settled.discard(context_id)
        return store.delete_contexts(ids)

    # -- lifecycle -----------------------------------------------------------
    @property
    def idle(self) -> bool:
        """No turn claimed or running and no background work of any kind."""
        return self.turns.idle and not self._background

    async def close(self) -> None:
        """Stop everything the space runs. A space is never rebuilt in place:
        its pool replaces it with a new one (web_chat.spaces)."""
        await self.turns.close()
        drain = getattr(self, "_drain_memory_tasks", None)
        if drain is not None:
            await drain(
                self.registry,
                *(chosen.registry for chosen in self._chosen.values()),
                *(runtime.registry for runtime in getattr(self, "_chat_runtimes", {}).values()),
            )
        manager = getattr(self, "conversations", None)
        search = getattr(self, "search", None)
        if search is not None:
            # Финальный строгий flush разговоров доставляет listener-события,
            # затем останавливаем воркер поиска и отключаем слушатель.
            save = getattr(manager, "save", None)
            if callable(save):
                try:
                    await asyncio.to_thread(save, strict=True)
                except Exception:
                    logger.exception("Could not flush conversations before closing search")
            try:
                await asyncio.to_thread(search.close)
            except Exception:
                logger.exception("Could not close the search index of the space")
            setter = getattr(manager, "set_listener", None)
            if callable(setter):
                setter(None)
            self.search = None
        close = getattr(manager, "close", None)
        if callable(close):
            try:
                # A turn may have written its answer just as the space
                # retired. close() is the strict save - a barrier that waits
                # for a background save started earlier - and then stops the
                # manager: its saver thread, its store's writer and its exit
                # hook. Nothing the user has read goes away with the space,
                # and the space itself is not kept alive by the process
                # (core.context.close).
                await asyncio.to_thread(close)
            except Exception:
                logger.exception("Could not close the conversations of the space")
        else:
            # A manager without close() (a host of its own): save what the
            # turns wrote last and leave the store as it is.
            save = getattr(manager, "save", None)
            if callable(save):
                try:
                    await asyncio.to_thread(save, strict=True)
                except Exception:
                    logger.exception("Could not save conversations while closing the space")
            store = getattr(manager, "store", None)
            if store is not None:
                await asyncio.to_thread(store.flush, durable=True)
        pending = list(self._background)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for chosen in list(self._chosen.values()):
            await self._close_runtime(chosen)
        self._chosen.clear()
        # A chat's container is the chat's alone: it goes with its runtime.
        for runtime in list(getattr(self, "_chat_runtimes", {}).values()):
            await self._close_runtime(runtime, remove=True)
        getattr(self, "_chat_runtimes", {}).clear()
        getattr(self, "_runtime_used", {}).clear()
        try:
            await self.registry.close()
        finally:
            manager = getattr(self, "_container_manager", None)
            if manager is not None and self.container_id:
                await asyncio.to_thread(manager.stop_container, self.user_id, self.container_id)
            # The steps of every chat go with the space: the file is this
            # space's own, and a retired space is never used again (its pool
            # builds a new one). Closed after the conversations, so a last save
            # cannot outlive the store its traces name.
            store = getattr(self, "trace_store", None)
            if store is not None:
                await asyncio.to_thread(store.close)
            getattr(self, "_traces_settled", set()).clear()
            # Close the shared keyring last: every store using it is closed.
            encryption = getattr(self, "encryption", None)
            if encryption is not None:
                await asyncio.to_thread(encryption.close)

    # -- conversation metadata --------------------------------------------
    def context_manager(self) -> ContextManager:
        return self.conversations

    def conversation_metadata(self, context_id: str) -> Dict[str, Any]:
        return self.conversations.get_context_metadata(context_id)

    def update_conversation_metadata(self, context_id: str, **updates: Any) -> None:
        if self.conversations.get_context_metadata(context_id).get("title_locked"):
            updates.pop("title", None)  # the user renamed it; keep their title
        self.conversations.update_context_metadata(
            context_id, {k: v for k, v in updates.items() if v is not None}
        )

    def lazy_chat(self) -> Optional[Any]:
        """The user's lazy tasks for this space's agents; None without a lazy service.

        The object is bound to this user and this space (web_chat.lazy.chat.LazyChat):
        the tools never name a user or a project themselves, and the factory of a
        server that runs no lazy agents carries none.
        """
        provider = getattr(self, "_lazy_provider", None)
        agents = provider() if callable(provider) else provider
        if agents is None:
            return None
        from web_chat.lazy.chat import LazyChat

        return LazyChat(agents, self.user_id, self)

    # -- projects ---------------------------------------------------------
    def project_snapshot(self):
        """Read persisted projects without lazy store recovery or source writes."""
        path = (
            self.layout.projects
            if self.layout is not None
            else self.conversations_path.parent / "projects.json"
        )
        # A UI store may already have quarantined a corrupt file. Its absence
        # must not turn that known load failure into a healthy empty inventory.
        store = getattr(self, "_project_store", None)
        return ProjectStore.read_snapshot(
            path, missing_ok=not (store is not None and store._load_failed))

    @property
    def project_store(self) -> ProjectStore:
        """The space's projects, loaded lazily so a build without projects pays nothing."""
        store = getattr(self, "_project_store", None)
        if store is None:
            path = (
                self.layout.projects
                if self.layout is not None
                else self.conversations_path.parent / "projects.json"
            )
            store = ProjectStore(path)
            self._project_store = store
        return store

    def project_exists(self, project_id: Optional[str]) -> bool:
        """Whether a project of the space has that id."""
        if not project_id:
            return False
        return self.project_store.exists(project_id)

    def conversations_by_project(self) -> Dict[Optional[str], List[str]]:
        """The ids of every conversation, grouped by its ``project_id``.

        A conversation without a project answers under the ``None`` key (the
        rail's "no project"). The catalog answers for every chat - its own
        metadata, no conversation parsed - so grouping a space costs one row
        per chat, however big the chats are.
        """
        grouped: Dict[Optional[str], List[str]] = {}
        for row in self.conversations.conversation_rows():
            project_id = (row.get("metadata") or {}).get("project_id") or None
            grouped.setdefault(project_id, []).append(row["id"])
        return grouped
