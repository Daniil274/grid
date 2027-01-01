"""What every user of one web chat server shares: the systems and their configs.

A server runs one system (``--config``) or routes across the catalog of systems
(``routing.yaml``). Which config files that means, the catalog itself, the
voice settings and the operator's edits to those files belong to the server
and are the same for every user. What each user owns - conversations, agent
sessions, a workspace - is a space (web_chat.space).

Started without an explicit config, the server loads the catalog and every
message is routed across the systems in it, just like a CLI session started
without ``--agent``/``--config``. Given a config, it runs that one system, which
can still route between its own agents.
"""

from __future__ import annotations

import copy
import hashlib
import io
import logging
from pathlib import Path
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import yaml

from core.config import Config
from core.pricing import Price, PriceBook
from core.system_store import SystemStore
from core.paths import project_root
from web_chat.billing.entitlements import Plans
from schemas.schemas import (
    PersonalAgentsPolicy,
    PricingPolicy,
    ProviderSubscriptionConfig,
    ProviderUsageConfig,
    ReviewPolicy,
    UploadsPolicy,
    UserLimitsPolicy,
)

logger = logging.getLogger("grid.web_chat.deployment")
PROJECT_ROOT = project_root(__file__)

DEFAULT_CONFIG = "config.yaml"
DEFAULT_ROUTING = "routing.yaml"
#: The target that names the routing catalog among the editable config files.
CATALOG_TARGET = "__catalog__"
MODELS_TARGET = "__models__"
PROVIDERS_TARGET = "__providers__"


class ModelChainConflict(RuntimeError):
    """Конфигурация изменилась с момента чтения: запись по старой ревизии запрещена."""


def normalize_model_chain(value: Any) -> List[str]:
    """Цепочку агента как упорядоченный список различных непустых ключей моделей."""
    if isinstance(value, str):
        keys: List[Any] = [value]
    elif isinstance(value, (list, tuple)):
        keys = list(value)
    else:
        raise ValueError("An agent model chain must be a model key or a list of model keys")
    cleaned: List[str] = []
    for key in keys:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("A model chain must contain at least one model key and nothing else")
        cleaned.append(key.strip())
    if not cleaned:
        raise ValueError("A model chain must contain at least one model key")
    if len(set(cleaned)) != len(cleaned):
        raise ValueError("A model chain must not contain duplicates")
    return cleaned


def document_model_chain(document: Mapping[str, Any], agent_key: str) -> List[str]:
    """Текущая цепочка агента в документе; KeyError — агента в документе нет."""
    agents = document.get("agents")
    if not isinstance(agents, Mapping) or agent_key not in agents:
        raise KeyError(agent_key)
    agent = agents[agent_key]
    if not isinstance(agent, Mapping):
        raise ValueError(f"Agent '{agent_key}' must be a mapping")
    return normalize_model_chain(agent.get("model"))


def inline_model_keys(document: Mapping[str, Any]) -> set:
    """Ключи моделей, определённых прямо в секции ``models`` (не ``use``/``refine``)."""
    section = document.get("models")
    if not isinstance(section, Mapping):
        return set()
    return {str(key) for key in section if str(key) not in {"use", "refine"}}


@dataclass(frozen=True)
class ConfigFile:
    """One file the configuration page edits: the catalog or a system's config."""

    key: str
    name: str
    kind: str  # "catalog" or "system"
    path: Path


def resolve_path(path_value: str) -> Path:
    """Resolve against the project root first, then the working directory."""
    path = Path(path_value).expanduser()
    if path.is_absolute():
        return path.resolve(strict=False)

    project_path = PROJECT_ROOT / path
    if project_path.exists():
        return project_path.resolve(strict=False)

    cwd_path = path.resolve(strict=False)
    return cwd_path if cwd_path.exists() else project_path.resolve(strict=False)


def isolation_enabled(config: Config) -> bool:
    """Whether *config* asks for its agents' tools to run in a container."""
    isolation_cfg = getattr(config.config, "isolation", None)
    if not isolation_cfg:
        return False
    if isinstance(isolation_cfg, dict):
        return bool(isolation_cfg.get("enabled", False))
    return bool(getattr(isolation_cfg, "enabled", False))


class Deployment:
    """The system configs a server runs, read once and re-read after an edit."""

    def __init__(
        self,
        *,
        config_path: Optional[str] = None,
        routing_path: Optional[str] = DEFAULT_ROUTING,
        working_directory: Optional[str] = None,
    ) -> None:
        """``working_directory`` is the ``--path`` override of a single-user
        server; spaces with a workspace of their own ignore it."""
        self._price_stamp: Any = None
        self._price_book = PriceBook()
        #: System files read for usage_config: path -> (mtime, models, providers).
        self._usage_files: Dict[Path, Tuple[int, Dict[str, Any], Dict[str, Any]]] = {}
        self.requested_config_path = config_path
        self.routing_path = resolve_path(routing_path) if routing_path else None
        self.working_directory = working_directory

        #: The catalog of systems; None when one system was requested explicitly.
        self.catalog: Optional[Config]
        #: The system whose settings (workspace, logs, isolation) spaces start from.
        self.config_path: Path
        #: That system's config, for model keys and settings.
        self.config: Config
        self.load()

    def load(self) -> None:
        """(Re)read the catalog and the base system config from disk."""
        self.catalog = self._catalog_config()
        self.config_path = self._base_config_path(self.catalog)
        self.config = Config(str(self.config_path), self.working_directory)

    def _catalog_config(self) -> Optional[Config]:
        if self.requested_config_path:
            return None
        if self.routing_path is None:
            raise ValueError("A routing catalog is required when --config is not specified")
        from core import user_config

        # An adopted catalog is read from ~/.grid/config: the checkout's copy may
        # be gone, and the server must still start (core.user_config).
        if not user_config.readable(self.routing_path):
            raise FileNotFoundError(
                f"Routing catalog not found: {self.routing_path}. "
                "Pass --routing or use --config for one system."
            )
        return Config(str(self.routing_path))

    def _base_config_path(self, catalog: Optional[Config]) -> Path:
        if self.requested_config_path:
            return resolve_path(self.requested_config_path)
        if catalog is not None:
            from core.routing import AutoRouter

            router = AutoRouter.from_config(catalog)
            if router is not None:
                return router.system_config_path(router.default_system())
        return resolve_path(DEFAULT_CONFIG)

    @property
    def personal_agents_policy(self) -> PersonalAgentsPolicy:
        """What users may build their own agents from: the catalog's
        ``personal_agents``, or the single system's."""
        return (self.catalog or self.config).config.personal_agents

    @property
    def user_limits(self) -> UserLimitsPolicy:
        """How much one user may run: the catalog's ``user_limits``, or the single system's."""
        return (self.catalog or self.config).config.user_limits

    @property
    def plans(self) -> Plans:
        """The plans users are on: the catalog's ``tiers`` and ``pools``, or the single system's."""
        return Plans(lambda: (self.catalog or self.config).config)

    @property
    def pricing_policy(self) -> PricingPolicy:
        """Where model costs come from: the catalog's ``pricing``, or the single system's."""
        return (self.catalog or self.config).config.pricing

    def price_book(self) -> PriceBook:
        """The model prices of the configured snapshot (``pricing.prices_file``); empty without one.

        Read again when the file changes, so a refreshed snapshot applies without a restart.
        """
        configured = self.pricing_policy.prices_file
        path = (self.catalog or self.config).resolve_config_path(configured) if configured else None
        stamp = (path, path.stat().st_mtime_ns if path is not None and path.is_file() else None)
        if getattr(self, "_price_stamp", None) != stamp:
            self._price_stamp = stamp
            self._price_book = PriceBook.load(path)
        return self._price_book

    def unknown_price(self) -> Optional[Price]:
        """What a model without a price is charged at (``pricing.unknown_price``)."""
        declared = self.pricing_policy.unknown_price
        return Price.from_mapping(declared) if declared else None

    @property
    def uploads_policy(self) -> UploadsPolicy:
        """What users may upload: the catalog's ``uploads``, or the single system's."""
        return (self.catalog or self.config).config.uploads

    @property
    def review_policy(self) -> ReviewPolicy:
        """Who may file and open reviews: the catalog's ``review``, or the single system's."""
        return (self.catalog or self.config).config.review

    @property
    def search(self):
        """Hybrid chat search settings: the catalog's ``search``, or the single system's."""
        return (self.catalog or self.config).config.search

    @property
    def policy_config(self) -> Optional[Config]:
        """The operator-owned action policy for every routed system.

        The routing catalog wins, matching the CLI runtime; a server started
        from a single config gives that config, which is the operator's own.
        A user's system config is never this: it is where a user could name the
        model that judges them, and the key that pays for it (core.factory.policy).
        """
        return self.catalog or self.config

    def operator_credentials(self):
        """The server's own keys, for its own calls (core.credentials.OperatorCredentials).

        The action policy's validator, the auto-router and the delivery/voice
        decisions models spend these and never a user's plan: the key is read
        from the operator's config at request time, so it is never kept in a
        model object nor handed to a user's agent.
        """
        from core.credentials import OperatorCredentials

        return OperatorCredentials(self.catalog or self.config)

    @property
    def action_policy(self) -> Optional[Any]:
        """The action policy the chat's turns run under, or None when it is off:
        the catalog's when enabled, else the single system's. Its filters are the
        user's switch; a system's own part never adds filters."""
        for config in (self.catalog, self.config):
            policy = getattr(getattr(config, "config", None), "settings", None)
            policy = getattr(policy, "action_policy", None)
            if policy is not None and policy.mode != "off":
                return policy
        return None

    # -- voice ---------------------------------------------------------------
    def voice_source(self) -> Tuple[Path, Config]:
        """The file that holds the voice settings, and its Config for model keys.

        Routing across systems, voice belongs to the whole chat rather than to
        the default system, so its settings - ``voice`` and the Decisions model
        that controls the conversation - come from the routing catalog. A single
        system (``--config``) keeps them in its own config.
        """
        if self.catalog is not None and self.routing_path is not None:
            return self.routing_path, self.catalog
        return self.config_path, self.config

    def voice_config_dict(self) -> Dict[str, Any]:
        """The whole file of :meth:`voice_source`, read fresh, the user layer applied."""
        path, _ = self.voice_source()
        from core import user_config

        return user_config.current_document(path)

    def voice_enabled(self) -> bool:
        """Whether the chat offers voice: ``voice.enabled``, or a provider set.

        Off, the voice routes refuse (403) and the page shows no voice
        controls. A user who configured a remote STT/TTS provider has asked
        for voice by that act, so a complete remote setup counts as on even
        without ``enabled: true`` (see ``VoiceService.enabled``).
        """
        voice = self.voice_config_dict().get("voice") or {}
        if not isinstance(voice, dict):
            return False
        if voice.get("enabled") is True:
            return True
        return any(
            str((voice.get(section) or {}).get("provider") or "").strip().lower()
            not in {"", "auto", "local", "none", "faster-whisper", "faster_whisper", "fasterwhisper", "silero", "windows"}
            for section in ("stt", "tts")
            if isinstance(voice.get(section), dict)
        )

    # -- the config files an admin edits ----------------------------------------
    def config_files(self) -> List[ConfigFile]:
        """The catalog, its explicit systems, and the builder's shared systems.

        A system whose path the catalog names twice is listed once, under its
        first key. Created systems are read fresh, including drafts and archives:
        this is the admin editor, not the list of systems offered by the router.
        """
        files: List[ConfigFile] = []
        if self.catalog is not None and self.routing_path is not None:
            files.append(ConfigFile(CATALOG_TARGET, "Routing", "catalog", self.routing_path))
        registry = self.model_registry()
        if len(registry.model_files) == 1:
            files.append(ConfigFile(MODELS_TARGET, "Models", "models", registry.model_files[0]))
        if len(registry.provider_files) == 1:
            files.append(ConfigFile(PROVIDERS_TARGET, "Providers", "providers", registry.provider_files[0]))
        seen: set[Path] = set()
        for key, path in self._system_paths().items():
            if path not in seen:
                seen.add(path)
                files.append(ConfigFile(key, key.replace("_", " ").replace("-", " ").title(), "system", path))
        store = self.created_store
        if store is not None:
            keys = {file.key for file in files}
            for manifest in store.list():
                path = store.config_path(manifest.key).resolve()
                if manifest.key in keys or path in seen:
                    continue
                keys.add(manifest.key)
                seen.add(path)
                files.append(ConfigFile(manifest.key, manifest.name, "system", path))
        return files

    def usage_config(self) -> Any:
        """The models and providers of the catalog and of every system, as one config.

        The Usage page shows a subscription when a model the user may use runs
        on it (web_chat.usage_snapshot). Those models live in the systems'
        configs - a catalog names only its router and policy models - so they
        are gathered here: the catalog first, then each system file; the first
        file that names a model or a provider wins. Only the fields the page
        reads are kept, and a file is re-read only after it changes.
        """
        base_config = self.catalog or self.config
        base = base_config.config
        models: Dict[str, Any] = dict(getattr(base, "models", {}) or {})
        providers: Dict[str, Any] = dict(getattr(base, "providers", {}) or {})
        found_models, found_providers = self._models_and_providers(Path(base_config.config_path))
        models.update(found_models)
        providers.update(found_providers)
        for file in self.config_files():
            if file.kind != "system":
                continue
            found_models, found_providers = self._models_and_providers(file.path)
            for key, model in found_models.items():
                models.setdefault(key, model)
            for key, provider in found_providers.items():
                providers.setdefault(key, provider)
        return SimpleNamespace(models=models, providers=providers)

    def _models_and_providers(self, path: Path) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        from core import user_config

        stamp = user_config.stamp(path)
        cached = self._usage_files.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2]
        try:
            raw = user_config.load_document(path)
        except (OSError, yaml.YAMLError, user_config.OverlayError):
            return {}, {}
        if not isinstance(raw, dict):
            return {}, {}
        external = any(raw.get(field) is not None for field in ("providers_file", "models_file")) or any(
            isinstance(raw.get(section), dict) and {"use", "refine"}.intersection(raw[section])
            for section in ("providers", "models")
        )
        try:
            from core.model_registry import resolve_document

            raw = resolve_document(raw, path)
        except Exception:  # noqa: BLE001 - a broken system file must not break the Usage page
            logger.warning("Cannot read provider usage config from %s", path, exc_info=True)
            return {}, {}
        models = {
            str(key): SimpleNamespace(name=str(spec.get("name") or key), provider=spec.get("provider"))
            for key, spec in (raw.get("models") or {}).items()
            if isinstance(spec, dict)
        }
        providers = {}
        for key, spec in (raw.get("providers") or {}).items():
            if not isinstance(spec, dict):
                continue
            raw_usage = spec.get("usage")
            try:
                usage_cfg = ProviderUsageConfig(**raw_usage) if isinstance(raw_usage, dict) else ProviderUsageConfig()
            except Exception:  # noqa: BLE001
                usage_cfg = ProviderUsageConfig()
            raw_sub = spec.get("subscription")
            try:
                subscription_cfg = (
                    ProviderSubscriptionConfig(**raw_sub) if isinstance(raw_sub, dict) else None
                )
            except Exception:  # noqa: BLE001 - a broken block makes the provider a plain key, not a crash
                subscription_cfg = None
            providers[str(key)] = SimpleNamespace(
                name=str(spec.get("name") or key),
                label=spec.get("label"),
                auth=spec.get("auth") or "api_key",
                base_url=spec.get("base_url") or "",
                api_key_env=spec.get("api_key_env"),
                api_key=spec.get("api_key"),
                api_keys=spec.get("api_keys") or (),
                claude_binary=spec.get("claude_binary"),
                usage=usage_cfg,
                # A provider that declares its windows is a subscription lazy
                # agents may spend; the id in a config is not a vendor list.
                subscription=subscription_cfg,
            )
        # External registries can change while the system YAML stays the same.
        # Their loader caches parsed files by mtime; only inline configs can use
        # this cache keyed solely by the system file's timestamp.
        if not external:
            self._usage_files[path] = (stamp, models, providers)
        return models, providers

    def _system_paths(self) -> Dict[str, Path]:
        """The config file of each system, by key; one system without a catalog."""
        systems = self.catalog.config.routing.systems if self.catalog is not None else {}
        if not systems:
            return {self.config_path.parent.name or "system": self.config_path}
        base = self.catalog.config_path.resolve().parent
        paths: Dict[str, Path] = {}
        for key, system in systems.items():
            path = Path(system.config)
            paths[key] = (path if path.is_absolute() else base / path).resolve()
        return paths

    # -- systems created from the web chat (core.system_store) --------------------
    @property
    def created_store(self) -> Optional[SystemStore]:
        """The catalog's ``routing.systems_dir``, or None when it names none."""
        from core.system_store import store_for_catalog

        return store_for_catalog(self.catalog) if self.catalog is not None else None

    def system_config_path(self, key: str) -> Path:
        """The config file of a catalog system or of a created one."""
        paths = self._system_paths()
        if key in paths:
            return paths[key]
        store = self.created_store
        if store is not None and store.exists(key):
            return store.config_path(key).resolve()
        raise KeyError(f"No system '{key}'")

    def config_file(self, target: Optional[str] = None) -> ConfigFile:
        """The file *target* names; None is the default system's, the base config."""
        files = self.config_files()
        if target is None:
            base = self.config_path.resolve()
            return next((file for file in files if file.path.resolve() == base), files[0])
        for file in files:
            if file.key == target:
                return file
        raise KeyError(f"No config file '{target}'")

    def model_registry(self):
        """The deployment-owned registry, not a system's selected subset."""
        from core.model_registry import ModelRegistry, default_registry, load_registry_entries

        from core import user_config

        anchor = self.routing_path if self.catalog is not None else self.config_path
        raw = user_config.current_document(anchor)
        default = default_registry(anchor)

        def paths(kind):
            reference = raw.get(f"{kind}_file")
            if reference is None:
                return getattr(default, f"{kind[:-1]}_files")
            references = [reference] if isinstance(reference, str) else reference
            return tuple((anchor.parent / value).resolve() for value in references)

        provider_files, model_files = paths("providers"), paths("models")
        return ModelRegistry(load_registry_entries(provider_files, "providers"),
                             load_registry_entries(model_files, "models"), provider_files, model_files)

    def config_dict(self, target: Optional[str] = None) -> Dict[str, Any]:
        if target in (MODELS_TARGET, PROVIDERS_TARGET):
            self.config_file(target)
            registry = self.model_registry()
            field = "models" if target == MODELS_TARGET else "providers"
            return {field: getattr(registry, field)}
        from core import user_config

        return user_config.current_document(self.config_file(target).path)

    def config_yaml(self, target: Optional[str] = None) -> str:
        """The config as it is in force: the operator's file, else the shipped default."""
        from core import user_config

        return user_config.current_text(self.config_file(target).path)

    def config_revision(self, target: Optional[str] = None) -> str:
        """The revision of the document *in force*, which is the one the page shows.

        Hashing the checkout's file instead used to make every save fail once the
        operator had a file of their own: the page showed the user-layer text and
        sent its hash, while the endpoint compared it with the repository's, so a
        correct edit was refused as "changed since it was loaded" - forever.
        """
        from core import user_config

        text = user_config.current_text(self.config_file(target).path)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def model_chain(self, target: Optional[str], agent_key: str) -> Dict[str, Any]:
        """Каталог общего реестра и текущая цепочка одного агента в файле *target*.

        Список для редактора — ключи общего реестра (``catalog``), а не
        системного ``models.use`` и не разрешённого набора системы: выбор из
        реестра сервер сам сделает разрешимым при записи.
        """
        from core import user_config

        file = self.config_file(target)
        if file.kind != "system":
            raise ValueError("A model chain is edited in a system config, not in the catalog or a registry file")
        document = yaml.safe_load(user_config.current_text(file.path)) or {}
        if not isinstance(document, dict):
            raise ValueError("The config must be a YAML mapping")
        return {
            "target": file.key,
            "agent_key": agent_key,
            "model_keys": document_model_chain(document, agent_key),
            "catalog": copy.deepcopy(self.model_registry().models),
            "revision": self.config_revision(file.key),
        }

    def save_model_chain(
        self,
        target: Optional[str],
        agent_key: str,
        model_keys: Iterable[str],
        *,
        revision: str,
    ) -> str:
        """Узкая запись цепочки агента с CAS по ревизии файла.

        Меняется только поле model выбранного агента и — технически —
        models.use, куда сервер добавляет недостающие ключи. Остальной
        документ пишется мержем в исходный текст, поэтому комментарии
        и прочие поля не теряются. Возвращает новую ревизию файла.
        """
        from core import user_config
        from core.model_registry import ensure_model_keys_resolvable, resolve_document
        from schemas import GridConfig

        file = self.config_file(target)
        if file.kind != "system":
            raise ValueError("A model chain is edited in a system config, not in the catalog or a registry file")
        path = file.path
        original = user_config.current_text(path)
        if hashlib.sha256(original.encode("utf-8")).hexdigest() != revision:
            raise ModelChainConflict("Configuration changed since it was loaded; reload before saving.")
        document = yaml.safe_load(original) or {}
        if not isinstance(document, dict):
            raise ValueError("The config must be a YAML mapping")
        document_model_chain(document, agent_key)  # агент обязан существовать
        chain = normalize_model_chain(model_keys)
        registry = self.model_registry()
        offered = set(registry.models) | inline_model_keys(document)
        unknown = [key for key in chain if key not in offered]
        if unknown:
            raise ValueError(f"Unknown model keys: {', '.join(unknown)}")
        prospective = copy.deepcopy(document)
        prospective["agents"][agent_key]["model"] = chain[0] if len(chain) == 1 else chain
        # Техническое разрешение ссылок: без этого резолвер оставил бы
        # ключи общего реестра вне разрешённого набора системы.
        ensure_model_keys_resolvable(prospective, chain, registry_keys=set(registry.models))
        self._validate_selection_edit(document, prospective)
        GridConfig(**resolve_document(prospective, path))
        try:
            self._atomic_config_write(path, merge_yaml(original, prospective), expected=original)
        except RuntimeError as exc:
            raise ModelChainConflict(str(exc)) from exc
        self.load()
        return self.config_revision(file.key)

    def save_structured_config(self, payload: Dict[str, Any], target: Optional[str] = None) -> None:
        """Validate and write a config; the caller rebuilds the spaces.

        The edit is merged into the file as it stands, so its comments, key
        order and the layout of what did not change survive.
        """
        from core.model_registry import resolve_document
        from schemas import GridConfig

        from core import user_config

        file = self.config_file(target)
        path = file.path
        original = user_config.current_text(path)
        if file.kind in ("models", "providers"):
            from schemas.schemas import ModelConfig, ProviderConfig
            field = file.kind
            registry = self.model_registry()
            if set(payload) != {field} or not isinstance(payload[field], dict):
                raise ValueError(f"Expected only a '{field}' mapping")
            entries = payload[field]
            schema = ModelConfig if field == "models" else ProviderConfig
            for key, spec in entries.items():
                if not isinstance(key, str) or key in {"use", "refine"} or not isinstance(spec, dict):
                    raise ValueError("Registry entries must be named objects, not selection directives")
                schema(**spec)
            models = entries if field == "models" else registry.models
            providers = entries if field == "providers" else registry.providers
            for key, spec in models.items():
                if spec.get("provider") not in providers:
                    raise ValueError(f"Model '{key}' references unknown provider '{spec.get('provider')}'")
            # Validate all affected files against the prospective registry in memory.
            # No temporary write is visible to an executing agent.
            for dependent in self.config_files():
                if dependent.kind not in {"catalog", "system"}:
                    continue
                document = user_config.current_document(dependent.path)
                GridConfig(**resolve_document(document, dependent.path, registry_overrides={path.resolve(): entries}))
            current = yaml.safe_load(original) or {}
            updated = {**current, field: entries} if field in current else entries
            self._atomic_config_write(path, merge_yaml(original, updated), expected=original)
            self.load()
            return
        self._validate_selection_edit(yaml.safe_load(original) or {}, payload)
        dedupe_model_chains(payload)
        GridConfig(**resolve_document(payload, path))
        self._atomic_config_write(path, merge_yaml(original, payload), expected=original)
        self.load()

    def save_yaml_config(self, yaml_content: str, target: Optional[str] = None) -> None:
        """Validate and write a config as given; the caller rebuilds the spaces."""
        from core.model_registry import resolve_document
        from schemas import GridConfig

        from core import user_config

        file = self.config_file(target)
        path = file.path
        original = user_config.current_text(path)
        if file.kind in ("models", "providers"):
            try:
                parsed = yaml.safe_load(yaml_content) or {}
            except yaml.YAMLError as exc:
                raise ValueError(str(exc)) from exc
            if not isinstance(parsed, dict):
                raise ValueError("Registry YAML must be a mapping")
            field = file.kind
            self.save_structured_config({field: parsed.get(field, parsed)}, target)
            return
        document = yaml.safe_load(yaml_content) or {}
        repeated = dedupe_model_chains(document)
        self._validate_selection_edit(yaml.safe_load(original) or {}, document)
        GridConfig(**resolve_document(document, path))
        if repeated:
            # A repeated fallback key goes; the rest of the file keeps its comments.
            yaml_content = merge_yaml(yaml_content, {"agents": document.get("agents") or {}})
        self._atomic_config_write(path, yaml_content, expected=original)
        self.load()

    @staticmethod
    def _validate_selection_edit(original: Dict[str, Any], candidate: Dict[str, Any]) -> None:
        """Keep legacy declarations usable, but edit definitions only in the registry."""
        if not isinstance(candidate, dict):
            raise ValueError("Configuration must be a mapping")
        for kind in ("models", "providers"):
            before, after = original.get(kind) or {}, candidate.get(kind) or {}
            if not isinstance(before, dict) or not isinstance(after, dict):
                raise ValueError(f"'{kind}' must be a mapping")
            definitions = lambda section: {key: value for key, value in section.items() if key != "use"}
            if definitions(before) != definitions(after):
                raise ValueError(f"Edit {kind} in the global catalog; systems may only select entries")
            if original.get(f"{kind}_file") != candidate.get(f"{kind}_file"):
                raise ValueError("Registry sources are deployment settings, not system settings")

    @staticmethod
    def _atomic_config_write(path: Path, content: str, *, expected: str) -> None:
        """Write a config the operator owns, never the checkout's default.

        The repository file is a shipped default (core.user_config): an edit
        through the web chat becomes the operator's own copy, so the next
        ``git stash`` or ``git checkout`` cannot undo it.
        """
        from core import user_config

        user_config.write_text(path, content, expected=expected)


def dedupe_model_chains(document: Dict[str, Any]) -> bool:
    """Drop a model repeated inside one agent's fallback chain.

    The same key twice is not a fallback - it is the same model two times over,
    and ``schemas.AgentConfig`` refuses it (``Agent model fallback list must not
    contain duplicates``). An edit can end up with one (a value the form did not
    offer, written back next to itself); the chain keeps its order and loses the
    repeat. Returns whether anything changed.
    """
    changed = False
    agents = document.get("agents") if isinstance(document, dict) else None
    if not isinstance(agents, dict):
        return False
    for agent in agents.values():
        if not isinstance(agent, dict):
            continue
        chain = agent.get("model")
        if isinstance(chain, list):
            kept = list(dict.fromkeys(str(model) for model in chain))
            if kept != chain:
                agent["model"] = kept
                changed = True
    return changed


def _round_trip() -> Any:
    from ruamel.yaml import YAML

    loader = YAML()
    loader.preserve_quotes = True
    loader.width = 4096
    loader.indent(mapping=2, sequence=4, offset=2)
    return loader


def _merge(node: Any, value: Any) -> Any:
    """*value* written over *node*, keeping *node*'s objects where nothing changed.

    Kept objects carry their comments and scalar styles (a folded description
    stays folded); only what the edit changed is new.
    """
    if isinstance(node, dict) and isinstance(value, dict):
        for key in [key for key in node if key not in value]:
            del node[key]
        for key, item in value.items():
            node[key] = _merge(node[key], item) if key in node else item
        return node
    if isinstance(node, list) and isinstance(value, list) and len(node) == len(value):
        for index, item in enumerate(value):
            node[index] = _merge(node[index], item)
        return node
    # True == 1 in Python, but not in the file.
    if node == value and isinstance(node, bool) == isinstance(value, bool):
        return node
    return value


def merge_yaml(text: str, payload: Dict[str, Any]) -> str:
    """The YAML *text* changed to hold *payload*, its comments kept."""
    loader = _round_trip()
    document = loader.load(text)
    if not isinstance(document, dict):
        document = payload
    else:
        _merge(document, payload)
    buffer = io.StringIO()
    loader.dump(document, buffer)
    return buffer.getvalue()
