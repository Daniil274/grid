"""Automatic routing of a user message to a Grid system and one of its agents.

A system is a Grid config file with its own agents. The router model reads the
message plus the descriptions of the candidates and names one of them: first a
system from ``routing.systems``, then an agent inside that system.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Iterable, List, Optional

import httpx

from core.config.config import Config
from core.credentials import ManagedAuth, OperatorCredentials
from core.managers.model_manager import ModelManager
from core.managers.project_tools_loader import get_project_loader, set_project_loader
from core.tool_check import CONFIG, ToolIssue, diagnose

if TYPE_CHECKING:
    from core.system_store import SystemStore

logger = logging.getLogger("grid.routing")

ROUTER_PROMPT = """You route a user message to the single best-fitting candidate.

Message:
{task}

Candidates (id: description):
{candidates}
{previous}
Reply with JSON only: {{"choice": "<candidate id>"}}"""

PREVIOUS_HINT = (
    "\nThe previous message went to '{previous}'. Keep it for follow-ups "
    "and continuations; switch only when the message clearly needs another candidate.\n"
)

DECISION_INSTRUCTIONS = "Pick the single candidate best suited to handle the user message."

MAX_TASK_CHARS = 4000
DEFAULT_SYSTEM = "default"


def check_system(config: Config, *, requires: Iterable[str] = ()) -> List[str]:
    """Config problems that would break one system at run time; empty when it is healthy.

    Only what editing the config fixes: routable agents are described, every
    function tool has an implementation, agent tools target existing agents,
    skills exist. What this machine lacks (programs, packages, keys, services)
    is in :func:`core.tool_check.diagnose`.
    """
    return [issue.text() for issue in diagnose(config, requires=requires) if issue.kind == CONFIG]


class Router:
    """Choose one candidate id for a task with a small chat model."""

    def __init__(self, client, model_name: str) -> None:
        self.client = client
        self.model_name = model_name

    async def choose(
        self,
        task: str,
        candidates: Dict[str, str],
        *,
        default: Optional[str] = None,
        previous: Optional[str] = None,
    ) -> str:
        """Return the id of the best candidate; *candidates* maps id -> description."""
        if not candidates:
            raise ValueError("No candidates to route between")
        if len(candidates) == 1:
            return next(iter(candidates))

        fallback = default if default in candidates else next(iter(candidates))
        try:
            choice = await self._pick(
                task[:MAX_TASK_CHARS],
                candidates,
                previous if previous in candidates else None,
            )
        except Exception as exc:
            logger.warning("Routing call failed, using '%s': %s", fallback, exc)
            return fallback
        if choice not in candidates:
            logger.warning("Router returned unknown candidate %r, using '%s'", choice, fallback)
            return fallback
        return choice

    async def _pick(self, task: str, candidates: Dict[str, str], previous: Optional[str]) -> Optional[str]:
        listing = "\n".join(f"- {cid}: {desc or cid}" for cid, desc in candidates.items())
        hint = PREVIOUS_HINT.format(previous=previous) if previous else ""
        prompt = ROUTER_PROMPT.format(task=task, candidates=listing, previous=hint)
        response = await self.client.chat.completions.create(
            model=self.model_name,
            temperature=0,
            messages=[{"role": "user", "content": prompt}],
        )
        return _parse_choice(response.choices[0].message.content or "")


class LocalRouter:
    """Выбирает кандидата по умолчанию, не делая запроса к модели.

    Нужен для пользователя или тестировщика, у которого нет подходящего
    ключа для модели роутера: маршрут остаётся локальным и не тратит ключ
    оператора.
    """

    model_name = ""

    async def choose(
        self,
        task: str,
        candidates: Dict[str, str],
        *,
        default: Optional[str] = None,
        previous: Optional[str] = None,
    ) -> str:
        if not candidates:
            raise ValueError("No candidates to route between")
        return default if default in candidates else next(iter(candidates))


class DecisionsRouter(Router):
    """Router backed by a decisions model such as typesafe/jev-1.13.

    Decisions models are not chat models: OpenRouter serves them at
    ``/api/alpha/decisions``, which takes the context as ``state`` and a
    ``choice`` question whose ``criteria`` map each option to its description.
    """

    def __init__(self, http: httpx.AsyncClient, url: str, api_key: str = "", model_name: str = "") -> None:
        super().__init__(None, model_name)
        self.http = http
        self.url = url
        # Empty when the client signs each request (ManagedAuth): the router
        # never keeps the operator's key in an object of its own.
        self.api_key = api_key

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    async def _pick(self, task: str, candidates: Dict[str, str], previous: Optional[str]) -> Optional[str]:
        state = f"User message:\n{task}"
        if previous:
            state += PREVIOUS_HINT.format(previous=previous)
        response = await self.http.post(
            self.url,
            headers=self._headers(),
            json={
                "model": self.model_name,
                "state": state,
                "questions": {
                    "route": {
                        "type": "choice",
                        "instructions": DECISION_INSTRUCTIONS,
                        "criteria": {cid: desc or cid for cid, desc in candidates.items()},
                    }
                },
            },
        )
        response.raise_for_status()
        answer = response.json()["answers"]["route"]
        logger.debug("Decision %s (confidence %s)", answer.get("choice"), answer.get("confidence"))
        return answer.get("choice")


def _parse_choice(text: str) -> Optional[str]:
    """Extract ``choice`` from a JSON reply, tolerating code fences around it."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            choice = json.loads(match.group(0)).get("choice")
            return str(choice).strip() if choice is not None else None
        except (json.JSONDecodeError, AttributeError):
            pass
    return text.strip().strip('"`') or None


@dataclass
class Route:
    """Where a message should run."""

    system: str
    agent: str
    config: Config
    warning: str = ""


class AutoRouter:
    """Route a message to a system, then to an agent of that system."""

    def __init__(
        self,
        root_config: Config,
        router: Router,
        *,
        working_directory: Optional[str] = None,
        workspace_binding: Optional[str] = None,
    ) -> None:
        self.root_config = root_config
        self.router = router
        self.working_directory = working_directory
        # A server-bound space, unlike a CLI ``working_directory``: a system's
        # own config may not move it (see Config.__init__).
        self.workspace_binding = workspace_binding or self._effective_binding(root_config, working_directory)
        self._configs: Dict[str, Config] = {}
        self._last: Optional[Route] = None
        # Read once: a router lives as long as the configs it was built from,
        # and publishing a system rebuilds the web chat's routers.
        self._created = {manifest.key: manifest for manifest in self._created_store_published()}

    @staticmethod
    def _effective_binding(root_config: Config, working_directory: Optional[str]) -> str:
        """The directory every system config of this router is loaded into.

        A config already bound by a server space keeps its binding. Else the
        CLI's ``--path`` is the binding when the root config lets the path be
        overridden - the operator's choice of directory, which a system's own
        config may not redirect - and the config's own directory otherwise.
        """
        if root_config.workspace_binding is not None:
            return root_config.workspace_binding
        if working_directory is not None and root_config.config.settings.allow_path_override:
            return str(Path(working_directory).expanduser().absolute())
        return root_config.get_working_directory()

    @classmethod
    def from_config(
        cls,
        root_config: Config,
        *,
        working_directory: Optional[str] = None,
        workspace_binding: Optional[str] = None,
        credentials: Optional[object] = None,
    ) -> Optional["AutoRouter"]:
        """Build a router from ``routing:`` in *root_config*, or None when routing is off.

        Без *credentials* роутер, как и раньше, тратит ключ оператора из его
        конфига (админ и CLI). Если передан источник пользователя, роутер
        использует только его ключ и совместимую модель; когда ключа для
        модели роутера нет, выбирает кандидата локально без запроса.
        Служебные назначения tester (embeddings, policy decisions, STT/TTS)
        сюда не передаются и роутер ими не пользуется.
        """
        model_key = root_config.config.routing.model
        if not model_key:
            return None
        operator_path = credentials is None
        if credentials is None:
            # The router is the server's own call: it spends the operator's key
            # for the provider its config names, never a user's (core.credentials).
            credentials = OperatorCredentials(root_config)
        try:
            model = root_config.get_model(model_key)
            provider = root_config.get_provider(model.provider)
        except Exception as exc:  # noqa: BLE001
            if operator_path:
                raise
            logger.warning("Routing model '%s' unavailable for this user, choosing locally: %s", model_key, exc)
            return cls(
                root_config,
                LocalRouter(),
                working_directory=working_directory,
                workspace_binding=workspace_binding,
            )
        if not operator_path:
            available = getattr(credentials, "available", None)
            try:
                usable = bool(callable(available) and available(provider))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Routing key check failed, choosing locally: %s", exc)
                usable = False
            if not usable:
                # Ключа пользователя для модели роутера нет: локальный выбор
                # без запроса, ключ оператора не расходуется.
                return cls(
                    root_config,
                    LocalRouter(),
                    working_directory=working_directory,
                    workspace_binding=workspace_binding,
                )
        if root_config.config.routing.api == "decisions":
            base_url = provider.base_url.rstrip("/").removesuffix("/v1")
            http = httpx.AsyncClient(
                timeout=float(provider.timeout),
                proxy=root_config.get_proxy_for_provider(model.provider),
                trust_env=False,
                auth=ManagedAuth(credentials, provider),
            )
            router: Router = DecisionsRouter(
                http,
                f"{base_url}/alpha/decisions",
                # A client that signs every request keeps no key of its own.
                "",
                model.name,
            )
        else:
            from core.models.model_access import ModelAccess

            client, model_name = ModelManager(
                root_config, access=ModelAccess(credentials)
            ).get_openai_client_for_model(model_key)
            router = Router(client, model_name)
        return cls(
            root_config,
            router,
            working_directory=working_directory,
            workspace_binding=workspace_binding,
        )

    def created_store(self) -> Optional["SystemStore"]:
        """The systems created from the web chat, when the catalog names their directory."""
        from core.system_store import store_for_catalog

        return store_for_catalog(self.root_config)

    def bind_workspace(self, binding: Optional[str]) -> None:
        """Bind the configs this router loads to *binding* - a server space.

        Set once, before any system is loaded; a config already loaded for a
        space is dropped so it cannot keep the directory it was loaded with.
        """
        if binding == self.workspace_binding:
            return
        self.workspace_binding = binding
        self._configs.clear()

    def _created_store_published(self) -> list:
        store = self.created_store()
        if store is None:
            return []
        listed = self.root_config.config.routing.systems
        # The catalog's own systems win: a created one never shadows them.
        return [manifest for manifest in store.published() if manifest.key not in listed]

    def systems(self) -> Dict[str, str]:
        """Candidate systems as name -> description: the catalog's, then the published created ones."""
        routing = self.root_config.config.routing
        if not routing.systems and not self._created:
            return {DEFAULT_SYSTEM: ""}
        systems = {name: system.description for name, system in routing.systems.items()}
        systems.update({key: manifest.description for key, manifest in self._created.items()})
        return systems

    def default_system(self) -> str:
        """System used at startup and when routing to another one fails."""
        systems = self.systems()
        default = self.root_config.config.routing.default_system
        return default if default in systems else next(iter(systems))

    def system_config_path(self, name: str) -> Path:
        """Resolved path of the config file of system *name*."""
        routing = self.root_config.config.routing
        if name == DEFAULT_SYSTEM and not routing.systems and not self._created:
            return self.root_config.config_path.resolve()
        if name in self._created and name not in routing.systems:
            return self.created_store().config_path(name).resolve()
        path = Path(routing.systems[name].config)
        if not path.is_absolute():
            path = self.root_config.config_path.resolve().parent / path
        return path.resolve()

    def system_config(self, name: str) -> Config:
        """Load (once) and return the config of system *name*."""
        if name not in self._configs:
            path = self.system_config_path(name)
            if path == self.root_config.config_path.resolve():
                self._configs[name] = self.root_config
            else:
                self._configs[name] = Config(
                    str(path),
                    self.working_directory,
                    workspace_binding=self.workspace_binding,
                )
        return self._configs[name]

    def check_systems(self) -> Dict[str, List[str]]:
        """Report broken systems: unloadable configs, tools that will fail and why.

        Loading every system here is deliberate: a system that only breaks when a
        message is routed to it would otherwise stay invisible until then.
        """
        return {
            name: [issue.text() for issue in issues] if not isinstance(issues, str) else [issues]
            for name, issues in self.diagnose_systems().items()
        }

    def diagnose_systems(self) -> Dict[str, "List[ToolIssue] | str"]:
        """Issues per system; a string instead of a list when its config does not load."""
        problems: Dict[str, "List[ToolIssue] | str"] = {}
        # Loading a config replaces the process-wide project tools loader.
        previous_loader = get_project_loader()
        try:
            for name in self.systems():
                try:
                    config = self.system_config(name)
                except Exception as exc:
                    problems[name] = f"config failed to load: {exc}"
                    continue
                issues = diagnose(config, requires=self.system_requires(name))
                if issues:
                    problems[name] = issues
        finally:
            set_project_loader(previous_loader)
        return problems

    def system_name(self, name: str) -> Optional[str]:
        """The name a created system was given; None for a catalog system, named by its key."""
        manifest = self._created.get(name)
        return manifest.name if manifest is not None else None

    def system_requires(self, name: str) -> List[str]:
        """Programs routing.yaml says system *name* needs on PATH."""
        system = self.root_config.config.routing.systems.get(name)
        if system is None and name in self._created:
            return list(self._created[name].requires)
        return list(system.requires) if system else []

    @staticmethod
    def agents(config: Config) -> Dict[str, str]:
        """Routable agents of a system as key -> description."""
        return {
            key: agent.description or agent.name
            for key, agent in config.config.agents.items()
            if agent.routable
        }

    async def route(self, message: str) -> Route:
        """Pick the system and the agent that should handle *message*."""
        systems = self.systems()
        routing = self.root_config.config.routing
        last = self._last
        system = await self.router.choose(
            message,
            systems,
            default=routing.default_system,
            previous=last.system if last else None,
        )
        fallback_system = self.default_system()
        warning = ""
        try:
            config = self.system_config(system)
        except Exception as exc:
            if system == fallback_system:
                raise
            logger.error("System '%s' failed to load, using '%s': %s", system, fallback_system, exc)
            warning = f"system '{system}' failed to load ({exc}); using '{fallback_system}'"
            system = fallback_system
            config = self.system_config(system)
        agents = self.agents(config) or {config.get_default_agent(): ""}
        agent = await self.router.choose(
            message,
            agents,
            default=config.get_default_agent(),
            previous=last.agent if last and last.system == system else None,
        )
        self._last = Route(system=system, agent=agent, config=config, warning=warning)
        logger.info("Routed message to %s/%s", system, agent)
        return self._last
