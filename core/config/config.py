"""
Enterprise-grade configuration management for Grid system.
"""

import os
import yaml
from typing import Dict, Any, List, Optional
from pathlib import Path
import logging
import ipaddress
import copy
from urllib.parse import urlparse

from schemas import GridConfig, ProviderConfig, ModelConfig, AgentConfig, ToolConfig
from utils.exceptions import ConfigError
from core.tracing.config import get_tracing_config
from core.config.prompt_sections import PromptSection

tracing_config = get_tracing_config()
logger = logging.getLogger("grid.config")


class Config:
    """Thread-safe configuration manager with validation and caching."""

    def __init__(
        self,
        config_path: str = "config.yaml",
        working_directory: Optional[str] = None,
        *,
        workspace_binding: Optional[str] = None,
        model_profiles: Optional[Any] = None,
    ):
        """
        Initialize configuration manager.
        
        Args:
            config_path: Path to configuration file
            working_directory: Working directory override
            workspace_binding: The directory a server binds this config to on
                a user's behalf - a user's or a chat's own space. Unlike
                ``working_directory`` it is not an override a caller or the CLI
                may ask for: ``settings.allow_path_override`` does not apply to
                it, and a relative path is refused instead of silently falling
                back to another directory. The path is kept as written (only
                made absolute): resolving it here would hide a symlinked user
                directory from the server, which checks the path before its
                links are collapsed (web_chat.space.UserSpace). Used by
                web_chat.space for a space's own workspace, which must not
                depend on the config's flag.
        """
        self.config_path = Path(config_path)
        self._config: Optional[GridConfig] = None
        self._cli_working_directory = working_directory
        self._workspace_binding = self._validated_workspace_binding(workspace_binding)
        self.project_tools_loader = None
        self._working_directory = working_directory or os.getcwd()
        self._source_stamps: dict = {}
        self._model_profile_resolver = model_profiles
        self._load_config()
        self._refresh_source_stamps()

    def set_model_profile_resolver(self, resolver: Any) -> None:
        """Подключить резолвер профилей и перечитать документ с его моделями."""
        if resolver is self._model_profile_resolver:
            return
        self._model_profile_resolver = resolver
        self.reload()

    def model_profile_signature(self) -> str:
        """Метка профилей для сброса кэша собранных агентов."""
        resolver = getattr(self, "_model_profile_resolver", None)
        getter = getattr(resolver, "config_signature", None)
        if callable(getter):
            try:
                return str(getter())
            except Exception:  # noqa: BLE001 - подпись не должна ломать сборку
                return ""
        return ""

    @staticmethod
    def _validated_workspace_binding(binding: Optional[str]) -> Optional[str]:
        """A server-bound workspace as an absolute path; refuse anything else.

        A binding is not a request that the config may turn down: it names the
        directory the caller's container is about to mount, so a relative or
        empty path is an error, never a fallback.
        """
        if binding is None:
            return None
        raw = str(binding).strip()
        if not raw:
            raise ConfigError("Workspace binding must be a non-empty absolute path")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise ConfigError(f"Workspace binding must be an absolute path: {binding!r}")
        return os.path.normpath(str(path))

    def _resolve_config_relative_path(self, path: Optional[str]) -> Optional[str]:
        """Resolve a config-defined path relative to the config file directory."""
        if not path:
            return path

        raw_path = Path(path).expanduser()
        if raw_path.is_absolute():
            return str(raw_path.resolve(strict=False))

        return str((self.config_path.parent.resolve() / raw_path).resolve(strict=False))

    def resolve_config_path(self, path: Optional[str]) -> Optional[Path]:
        """A path the config names, as an absolute one: relative to the config file."""
        resolved = self._resolve_config_relative_path(path)
        return Path(resolved) if resolved else None

    @staticmethod
    def _merge_dicts(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
        """Recursively merge config mappings without mutating either input."""
        merged = copy.deepcopy(base)
        for key, value in override.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = Config._merge_dicts(merged[key], value)
            else:
                merged[key] = copy.deepcopy(value)
        return merged

    def _read_policy_document(self, reference: str) -> Dict[str, Any]:
        """A policy YAML referenced from this config, as a mapping."""
        from core import user_config

        policy_path = Path(self._resolve_config_relative_path(reference) or "")
        # The operator's own policy outlives a checkout of another commit, so a
        # file that only exists in the layer is as present as a shipped one.
        if not user_config.readable(policy_path):
            raise ConfigError(f"Action policy file {policy_path} not found")
        if user_config.live_file(policy_path).stat().st_size > 1024 * 1024:
            raise ConfigError(f"Action policy file {policy_path} exceeds 1 MiB")
        document = user_config.load_document(policy_path) or {}
        if not isinstance(document, dict):
            raise ConfigError("Action policy file must contain a YAML mapping")
        return document

    def _load_action_policy_file(self, raw_config: Dict[str, Any]) -> None:
        """Merge external action-policy YAML before Pydantic validation."""
        settings = raw_config.setdefault("settings", {})
        policy = settings.get("action_policy")
        if isinstance(policy, str):
            policy = {"policy_file": policy}
            settings["action_policy"] = policy
        if not isinstance(policy, dict):
            return
        if policy.get("system_file"):
            # This system's addition to the base policy (ActionPolicySystem).
            if policy.get("system"):
                raise ConfigError("Give a system policy inline or as system_file, not both")
            policy["system"] = self._read_policy_document(str(policy["system_file"]))
        if not policy.get("policy_file"):
            return
        document = self._read_policy_document(str(policy["policy_file"]))
        if "settings" in document:
            document = (document.get("settings") or {}).get("action_policy") or {}
        elif "action_policy" in document:
            document = document.get("action_policy") or {}
        if not isinstance(document, dict):
            raise ConfigError("External action_policy must be a YAML mapping")
        if document.get("policy_file"):
            raise ConfigError("Nested action policy files are not supported")
        if "system" in document or "system_file" in document:
            # A shared policy file serves many systems; each adds its own part.
            raise ConfigError("A system policy belongs to the system config, not to a policy file")
        settings["action_policy"] = self._merge_dicts(document, policy)
    
    def _load_config(self) -> None:
        """Load and validate configuration from YAML file."""
        try:
            # The repository file is the shipped default; the operator's copy in
            # ~/.grid/config shadows it, so a stash or a checkout cannot rewrite
            # the live models, providers and agents (core.user_config).
            from core import user_config

            # An adopted config is read from the layer alone: the checkout's copy
            # may be gone, reverted or rewritten without touching the server.
            if not user_config.readable(self.config_path):
                raise ConfigError(f"Configuration file {self.config_path} not found")

            raw_config = user_config.load_document(self.config_path)

            if not isinstance(raw_config, dict):
                raise ConfigError("Configuration root must be a YAML mapping")
            profile_resolver = getattr(self, "_model_profile_resolver", None)
            if profile_resolver is not None:
                try:
                    raw_config = profile_resolver.expand_document(
                        raw_config, self.config_path.parent
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Не удалось применить профили моделей: %s", exc)
            self._load_action_policy_file(raw_config)
            from core.models.model_registry import resolve_document

            raw_config = resolve_document(raw_config, self.config_path)

            # -----------------------------------------------------------------
            # Auto-attach base system tools for project configs
            # -----------------------------------------------------------------
            try:
                settings_dict = (raw_config or {}).get("settings") or {}
                project_tools_dict = settings_dict.get("project_tools") or {}
                base_tools = project_tools_dict.get("base_tools") or []

                if base_tools:
                    # Import system tools registry lazily to avoid heavy imports on startup
                    from tools.function_tools import AVAILABLE_TOOLS, TOOL_ALIASES, get_tool_info

                    tools_section = raw_config.setdefault("tools", {})
                    attached_count = 0

                    for tool_name in base_tools:
                        # Skip if tool is already declared explicitly in this config
                        if tool_name in tools_section:
                            continue

                        # Resolve actual system tool name via aliases
                        actual_name = TOOL_ALIASES.get(tool_name, tool_name)
                        if actual_name not in AVAILABLE_TOOLS:
                            logger.warning(
                                "Base tool '%s' from settings.project_tools.base_tools "
                                "not found in system tools registry; skipping",
                                tool_name,
                            )
                            continue

                        # Try to get human-friendly description from system tools
                        desc = ""
                        try:
                            info = get_tool_info(tool_name)
                            if isinstance(info, dict) and "error" not in info:
                                desc = info.get("description") or ""
                        except Exception:
                            # Fallback description if inspection fails
                            desc = ""

                        tools_section[tool_name] = {
                            "type": "function",
                            "description": desc or f"System tool '{tool_name}'",
                        }
                        attached_count += 1

                    if attached_count:
                        logger.info(
                            "Attached %s base system tool(s) to config from settings.project_tools.base_tools: %s",
                            attached_count,
                            base_tools,
                        )
            except Exception as e:
                logger.error(
                    "Failed to attach base system tools from settings.project_tools.base_tools: %s",
                    e,
                    exc_info=True,
                )

            # Validate using Pydantic
            self._config = GridConfig(**raw_config)
            
            # Validate system correctness (agents, tools, models integration) immediately after parsing
            self._validate_consistency()

            # Determine effective working directory
            config_wd = self._resolve_config_relative_path(self.config.settings.working_directory)
            allow_override = self.config.settings.allow_path_override

            if self._workspace_binding is not None:
                # A server binding is authoritative: allow_path_override is
                # about a caller's own choice of directory, not about the
                # space this server put the caller in.
                self._working_directory = self._workspace_binding
            elif self._cli_working_directory:
                if allow_override:
                    self._working_directory = self._cli_working_directory
                else:
                    logger.warning("Path override disabled in config. Ignoring CLI working directory.")
                    self._working_directory = config_wd or os.getcwd()
            else:
                # No CLI arg, prefer config, fall back to CWD
                self._working_directory = config_wd or os.getcwd()

            self._working_directory = os.path.abspath(self._working_directory)

            # Configuration loaded successfully - this will be traced automatically by Agents SDK

            # Do NOT change process working directory to preserve project-relative paths (e.g., logs/)
            # All file resolutions must go through get_absolute_path/working_directory
            if self._working_directory != os.getcwd():
                if os.path.exists(self._working_directory):
                    pass  # Using configured working directory for path resolution only (no chdir)
                else:
                    pass  # Configured working directory does not exist (will be ignored for path resolution)

            # Initialize project tools loader (if enabled)
            self._init_project_tools()

        except FileNotFoundError as e:
            raise ConfigError(f"Configuration file not found: {e}")
        except yaml.YAMLError as e:
            raise ConfigError(f"Invalid YAML format: {e}")
        except Exception as e:
            raise ConfigError(f"Configuration validation failed: {e}")

    def _init_project_tools(self) -> None:
        """Initialize project tools loader if enabled in configuration."""
        try:
            # Get project_tools settings
            project_tools_config = self.config.settings.project_tools

            logger.info(f"Project tools config: {project_tools_config}")

            # Check if configured and enabled
            if project_tools_config is None:
                logger.info("Project tools config is None - not configured")
                return

            if not project_tools_config.enabled:
                logger.info("Project tools loader is disabled in config")
                return

            # Get tools directory
            tools_directory = project_tools_config.tools_directory
            config_dir = str(self.config_path.parent.resolve())

            logger.info(f"[INIT] Initializing project tools from: {config_dir}/{tools_directory}")

            # Import and initialize loader
            from core.managers.project_tools_loader import initialize_project_tools

            loader = initialize_project_tools(config_dir, tools_directory)
            self.project_tools_loader = loader
            loaded_tools = loader.get_all_tools()

            logger.info(f"[OK] Loaded {len(loaded_tools)} project tools: {list(loaded_tools.keys())}")

        except Exception as exc:
            logger.error(f"[ERROR] Failed to initialize project tools: {exc}", exc_info=True)
            
    def _validate_consistency(self) -> None:
        """Validate structural consistency of agents, tools, models, and providers to ensure no unseen references exist."""
        # 1. Models and Providers
        if getattr(self.config, 'models', None):
            for model_key, model_config in self.config.models.items():
                if model_config.provider and model_config.provider not in self.config.providers:
                    raise ConfigError(f"System validation failed: Model '{model_key}' references unknown provider '{model_config.provider}'")

        # 2. Agents
        if getattr(self.config, 'agents', None):
            for agent_key, agent_config in self.config.agents.items():
                if getattr(agent_config, 'model', None):
                    for model_key in agent_config.model_keys():
                        if model_key not in self.config.models:
                            raise ConfigError(f"System validation failed: Agent '{agent_key}' references unknown model '{model_key}'")
                
                if getattr(agent_config, 'tools', None):
                    for tool in agent_config.tools:
                        if tool not in self.config.tools:
                            raise ConfigError(f"System validation failed: Agent '{agent_key}' references unknown tool '{tool}'")

        # 3. Checkers
        if getattr(self.config, 'checkers', None):
            for checker_key, checker_config in self.config.checkers.items():
                try: # handle dict vs Pydantic model representation
                    model_ref = checker_config.model if hasattr(checker_config, 'model') else checker_config.get('model')
                    if model_ref and model_ref not in self.config.models:
                        raise ConfigError(f"System validation failed: Checker '{checker_key}' references unknown model '{model_ref}'")
                except Exception:
                    pass
    
    def reload(self) -> None:
        """Reload configuration from file."""
        # Reloading configuration - this will be traced automatically by Agents SDK
        self._load_config()
        # Clear cached properties
        self._clear_cache()
        # The files this config was loaded from are watched for the next edit.
        self._refresh_source_stamps()
    
    def _clear_cache(self) -> None:
        """Clear cached method results if any callables expose ``cache_clear``."""
        cleared = 0
        for attr_name in dir(self):
            if attr_name.startswith("_"):
                continue
            attr = getattr(self, attr_name)
            cache_clear = getattr(attr, "cache_clear", None)
            if callable(cache_clear):
                cache_clear()
                cleared += 1
        if cleared:
            logger.debug("Cleared %s cached accessor(s) after config reload", cleared)
    
    def _profile_source_paths(self) -> List[Path]:
        """Файлы профилей моделей, от которых зависит эта конфигурация."""
        resolver = getattr(self, "_model_profile_resolver", None)
        getter = getattr(resolver, "source_paths", None)
        if not callable(getter):
            return []
        try:
            return [Path(path) for path in getter() if path is not None]
        except Exception:  # noqa: BLE001 - подпись не должна ломать конфиг
            return []

    def _watched_sources(self) -> tuple:
        from core.models.model_registry import loaded_registry_files

        return (self.config_path, *loaded_registry_files(), *self._profile_source_paths())

    def _refresh_source_stamps(self) -> None:
        """Remember the files this config was loaded from as they are now.

        A reload re-reads the config file and the catalog files it expands
        from (``catalog/models.yaml`` and friends), so those are watched too:
        an edit of a model binding applies as soon as this runs again. Профили
        моделей читаются тем же путём: их JSON тоже часть конфигурации.
        """
        from core import user_config

        self._source_stamps = {}
        for path in self._watched_sources():
            self._source_stamps[Path(path)] = user_config.stamp(path)

    def _sources_changed(self) -> bool:
        """Whether a file this config was loaded from changed on disk.

        A file seen for the first time becomes the baseline, not a change: the
        registry cache names files other configs read as well, and a file this
        config never read cannot have fed it.
        """
        from core import user_config

        for path in self._watched_sources():
            stamp = user_config.stamp(path)
            known = self._source_stamps.get(Path(path))
            if known == stamp:
                continue
            if known is None:
                self._source_stamps[Path(path)] = stamp
                continue
            return True
        return False

    def maybe_reload(self) -> bool:
        """Reload when a file this config was loaded from changed.

        Each turn is served from the config as it is on disk now, so an
        edited model list or catalog applies to the next turn, not to the
        next restart. A reload that fails - a broken edit - is logged and the
        last validated configuration keeps serving, so one bad edit never
        stops the turns; the next good edit applies as soon as it lands.
        """
        if not self._sources_changed():
            return False
        try:
            self.reload()
        except Exception as exc:  # noqa: BLE001 - a broken edit must not stop the turns
            logger.warning("Config reload skipped, the last edit is not valid: %s", exc)
            return False
        return True

    @property
    def config(self) -> GridConfig:
        """Get validated configuration."""
        if self._config is None:
            raise ConfigError("Configuration not loaded")
        return self._config
    
    # Memory
    def get_memory_config(self):
        """Return validated optional memory settings."""
        return self.config.memory

    def get_search_config(self):
        """Return validated hybrid chat search settings."""
        return self.config.search

    def memory_location(
        self, *, tenant_id: Optional[str] = None, root: Optional[str] = None, db_path: Optional[str] = None
    ):
        """The one place memory lives: (workspace root, SQLite path, identity).

        Agents (``AgentFactory.get_memory_manager``), the memory tools and the web
        chat's memory API all resolve it here, so what one stores the others read:
        the same ``.grid/memory.sqlite`` of the workspace and the same namespace
        (hash of workspace + identity). ``tenant_id`` overrides the configured one;
        ``root`` the workspace - a chat working in a space of its own keeps the
        memory of its user's space (web_chat.space). ``db_path`` is a file the
        host keeps outside the workspace, where the agents cannot reach it; it
        replaces ``storage_path``, never the namespace.
        """
        settings = self.get_memory_config()
        root = Path(root or self.get_working_directory()).resolve(strict=True)
        if db_path:
            return root, Path(db_path).resolve(), tenant_id or settings.tenant_id
        path = (root / settings.storage_path).resolve()
        if not path.is_relative_to(root):
            raise ConfigError("Memory storage_path escapes workspace")
        return root, path, tenant_id or settings.tenant_id

    def create_memory_manager(
        self, *, tenant_id: Optional[str] = None, force: bool = False, root: Optional[str] = None,
        db_path: Optional[str] = None, codec: Optional[Any] = None,
    ):
        """Create a host-bound manager; callers own its lifetime and cache.

        ``force`` builds the (local) manager even when ``memory.enabled`` is off;
        ``root`` is the workspace whose memory it is (:meth:`memory_location`).
        """
        from core.memory import MemoryConfig, MemoryManager, TencentGatewayConfig

        settings = self.get_memory_config()
        if not settings.enabled and not force:
            return None
        root, path, identity = self.memory_location(tenant_id=tenant_id, root=root, db_path=db_path)
        gateway = None
        if settings.enabled and settings.backend != "sqlite":
            gateway = TencentGatewayConfig(
                team_id=settings.team_id, user_id=identity if tenant_id else settings.user_id,
                agent_id=settings.agent_id, service_id=settings.service_id,
                base_url=settings.tencent_url,
                bearer_token=os.environ.get(settings.api_key_env) if settings.api_key_env else None,
            )
        return MemoryManager.from_config(MemoryConfig(
            workspace_root=root, backend=settings.backend if settings.enabled else "sqlite",
            db_path=path, tenant_id=identity, tencent=gateway,
        ), codec=codec)

    # Working directory methods
    def get_working_directory(self) -> str:
        """Get current working directory."""
        return self._working_directory

    @property
    def workspace_binding(self) -> Optional[str]:
        """The server-bound workspace of this config, if it has one."""
        return self._workspace_binding
    
    def get_config_directory(self) -> str:
        """Get configuration directory."""
        config_dir = self._resolve_config_relative_path(self.config.settings.config_directory)
        return config_dir or str(self.config_path.parent.resolve())
    
    def bind_workspace(self, binding: Optional[str]) -> "Config":
        """Bind an already-loaded config to a server space, without a reload.

        A config that reached the server loaded with a plain override (a
        private system built through BuilderAccess) still must not keep a
        ``settings.working_directory`` of its own once a space owns it.
        Returns the config, so a loader can bind what it just built.
        """
        if binding is None:
            return self
        self._workspace_binding = self._validated_workspace_binding(binding)
        self._working_directory = os.path.abspath(self._workspace_binding)
        return self

    def set_working_directory(self, path: str) -> None:
        """Set working directory if allowed."""
        if self._workspace_binding is not None:
            # The binding is the directory the server put this space in: no
            # caller may move it, just as ``allow_path_override`` never did.
            logger.warning("Working directory is bound to %s; ignoring %r", self._workspace_binding, path)
            return
        if not self.config.settings.allow_path_override:
            # Path override is disabled in configuration
            logger.warning("Path override is disabled in configuration")
            return
        
        self._working_directory = os.path.abspath(path)
        logger.info(f"Working directory set to: {self._working_directory}")
    
    def get_absolute_path(self, relative_path: str) -> str:
        """Convert relative path to absolute based on working directory, returning POSIX-style path separators for consistency across OSes."""
        # If absolute, return normalized POSIX string
        if os.path.isabs(relative_path):
            return relative_path.replace('\\', '/')
        # Join using pathlib and normalize to POSIX string
        return (Path(self.get_working_directory()) / relative_path).as_posix()

    def get_logs_directory(self) -> str:
        """Return logs directory from config, or ~/.grid/logs when not configured."""
        from utils.grid_paths import resolve_logs_directory

        configured = self.get("settings.logs_directory")
        return resolve_logs_directory(
            configured,
            working_directory=self.get_working_directory(),
        ).as_posix()
    
    # Provider methods
    def get_provider(self, provider_key: str) -> ProviderConfig:
        """Get provider configuration."""
        if provider_key not in self.config.providers:
            raise ConfigError(f"Provider '{provider_key}' not found")
        return self.config.providers[provider_key]
    
    def get_api_key(self, provider_key: str) -> Optional[str]:
        """The first key of the provider: the one a request signs with by default."""
        keys = self.get_api_keys(provider_key)
        return keys[0].secret if keys else None

    def get_api_keys(self, provider_key: str) -> List[Any]:
        """Every key of *provider_key* in the order requests try them.

        A provider lists its keys as an agent lists its models: the first one
        that is not out of quota serves the request. A key whose variable is
        unset is not in the list, so a second, unused key never breaks the first.
        """
        from core.credentials import EnvCredentials

        provider = self.get_provider(provider_key)
        keys = EnvCredentials().keys(provider)
        if not keys:
            logger.warning(f"No API key found for provider '{provider_key}'")
        return list(keys)
    
    # Model methods
    def get_model(self, model_key: str) -> ModelConfig:
        """Get model configuration."""
        if model_key not in self.config.models:
            raise ConfigError(f"Model '{model_key}' not found")
        return self.config.models[model_key]
    
    # Agent methods
    def get_agent(self, agent_key: str) -> AgentConfig:
        """Get agent configuration."""
        if agent_key not in self.config.agents:
            raise ConfigError(f"Agent '{agent_key}' not found")
        agent = self.config.agents[agent_key]
        resolver = getattr(self, "_model_profile_resolver", None)
        if resolver is not None:
            return resolver.resolve_agent(agent_key, agent, self.config)
        return agent
    
    def get_default_agent(self) -> str:
        """Get default agent key."""
        return self.config.settings.default_agent
    
    def list_agents(self) -> Dict[str, str]:
        """List all available agents with descriptions."""
        return {
            key: agent.description or agent.name 
            for key, agent in self.config.agents.items()
        }
    
    # Tool methods
    def get_tool(self, tool_key: str) -> ToolConfig:
        """Get tool configuration."""
        if tool_key not in self.config.tools:
            raise ConfigError(f"Tool '{tool_key}' not found")
        tool = self.config.tools[tool_key]
        resolver = getattr(self, "_model_profile_resolver", None)
        if resolver is not None:
            return resolver.resolve_tool(tool_key, tool, self.config)
        return tool
    
    # Prompt methods
    def get_prompt_template(self, template_key: str) -> str:
        """Get prompt template."""
        if template_key not in self.config.prompt_templates:
            raise ConfigError(f"Prompt template '{template_key}' not found")
        return self.config.prompt_templates[template_key]

    def skill_path(self, skill_name: str) -> Optional[Path]:
        """Path of a system skill file in the skills/ directory next to config, if present."""
        skills_dir = self.config_path.parent / "skills"
        for ext in (".md", ".txt"):
            candidate = skills_dir / f"{skill_name}{ext}"
            if candidate.exists():
                return candidate
        return None

    def _load_skill_file(self, skill_name: str) -> Optional[str]:
        """Load a system skill .md file from the skills/ directory next to config."""
        skill_path = self.skill_path(skill_name)
        if skill_path is None:
            logger.warning(f"System skill '{skill_name}' not found in {self.config_path.parent / 'skills'}")
            return None
        try:
            return skill_path.read_text(encoding="utf-8")
        except Exception as exc:
            logger.warning(f"Failed to read skill file {skill_path}: {exc}")
            return None

    def missing_system_skills(self, agent_key: str) -> List[str]:
        """Skills an agent declares and this config does not have.

        ``system_skills`` is a promise: the agent runs with those instructions.
        A name with no file in ``skills/`` (or an unreadable one) is not a
        warning to shrug off - the agent would silently work without the rules
        its system says it follows. Callers use this to refuse to start a run
        (core.tool_check.readiness, web_chat.systems) instead of doing so.
        """
        agent = self.get_agent(agent_key)
        return [name for name in (agent.system_skills or []) if self.skill_path(name) is None]

    def build_agent_prompt_sections(self, agent_key: str) -> List[PromptSection]:
        """Build structured prompt sections for an agent."""
        agent_config = self.get_agent(agent_key)

        if agent_config.custom_prompt:
            base_prompt = agent_config.custom_prompt
        else:
            base_prompt = self.get_prompt_template(agent_config.base_prompt)

        sections = [
            PromptSection(
                key="base_prompt",
                content=base_prompt,
                scope="static",
            )
        ]

        for skill_name in agent_config.system_skills:
            content = self._load_skill_file(skill_name)
            if content:
                sections.append(
                    PromptSection(
                        key=f"skill_{skill_name}",
                        content=content.strip(),
                        scope="static",
                    )
                )

        tool_descriptions = []
        for tool_name in agent_config.tools:
            try:
                tool_config = self.get_tool(tool_name)
                if tool_config.prompt_addition:
                    tool_descriptions.append(tool_config.prompt_addition)
            except ConfigError:
                logger.warning(f"Tool '{tool_name}' not found for agent '{agent_key}'")

        common_rules = getattr(self.config.settings, 'tools_common_rules', None)
        if common_rules:
            sections.append(
                PromptSection(
                    key="tools_common_rules",
                    content="\nRules for using tools (general):\n" + str(common_rules),
                    scope="static",
                )
            )
        if tool_descriptions:
            sections.append(
                PromptSection(
                    key="tool_capabilities",
                    content="\n".join(["\nAvailable tools:", *tool_descriptions]),
                    scope="static",
                )
            )
        if "orchestrate" in agent_config.tools:
            catalog = self.executor_model_catalog()
            if catalog:
                sections.append(PromptSection(key="executor_models", content=catalog, scope="static"))

        return sections

    def executor_model_catalog(self) -> Optional[str]:
        """The executor models ``orchestrate`` may run on, for its caller to pick from.

        Only with ``tools.orchestrate.model_choice``: the tiers in order, then
        each model with what its config says of it. Drawn from the config, so
        it never offers more than the operator set up.
        """
        try:
            tool = self.get_tool("orchestrate")
        except ConfigError:
            return None
        if not tool.model_choice:
            return None
        tiers = tool.tiers or {}
        models = [tool.models] if isinstance(tool.models, str) else list(tool.models or [])
        keys = list(dict.fromkeys([*models, *(key for tier in tiers.values() for key in tier)]))
        if not keys:
            return None
        lines = ["\nExecutor models for `orchestrate` (`model` picks one; `tier` a list tried in order):"]
        if models:
            lines.append(f"- without tier or model: {' -> '.join(models)}")
        lines.extend(f"- tier {name}: {' -> '.join(tier)}" for name, tier in tiers.items())
        for key in keys:
            model = self.config.models.get(key)
            if model is None:
                continue
            facts = [model.description or model.name, f"context {model.context_window // 1000}k"]
            if model.capabilities:
                facts.append(", ".join(model.capabilities))
            lines.append(f"- `{key}`: {' · '.join(facts)}")
        return "\n".join(lines)
    
    def _legacy_build_agent_prompt(self, agent_key: str) -> str:
        """Build complete prompt for agent including tool descriptions."""
        agent_config = self.get_agent(agent_key)
        
        # Base prompt
        if agent_config.custom_prompt:
            base_prompt = agent_config.custom_prompt
        else:
            base_prompt = self.get_prompt_template(agent_config.base_prompt)
        
        # Tool descriptions
        tool_descriptions = []
        for tool_name in agent_config.tools:
            try:
                tool_config = self.get_tool(tool_name)
                if tool_config.prompt_addition:
                    tool_descriptions.append(tool_config.prompt_addition)
            except ConfigError:
                logger.warning(f"Tool '{tool_name}' not found for agent '{agent_key}'")
        
        # Combine parts
        parts = [base_prompt]
        # General rules for tools (if set) — add once
        common_rules = getattr(self.config.settings, 'tools_common_rules', None)
        if common_rules:
            parts.append("\nRules for using tools (general):")
            parts.append(str(common_rules))
        if tool_descriptions:
            parts.append("\nAvailable tools:")
            parts.extend(tool_descriptions)
        
        return "\n".join(parts)
    
    def build_agent_prompt(self, agent_key: str) -> str:
        """Build complete prompt for agent including tool descriptions."""
        return "\n".join(
            section.content
            for section in self.build_agent_prompt_sections(agent_key)
            if section.content
        )

    # Settings methods
    def is_debug(self) -> bool:
        """Check if debug mode is enabled."""
        return self.config.settings.debug
    
    def is_mcp_enabled(self) -> bool:
        """Check if MCP is globally enabled."""
        return self.config.settings.mcp_enabled
    
    def get_max_history(self) -> int:
        """Get maximum history size."""
        return self.config.settings.max_history
    
    def get_max_turns(self, agent_key: Optional[str] = None) -> int:
        """Maximum turns per run; 0 means no limit.

        A per-agent ``max_turns`` wins over ``settings.max_turns`` so a
        coordinating agent can outlast the system-wide turn budget.
        """
        if agent_key is not None:
            agent = self.config.agents.get(agent_key)
            if agent is not None and agent.max_turns is not None:
                return agent.max_turns
        return self.config.settings.max_turns

    def get_agent_timeout(self, agent_key: Optional[str] = None) -> int:
        """Agent execution timeout in seconds; 0 means no timeout.

        A per-agent ``timeout`` wins over ``settings.agent_timeout`` so a
        coordinating agent can outlive the system-wide limit.
        """
        if agent_key is not None:
            agent = self.config.agents.get(agent_key)
            if agent is not None and agent.timeout is not None:
                return agent.timeout
        return self.config.settings.agent_timeout

    def get_proxy(self) -> Optional[str]:
        """Proxy URL for outgoing requests: settings.proxy, then HTTPS_PROXY, then HTTP_PROXY."""
        if self.config.settings.proxy:
            return self.config.settings.proxy
        # An empty variable (common in container images) means no proxy, not "".
        return os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or None

    @staticmethod
    def _is_local_or_private_host(host: Optional[str]) -> bool:
        """
        Return True if host is localhost or a private/LAN IP.

        This is used to prevent routing local providers (e.g. LM Studio on LAN)
        through a global proxy intended for external APIs.
        """
        if not host:
            return False
        h = host.strip().lower()
        if h in ("localhost", "127.0.0.1", "::1"):
            return True
        if h.endswith(".local"):
            return True
        try:
            ip = ipaddress.ip_address(h)
            return bool(
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
            )
        except ValueError:
            # Not an IP (domain name). Treat as non-local unless it matches known patterns.
            return False

    def get_proxy_for_provider(self, provider_key: Optional[str] = None) -> Optional[str]:
        """
        Provider-aware proxy resolution.

        Rule:
        - For providers with local/private base_url host (LAN/localhost), return None.
        - Otherwise return the global proxy (settings.proxy / env).
        """
        if not provider_key:
            return self.get_proxy()
        try:
            provider = self.get_provider(provider_key)
            base_url = getattr(provider, "base_url", None) or ""
            host = urlparse(base_url).hostname
            if self._is_local_or_private_host(host):
                return None
        except Exception:
            # If we cannot resolve provider details, fall back to global proxy.
            pass
        return self.get_proxy()

    def get(self, key: str, default: Any = None) -> Any:
        """
        Get arbitrary configuration value using dot notation.
        
        Args:
            key: Dot-separated key path (e.g., 'settings.max_history')
            default: Default value if key not found
            
        Returns:
            Configuration value or default
            
        Example:
            config.get('settings.max_history', 5)
        """
        try:
            keys = key.split('.')
            value = self.config
            for k in keys:
                # Try as attribute first (for Pydantic models)
                if hasattr(value, k):
                    value = getattr(value, k)
                elif isinstance(value, dict) and k in value:
                    value = value[k]
                else:
                    return default
            return value if value is not None else default
        except Exception:
            return default
