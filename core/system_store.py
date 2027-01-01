"""Systems created from the web chat: one directory each, beside the hand-written ones.

The catalogs (``routing.yaml``, ``deploy/routing.yaml``) are written by the
operator and list the systems they curate. A system created from the web chat
lives instead in the catalog's ``routing.systems_dir``::

    systems/<key>/
      config.yaml    the system's Grid config
      system.yaml    its manifest: name, router description, status, origin
      skills/        the skills its agents use

and goes through a lifecycle recorded in the manifest:

    draft      only admins see it, and only when they pick it by hand - to test it
    published  the router offers it to everyone, like a catalog system
    archived   nobody sees it; its files stay for the record

So publishing changes one file and no catalog: the router reads the published
systems of ``systems_dir`` next to the catalog's own (core.routing.AutoRouter).
The directory is in the repository, so every created system is versioned.
The same store format also holds private user systems outside the workspace,
under users/<id>/built_systems/. There, published means active for that user's
router only; the shared catalog never reads that store.
"""

from __future__ import annotations

import logging
import copy
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger("grid.system_store")

#: A system key: what the router, the picker and the directory are named by.
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
CONFIG_FILE = "config.yaml"
MANIFEST_FILE = "system.yaml"
SKILLS_DIR = "skills"

Status = Literal["draft", "published", "archived"]

#: What the system builder is told about the layout of a created system.
SYSTEMS_README_HINT = (
    "A created system is <store>/<key>/: config.yaml, skills/<name>.md (an agent lists them in "
    "system_skills, without .md), tools/<package>/ for tool packages (Python with @function_tool "
    "functions; one `type: function` tool per function, with tool_package: tools/<package> and name: "
    "<the function>, or one MCP tool with tool_package: tools/<package> for all of them), README.md. Relative paths in config.yaml start from that directory."
)


class StoreError(ValueError):
    """A request the store refuses; the message is safe to show."""


class SystemOrigin(BaseModel):
    """Who made a system and from what."""

    model_config = ConfigDict(extra="forbid")

    #: "admin": written by an admin; "user": imported from a user's own system.
    kind: Literal["admin", "user"] = "admin"
    user_id: str = ""
    username: str = ""
    #: The system it was copied from, or the user system it was imported from.
    source: str = ""


class SystemManifest(BaseModel):
    """What the router and the systems page know about a created system."""

    model_config = ConfigDict(extra="forbid")

    key: str
    name: str = Field(min_length=1, max_length=80)
    #: What the router picks the system by.
    description: str = Field(default="", max_length=2000)
    requires: List[str] = Field(default_factory=list)
    status: Status = "draft"
    origin: SystemOrigin = Field(default_factory=SystemOrigin)
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    published_at: Optional[float] = None
    #: The catalog or library system this one is a personal copy of (:meth:`BuilderAccess.copy_into_store`).
    #: A published copy with an ``override_of`` stands in for the original in its owner's space.
    override_of: str = ""


def store_for_catalog(catalog: Any) -> Optional["SystemStore"]:
    """The store a catalog config names in ``routing.systems_dir``, else None.

    The directory is relative to the catalog file.
    """
    directory = catalog.config.routing.systems_dir
    if not directory:
        return None
    path = Path(directory)
    if not path.is_absolute():
        path = Path(catalog.config_path).resolve().parent / path
    return SystemStore(path.resolve())


#: Action-policy settings that decide what runs unjudged: an operator's only.
_OPERATOR_POLICY_FIELDS = frozenset({
    "filters", "default_filter", "approvals", "tool_effects", "secret_paths",
    "protected_paths", "untrusted_paths", "readonly_commands",
    "validator", "mode", "kinds", "prompts",
})


def check_key(key: str) -> str:
    if not KEY_PATTERN.fullmatch(key or ""):
        raise StoreError(
            "A system key is 2-40 characters: lowercase letters, digits, '-' and '_', starting with a letter."
        )
    return key


class SystemStore:
    """The created systems under one directory."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    # -- reading -----------------------------------------------------------------------
    def directory(self, key: str) -> Path:
        return self.root / check_key(key)

    def config_path(self, key: str) -> Path:
        return self.directory(key) / CONFIG_FILE

    def list(self) -> List[SystemManifest]:
        """Every readable system, oldest first; an unreadable one is logged and skipped."""
        if not self.root.is_dir():
            return []
        manifests = []
        for entry in sorted(self.root.iterdir()):
            if not entry.is_dir() or not KEY_PATTERN.fullmatch(entry.name):
                continue
            try:
                manifests.append(self._read(entry.name))
            except (OSError, ValueError, ValidationError) as exc:
                logger.error("Created system %s is unreadable: %s", entry.name, exc)
        return sorted(manifests, key=lambda manifest: manifest.created_at)

    def published(self) -> List[SystemManifest]:
        return [manifest for manifest in self.list() if manifest.status == "published"]

    def get(self, key: str) -> SystemManifest:
        if not (self.directory(key) / MANIFEST_FILE).is_file():
            raise StoreError(f"No created system '{key}'.")
        return self._read(key)

    def exists(self, key: str) -> bool:
        return self.directory(key).exists()

    def config_text(self, key: str) -> str:
        """The system's config as it is in force: the operator's file, else the stored one."""
        from core import user_config

        return user_config.current_text(self.config_path(key))

    def _write_config(self, key: str, config_text: str, *, expected: Optional[str] = None) -> None:
        """Write a system's config where every other config edit goes (core.user_config).

        С *expected* запись — CAS штатного хранилища: текст в силе обязан
        совпасть с ожидаемым, иначе RuntimeError и файл не тронут.
        """
        from core import user_config

        user_config.write_text(self.config_path(key), config_text, expected=expected)

    def _read(self, key: str) -> SystemManifest:
        document = yaml.safe_load((self.root / key / MANIFEST_FILE).read_text(encoding="utf-8")) or {}
        manifest = SystemManifest(**document)
        if manifest.key != key:
            raise ValueError(f"manifest names '{manifest.key}', directory is '{key}'")
        return manifest

    # -- writing -----------------------------------------------------------------------
    def create(
        self,
        manifest: SystemManifest,
        config_text: str,
        *,
        skills_from: Optional[Path] = None,
    ) -> SystemManifest:
        """Write a new system; *skills_from* is a skills directory to copy.

        The directory is made exclusively, so two requests for one key cannot
        both win.
        """
        directory = self.directory(manifest.key)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            directory.mkdir()
        except FileExistsError:
            raise StoreError(f"A created system '{manifest.key}' already exists.") from None
        try:
            if skills_from is not None and skills_from.is_dir():
                shutil.copytree(skills_from, directory / SKILLS_DIR)
            self._write_config(manifest.key, config_text)
            now = time.time()
            manifest = manifest.model_copy(update={"created_at": now, "updated_at": now})
            self._write_manifest(manifest)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            from core import user_config

            user_config.discard(self.config_path(manifest.key))
            raise
        return manifest

    def write_config(self, key: str, config_text: str, *, expected: Optional[str] = None) -> SystemManifest:
        self.get(key)
        self._write_config(key, config_text, expected=expected)
        return self.touch(key)

    def update(self, key: str, **changes: Any) -> SystemManifest:
        """Change manifest fields other than the key, status and dates."""
        allowed = {"name", "description", "requires"}
        if not set(changes) <= allowed:
            raise StoreError(f"Only {', '.join(sorted(allowed))} can be changed here.")
        manifest = self.get(key).model_copy(update={**changes, "updated_at": time.time()})
        self._write_manifest(SystemManifest(**manifest.model_dump()))
        return manifest

    def set_status(self, key: str, status: Status) -> SystemManifest:
        manifest = self.get(key)
        now = time.time()
        changes: Dict[str, Any] = {"status": status, "updated_at": now}
        if status == "published":
            changes["published_at"] = now
        manifest = manifest.model_copy(update=changes)
        self._write_manifest(manifest)
        return manifest

    def touch(self, key: str) -> SystemManifest:
        manifest = self.get(key).model_copy(update={"updated_at": time.time()})
        self._write_manifest(manifest)
        return manifest

    def delete(self, key: str) -> None:
        """Remove a system for good; a published one must be withdrawn first."""
        if self.get(key).status == "published":
            raise StoreError("Withdraw the system before deleting it.")
        shutil.rmtree(self.directory(key))
        from core import user_config

        # A config adopted from the page outlives the directory it came from.
        user_config.discard(self.config_path(key))

    def _write_manifest(self, manifest: SystemManifest) -> None:
        text = yaml.safe_dump(manifest.model_dump(), allow_unicode=True, sort_keys=False)
        _write(self.directory(manifest.key) / MANIFEST_FILE, text)


def canonicalize_config(text: str, config_path: Optional[Path] = None) -> str:
    """A config's one canonical form: validated, without comments and redundant fields.

    The text is parsed and checked against the schema, then dumped anew, so YAML
    comments, banners and flow-style noise cannot survive by construction. A tool
    that repeats its own key as ``name`` or a built-in function tool that repeats a
    description carries nothing the defaults do not, and is cleaned up.
    """
    from schemas import GridConfig

    document = yaml.safe_load(text) or {}
    if not isinstance(document, dict):
        raise ValueError("A config is a YAML mapping.")
    from core.models.model_registry import resolve_document
    from utils.exceptions import ConfigError

    try:
        GridConfig(**resolve_document(document, config_path))
    except ConfigError as exc:
        raise StoreError(str(exc)) from exc
    tools = document.get("tools")
    if isinstance(tools, dict):
        from tools.function_tools import AVAILABLE_TOOLS, TOOL_ALIASES

        for key, tool in tools.items():
            if not isinstance(tool, dict):
                continue
            if tool.get("name") == key:
                del tool["name"]
            if (
                tool.get("type") == "function"
                and not tool.get("tool_package")
                and "description" in tool
                and TOOL_ALIASES.get(key, key) in AVAILABLE_TOOLS
            ):
                del tool["description"]
    return yaml.safe_dump(document, allow_unicode=True, sort_keys=False)


def _write(path: Path, text: str) -> None:
    """Replace *path* atomically: a reader sees the old file or the new one."""
    partial = path.with_name(path.name + ".tmp")
    partial.write_text(text, encoding="utf-8")
    os.replace(partial, path)


# -- configs moved to another directory -------------------------------------------------
def relocate_config(document: Dict[str, Any], source_dir: Path, target_dir: Path) -> Dict[str, Any]:
    """A config *document* read from *source_dir*, rewritten to work from *target_dir*.

    Relative paths in a config resolve against its own directory. A copy keeps
    reaching what the original reached: the project tools, the config directory,
    the logs, the action policy files and the files an MCP command names. The
    skills are copied beside the new config instead (:meth:`SystemStore.create`),
    since a system reads them from there and nowhere else. The working
    directory is left as it is: a system works in its own directory or, in the
    web chat, in the user's workspace.
    """
    source_dir, target_dir = source_dir.resolve(), target_dir.resolve()

    def moved(value: Any) -> Any:
        if not isinstance(value, str) or not value or os.path.isabs(value):
            return value
        return Path(os.path.relpath(source_dir / value, target_dir)).as_posix()

    for field in ("providers_file", "models_file"):
        value = document.get(field)
        if isinstance(value, list):
            document[field] = [moved(item) for item in value]
        elif isinstance(value, str):
            document[field] = moved(value)

    settings = document.get("settings")
    if isinstance(settings, dict):
        for field in ("config_directory", "logs_directory"):
            if settings.get(field) not in (None, "."):
                settings[field] = moved(settings[field])
        tools = settings.get("project_tools")
        if isinstance(tools, dict) and tools.get("enabled", True):
            tools["tools_directory"] = moved(tools.get("tools_directory") or "./tools")
        policy = settings.get("action_policy")
        if isinstance(policy, str):
            settings["action_policy"] = moved(policy)
        elif isinstance(policy, dict):
            for field in ("policy_file", "system_file"):
                if isinstance(policy.get(field), str):
                    policy[field] = moved(policy[field])
    for tool in (document.get("tools") or {}).values():
        command = tool.get("server_command") if isinstance(tool, dict) else None
        if isinstance(command, list):
            tool["server_command"] = [
                moved(part) if isinstance(part, str) and (source_dir / part).exists() else part
                for part in command
            ]
    return document


# -- a preset, made private ---------------------------------------------------------------
def _title(key: str) -> str:
    return key.replace("_", " ").replace("-", " ").strip().title() or key


def _base_providers(base_config: Any) -> Dict[str, Any]:
    """The providers in force on the server, as the builder may show them (keys hidden)."""
    from core import user_config
    from core.models.model_registry import resolve_document
    from utils.exceptions import ConfigError

    document = yaml.safe_load(user_config.current_text(base_config.config_path)) or {}
    try:
        document = resolve_document(document, base_config.config_path)
    except ConfigError as exc:
        raise StoreError(str(exc)) from exc
    offered = {
        name: provider
        for name, provider in (document.get("providers") or {}).items()
        if not (isinstance(provider, dict) and provider.get("operator_only"))
    }
    return BuilderAccess.redact_providers(offered)


def _repository_root() -> Path:
    """The checkout the server runs from (``core/system_store.py`` -> its root)."""
    return Path(__file__).resolve().parent.parent


def _declared_tools_directory(document: Dict[str, Any], config_path: Path) -> Optional[Path]:
    """The project tools directory a config names, resolved to a canonical path."""
    settings = document.get("settings")
    tools = settings.get("project_tools") if isinstance(settings, dict) else None
    if not isinstance(tools, dict) or not tools.get("enabled", False):
        return None
    directory = tools.get("tools_directory") or "./tools"
    if not isinstance(directory, str):
        return None
    candidate = Path(directory)
    if not candidate.is_absolute():
        candidate = config_path.parent / candidate
    try:
        return candidate.resolve()
    except OSError:
        return None


def _runs_checkout_module(command: Any) -> bool:
    """Whether an MCP server command runs a module of the server's own checkout.

    ``python -m core.codeindex.mcp`` names code that ships with Grid; a copy may
    keep that declaration. ``python server.py`` names a file beside a preset -
    the operator's to run, never a private copy's.
    """
    if not isinstance(command, (list, tuple)):
        return False
    for index, token in enumerate(command):
        if str(token) != "-m" or index + 1 >= len(command):
            continue
        module = str(command[index + 1]).strip()
        if not module:
            continue
        parts = module.split(".")
        root = _repository_root()
        if root.joinpath(*parts).with_suffix(".py").is_file() or root.joinpath(*parts, "__init__.py").is_file():
            return True
    return False


def _same_mcp_declaration(tool: Any, trusted: Any) -> bool:
    """Whether *tool* is *trusted*: the same command, arguments and environment."""
    if not isinstance(tool, dict) or not isinstance(trusted, dict):
        return False
    for field in ("server_command", "args", "env_vars", "cwd"):
        if tool.get(field) != trusted.get(field):
            return False
    return True


def _keep_models(value: Any, models: Dict[str, Any], fallback: str) -> Any:
    """An agent's model, restricted to what *models* offers, with no key named twice.

    A fallback chain keeps its order; a key the server does not offer drops out
    instead of turning into a second copy of the fallback (which no agent config
    accepts: ``Agent model fallback list must not contain duplicates``).
    """
    if not isinstance(value, list):
        return value if value in models else fallback
    kept = [key for key in dict.fromkeys(value) if key in models]
    return kept or [fallback]


def privatize_document(
    document: Dict[str, Any],
    base_config: Any,
    source_dir: Path,
    target_dir: Path,
    *,
    providers: Optional[Dict[str, Any]] = None,
    agents: Optional[List[str]] = None,
    trusted_project_tools: Optional[set] = None,
    allowed_models: Optional[Dict[str, Any]] = None,
    trusted_mcp_tools: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """A catalog system's config, rewritten to stand alone in a private store.

    A preset may point at the server's registry files, import project tools, name
    its own policy files, run MCP servers from the host and use models the server
    keeps to itself. A private copy inherits none of that: the policy and the
    routing are dropped, the models are narrowed to a selection
    (``models: {use: [...]}``, a refine the preset asked for kept) and no
    provider is written at all - a copy's models take theirs from the catalog in
    force, so a base URL, a key or a subscription window can never be frozen
    into an account's config. Project tools are kept only from
    *trusted_project_tools* (:meth:`BuilderAccess.trusted_project_tools`) - the
    directories the catalog's own systems ship with - and the function tools
    they provide stay with them.
    MCP servers of the server's own code (``python -m core.codeindex.mcp``, see
    :meth:`BuilderAccess.trusted_mcp_tools`) stay as they were declared.
    The result is meant to pass :meth:`BuilderAccess.validate` for a private
    store. Only *agents* are kept when given. Returns the document, moved to
    *target_dir*.
    """
    from core.models.model_registry import resolve_document
    from utils.exceptions import ConfigError

    if not isinstance(document, dict):
        raise StoreError("A config is a YAML mapping.")
    source_dir, target_dir = Path(source_dir), Path(target_dir)
    try:
        resolved = resolve_document(copy.deepcopy(document), source_dir / CONFIG_FILE)
    except ConfigError as exc:
        raise StoreError(str(exc)) from exc
    if providers is None:
        providers = _base_providers(base_config)
    trusted_project_tools = set(trusted_project_tools or ())
    trusted_mcp_tools = dict(trusted_mcp_tools or {})

    # The models this server offers to accounts: its config's own, and the rest
    # of the catalog's registry (a preset may use a model the base config never
    # names - pipeline's kimi-k2.6, say). Never one on the operator's own providers.
    allowed: Dict[str, Any] = dict(allowed_models or {})
    if not allowed:
        for name, trusted in (base_config.config.models or {}).items():
            provider = base_config.config.providers.get(trusted.provider)
            if provider is not None and getattr(provider, "operator_only", False):
                continue
            allowed[name] = trusted
    models = {
        name: copy.deepcopy(entry)
        for name, entry in (resolved.get("models") or {}).items()
        if name in allowed
    }
    if providers:
        # A model whose provider this server does not offer cannot be routed
        # here at all: a preset that names one is copied without it.
        for name in [name for name, entry in models.items() if entry.get("provider") not in providers]:
            del models[name]
    if not models:
        raise StoreError("The system uses no model this server offers to accounts; it cannot be copied.")
    base_agent = (base_config.config.agents or {}).get(base_config.get_default_agent())
    fallback = getattr(base_agent, "primary_model", "")
    if fallback not in models:
        declared_default = (resolved.get("agents") or {}).get(
            (resolved.get("settings") or {}).get("default_agent")
        ) if isinstance(resolved.get("settings"), dict) else None
        preferred = declared_default.get("model") if isinstance(declared_default, dict) else None
        if isinstance(preferred, str) and preferred in models:
            fallback = preferred
        elif isinstance(preferred, list) and preferred and preferred[0] in models:
            fallback = preferred[0]
        else:
            fallback = sorted(models)[0]

    declared = resolved.get("agents") or {}
    if not isinstance(declared, dict) or not declared:
        raise StoreError("A system without agents cannot be copied.")
    tools = resolved.get("tools") if isinstance(resolved.get("tools"), dict) else {}
    if agents is not None:
        unknown = set(agents) - set(declared)
        if unknown:
            raise StoreError(f"The system has no agents {', '.join(sorted(unknown))}.")
        if not agents:
            raise StoreError("Keep at least one agent.")
        for key in [key for key in declared if key not in agents]:
            del declared[key]
        dropped = [
            name
            for name, tool in tools.items()
            if isinstance(tool, dict) and tool.get("type") == "agent" and tool.get("target_agent") not in agents
        ]
        for name in dropped:
            del tools[name]
        for agent in declared.values():
            if isinstance(agent, dict) and isinstance(agent.get("tools"), list):
                kept = [name for name in agent["tools"] if name not in dropped]
                agent["tools"][:] = kept

    # The project tools a preset imports are the operator's files: a copy keeps
    # them only when the directory is one the catalog's own systems bring with
    # them (BuilderAccess.trusted_project_tools), and then the function tools
    # they provide stay too. Anything else is dropped, or the copy could load a
    # user's Python into the server.
    project_tools = resolved["settings"].get("project_tools") if isinstance(resolved.get("settings"), dict) else None
    kept_tools_directory = _declared_tools_directory(resolved, source_dir / CONFIG_FILE)
    if kept_tools_directory not in trusted_project_tools:
        kept_tools_directory = None

    # Host processes are the operator's to run: an MCP server started from a
    # command line, or a tool package fed environment variables, stays out. A
    # plain function tool that names no tool package came from the preset's
    # project tools: without them it goes too, so the copy still constructs.
    from tools.function_tools import AVAILABLE_TOOLS, TOOL_ALIASES

    dropped: set = set()
    for name in list(tools):
        tool = tools[name]
        if not isinstance(tool, dict):
            continue
        if tool.get("server_command"):
            if not _same_mcp_declaration(tool, trusted_mcp_tools.get(name)):
                del tools[name]
                dropped.add(name)
            else:
                # The server's own MCP code, declared as the catalog declares it.
                tool.pop("env_vars", None)
            continue
        if tool.get("type") != "function":
            continue
        if "env_vars" in tool:
            del tool["env_vars"]
        if tool.get("tool_package"):
            continue
        if kept_tools_directory is not None:
            # It comes from the trusted project tools the copy keeps.
            continue
        declared_name = tool.get("name") or name
        if TOOL_ALIASES.get(declared_name, declared_name) not in AVAILABLE_TOOLS:
            del tools[name]
            dropped.add(name)
    if dropped:
        # An agent naming a tool that is gone would not load.
        for agent in declared.values():
            if not isinstance(agent, dict):
                continue
            if isinstance(agent.get("tools"), list):
                agent["tools"][:] = [name for name in agent["tools"] if name not in dropped]
            if isinstance(agent.get("auto_run_tools"), list):
                agent["auto_run_tools"][:] = [
                    step for step in agent["auto_run_tools"]
                    if not (isinstance(step, dict) and step.get("name") in dropped)
                ]

    for agent in declared.values():
        if isinstance(agent, dict) and "model" in agent:
            agent["model"] = _keep_models(agent["model"], models, fallback)

    settings = resolved.get("settings")
    if not isinstance(settings, dict):
        settings = {}
        resolved["settings"] = settings
    # What runs unjudged, which files are protected and how a system is routed
    # are the server's decisions, never a private copy's.
    for field in ("logs_directory", "action_policy"):
        settings.pop(field, None)
    if kept_tools_directory is None:
        settings.pop("project_tools", None)
    else:
        # The operator's tools, named absolutely: the copy reads them from the
        # checkout, not from beside itself (validate allows this exact directory).
        kept = dict(project_tools) if isinstance(project_tools, dict) else {}
        kept["enabled"] = True
        kept["tools_directory"] = str(kept_tools_directory)
        settings["project_tools"] = kept
    settings["allow_path_override"] = True
    settings["config_directory"] = "."
    if settings.get("default_agent") not in declared:
        settings["default_agent"] = next(iter(declared))
    resolved.pop("routing", None)
    for field in ("providers", "providers_file", "models_file"):
        resolved.pop(field, None)
    # Providers are the server's, never a copy's: the section is not written at
    # all. Every model below takes its provider from the catalog in force
    # (core.model_registry finds catalog/providers.yaml whichever directory the
    # copy lives in), so an account cannot freeze a base URL, a key or a
    # subscription window into its own config. What stays is the selection: the
    # models this server offers, narrowed by a refine the preset asked for.
    keep = set(models)
    selection: Dict[str, Any] = {"use": [name for name in (resolved.get("models") or {}) if name in keep]}
    declared_models = document.get("models")
    refine = declared_models.get("refine") if isinstance(declared_models, Mapping) else None
    if isinstance(refine, Mapping):
        kept_refine = {name: copy.deepcopy(spec) for name, spec in refine.items() if name in keep}
        if kept_refine:
            selection["refine"] = kept_refine
    resolved["models"] = selection
    if isinstance(resolved.get("tools"), dict) and not resolved["tools"]:
        del resolved["tools"]
    # A trusted MCP server runs the checkout's own module, whatever directory the
    # copy lives in: relocating its command would turn ``-m core.codeindex.mcp``
    # (or a ``--path .`` beside it) into a path of this copy, so the declaration
    # is put back exactly as the catalog has it (validate compares it verbatim).
    trusted_commands = {
        name: copy.deepcopy(tool["server_command"])
        for name, tool in (resolved.get("tools") or {}).items()
        if isinstance(tool, dict) and isinstance(tool.get("server_command"), list)
        and name in trusted_mcp_tools
    }
    relocated = relocate_config(resolved, source_dir, target_dir)
    for name, command in trusted_commands.items():
        tool = (relocated.get("tools") or {}).get(name)
        if isinstance(tool, dict):
            tool["server_command"] = command
    return relocated


# -- a system's health, for the systems page and the builder -----------------------------
def inspect_system(load: Callable[[], Any], *, requires=(), confined: bool = False) -> Dict[str, Any]:
    """Agents and health of a system; a config that does not load is reported, never raised.

    ``readiness`` is the blocking part of the report: a ``system_skills`` name
    the system does not have (core.tool_check.readiness). A draft with one is
    still created, written and checked - it just is not ready to run or to be
    activated/published, and the gates of the systems page say so.

    Loading a config replaces the process-wide project tools loader: it is
    put back afterwards.
    """
    from core.managers.project_tools_loader import get_project_loader, set_project_loader
    from core.tool_check import CONFIG, diagnose, readiness, summarize

    previous = get_project_loader()
    try:
        config = load()
        issues = diagnose(config, requires=requires, confined=confined)
    except Exception as exc:
        return {
            "loaded": False, "ready": False, "error": str(exc), "agents": [], "config": [],
            "readiness": [], "environment": [], "packages": [],
        }
    finally:
        set_project_loader(previous)
    agents = [
        {
            "key": key,
            "name": agent.name or key,
            "description": agent.description or "",
            "model": agent.primary_model,
            "tools": list(agent.tools),
            "routable": bool(agent.routable),
            "default": key == config.get_default_agent(),
        }
        for key, agent in config.config.agents.items()
    ]
    gaps = readiness(config)
    return {
        "loaded": True,
        "ready": not gaps,
        "error": "",
        "agents": agents,
        "config": [issue.text() for issue in issues if issue.kind == CONFIG],
        "readiness": [issue.text() for issue in gaps],
        "environment": summarize([issue for issue in issues if issue.kind != CONFIG]),
        "packages": packages_of(config),
    }


def packages_of(config: Any) -> List[Dict[str, Any]]:
    """The tool packages a config declares, each read without running it (core.tool_packages)."""
    from core.tool_packages import PackageError, analyze, package_dir

    found: List[Dict[str, Any]] = []
    seen: Dict[str, Dict[str, Any]] = {}
    for name, tool in (config.config.tools or {}).items():
        relative = getattr(tool, "tool_package", None)
        if not relative:
            continue
        if relative in seen:
            # Many function tools may name one package: it is listed once.
            seen[relative]["declared_tools"].append(name)
            continue
        try:
            info = analyze(package_dir(Path(config.config_path).parent, relative)).to_dict()
        except PackageError as exc:
            info = {"path": relative, "files": [], "tools": [], "requirements": [], "tests": 0, "issues": [str(exc)]}
        entry = {"tool": name, "package": relative, "declared_tools": [name], **info}
        seen[relative] = entry
        found.append(entry)
    return found


# -- the system builder's access ----------------------------------------------------------
class BuilderAccess:
    """What the system builder's tools (tools/system_builder_tools.py) may act on.

    Admins act on the shared store; other users act on their own store outside
    the workspace. It also validates private configs before any host loading.
    """

    def __init__(
        self,
        *,
        store: SystemStore,
        catalog: Any,
        base_config: Any,
        user_id: str,
        image: str,
        record: Callable[[str, str, str], None],
        changed: Callable[[], None],
        shared: bool = True,
        max_systems: Optional[int] = None,
        count_other: Optional[Callable[[], int]] = None,
        model_access: Optional[Any] = None,
    ) -> None:
        self.store = store
        self.catalog = catalog
        self.base_config = base_config
        self.user_id = user_id
        self.image = image
        self._record = record
        self._changed = changed
        self.shared = shared
        self.max_systems = max_systems
        self.count_other = count_other or (lambda: 0)
        #: The owner's credentials, model filter and spend meter (core.model_access):
        #: what evaluations run on, so they spend the owner's plan and no one else's.
        self.model_access = model_access

    def system_key(self, key: str) -> str:
        if self.shared:
            return key
        import hashlib

        owner = hashlib.sha256(self.user_id.encode()).hexdigest()[:12]
        return f"ub_{owner}_{key}"

    def counted_systems(self) -> int:
        """The owner's systems that count against their limit: a copy of a preset is not a new system."""
        return len([manifest for manifest in self.store.list() if not manifest.override_of])

    def catalog_documents(self) -> Dict[str, Dict[str, Any]]:
        """Each catalog system's config, resolved (its registry files expanded), by key."""
        cached = getattr(self, "_catalog_documents", None)
        if cached is not None:
            return cached
        from core.models.model_registry import resolve_document
        from utils.exceptions import ConfigError

        # Документ читается как «в силе» (оверлей оператора), а не сырой
        # репозиторный файл: иначе правки цепочки из Settings, лежащие
        # в ~/.grid/config, не попадали в allowed-модели каталога.
        from core import user_config

        found: Dict[str, Dict[str, Any]] = {}
        for key, path in self.catalog_systems().items():
            try:
                document = user_config.current_document(path) or {}
                if not isinstance(document, dict):
                    continue
                found[key] = resolve_document(document, path)
            except (OSError, yaml.YAMLError, ConfigError):
                continue
        self._catalog_documents = found
        return found

    def allowed_models(self) -> Dict[str, Any]:
        """Every model this server offers to accounts, by key.

        Its own config's models and the catalog's - a preset may name a model the
        base config never uses (``pipeline`` keeps ``kimi-k2.6``), and a copy of
        that preset keeps it (``privatize_document``). A model on an
        ``operator_only`` provider, or on a provider a private system does not
        receive, is not offered.
        """
        cached = getattr(self, "_allowed_models", None)
        if cached is not None:
            return cached
        from schemas import ModelConfig

        offered_providers = set(self.providers())
        found: Dict[str, Any] = {}
        for name, model in (self.base_config.config.models or {}).items():
            if model.provider in offered_providers:
                found[name] = model
        for document in self.catalog_documents().values():
            for name, entry in (document.get("models") or {}).items():
                if name in found or not isinstance(entry, dict):
                    continue
                if entry.get("provider") not in offered_providers:
                    continue
                try:
                    found[name] = ModelConfig(**entry)
                except Exception:  # an entry the catalog itself cannot load
                    continue
        # Общий реестр развертывания: модели из явного файла models_file
        # якоря (каталога или базовой системы), даже если ни одна система
        # ещё не выбрала их в свой models.use. Без явного файла не
        # добавляем ничего: автообнаружение каталога не должно расширять
        # доступ аккаунтов сверх прежнего поведения.
        anchor = self.catalog or self.base_config
        anchor_path = getattr(anchor, "config_path", None)
        if anchor_path:
            try:
                from core import user_config
                from core.models.model_registry import load_registry_entries

                raw = user_config.current_document(anchor_path)
                refs = raw.get("models_file") if isinstance(raw, dict) else None
                if isinstance(refs, str):
                    refs = [refs]
                if isinstance(refs, list):
                    base = Path(anchor_path).resolve().parent
                    paths = []
                    for ref in refs:
                        if not isinstance(ref, str) or not ref.strip():
                            continue
                        candidate = Path(ref).expanduser()
                        paths.append(candidate if candidate.is_absolute() else (base / candidate).resolve(strict=False))
                    for name, entry in load_registry_entries(paths, "models").items():
                        if name in found or entry.get("provider") not in offered_providers:
                            continue
                        try:
                            found[name] = ModelConfig(**entry)
                        except Exception:
                            continue
            except Exception as exc:  # реестр якоря недоступен — прежний набор остаётся в силе
                logger.debug("Common model registry of the anchor was not loaded: %s", exc)
        self._allowed_models = found
        return found

    def trusted_mcp_tools(self) -> Dict[str, Dict[str, Any]]:
        """The MCP tools the catalog declares and that run the server's own code.

        ``codegraph`` starts ``python -m core.codeindex.mcp`` from the checkout:
        the operator's code, not a file of a preset, so a private copy keeps the
        declaration unchanged. An MCP server a preset starts from its own
        directory (``python server.py``) belongs to the operator's host and goes.
        """
        trusted: Dict[str, Dict[str, Any]] = {}
        for document in self.catalog_documents().values():
            for name, tool in (document.get("tools") or {}).items():
                if not isinstance(tool, dict) or tool.get("type") != "mcp":
                    continue
                if not _runs_checkout_module(tool.get("server_command")):
                    continue
                trusted.setdefault(name, copy.deepcopy(tool))
        return trusted

    def trusted_project_tools(self) -> Dict[str, Path]:
        """The project tools directories the catalog's systems bring with them, by system key.

        These are the operator's own files: the catalog names them and they live
        in the checkout (next to it, for a catalog kept elsewhere). A private
        copy may keep using them - that is how a customized preset keeps its
        ``bash_tool``, ``file_read`` and the rest - and nothing else, or an
        account could load its own Python into the server.
        """
        if self.catalog is None:
            return {}
        roots = [_repository_root()]
        catalog_config = getattr(self.catalog, "config_path", None)
        if catalog_config:
            roots.append(Path(catalog_config).resolve().parent)
        found: Dict[str, Path] = {}
        for key, path in self.catalog_systems().items():
            try:
                document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(document, dict):
                continue
            directory = _declared_tools_directory(document, path)
            if directory is None or not directory.is_dir():
                continue
            if not any(directory == root or root in directory.parents for root in roots):
                continue
            found[key] = directory
        return found

    def _validate_project_tools(self, settings: Any, key: str) -> None:
        """Private systems may only import the project tools the catalog ships with."""
        tools = settings.project_tools
        if tools is None or not tools.enabled:
            return
        directory = Path(tools.tools_directory or "./tools")
        if not directory.is_absolute():
            directory = self.store.directory(key) / directory
        try:
            resolved = directory.resolve()
        except OSError:
            resolved = directory
        if resolved not in set(self.trusted_project_tools().values()):
            raise StoreError(
                "Private systems use the shared project tools of the server's systems, unchanged, "
                "or bring Python as a tool package inside their own directory."
            )

    def copy_into_store(
        self,
        source_key: str,
        key: Optional[str] = None,
        name: Optional[str] = None,
        *,
        override: bool = False,
        agents: Optional[List[str]] = None,
        publish: bool = False,
        source_store: Optional[SystemStore] = None,
        document: Optional[Dict[str, Any]] = None,
    ) -> "SystemManifest":
        """Copy a catalog system (or one of the owner's) into this store as a draft.

        A private store's copy is made standalone (:func:`privatize_document`):
        it keeps the models this server offers to accounts, the providers read
        from the server's config, its agents and its skills, and loses what
        belongs to the operator. With *override* the copy keeps the original's
        key and records ``override_of``, so this account's space uses it in
        place of the preset it was made from.

        With *publish* the copy is active at once (a preset's own version is
        meant to keep standing in for the preset, not to wait as a draft).

        *source_store* is another store holding the original - a library system
        of the shared store, copied into an account's own; by default the source
        is a catalog system or one of this store's own.

        *document* is an edited original to copy instead of the file on disk -
        what the settings drawer sends when an account changes its own version
        of a preset (:meth:`save_version`).
        """
        check_key(source_key)
        catalog = self.catalog_systems()
        source_path = catalog.get(source_key)
        source_manifest: Optional[SystemManifest] = None
        source_system = None
        if source_path is None:
            source_owner = self.store
            try:
                source_manifest = source_owner.get(source_key)
            except StoreError:
                if (
                    source_store is None
                    or source_store is self.store
                    or not source_store.exists(source_key)
                ):
                    raise StoreError(f"No catalog system or system of your own named '{source_key}'.") from None
                source_owner = source_store
                source_manifest = source_store.get(source_key)
            source_path = source_owner.config_path(source_key)
        else:
            source_system = self.catalog.config.routing.systems[source_key]
            if source_system.admins_only and not self.shared:
                raise StoreError(f"'{source_key}' is not offered to accounts.")
        if override and key not in (None, source_key):
            raise StoreError("Your own version of a preset keeps the preset's key.")
        target = source_key if override else check_key(key or source_key)
        if target in catalog and not override:
            raise StoreError(f"'{target}' is a preset's key; use it to make the preset your own, or pick another key.")
        if self.store.exists(target):
            raise StoreError(f"A system '{target}' already exists in this store.")
        if not override and self.max_systems is not None and self.counted_systems() + self.count_other() >= self.max_systems:
            raise StoreError(f"At most {self.max_systems} systems of your own are allowed.")

        directory = self.store.directory(target)
        document = (
            copy.deepcopy(document)
            if document is not None
            else yaml.safe_load(source_path.read_text(encoding="utf-8")) or {}
        )
        if self.shared:
            # An admin's copy stays an operator's config: the registry files it
            # names are moved, not inlined.
            text_document = relocate_config(copy.deepcopy(document), source_path.parent, directory)
        else:
            text_document = privatize_document(
                document, self.base_config, source_path.parent, directory,
                providers=self.providers(), agents=agents,
                trusted_project_tools=set(self.trusted_project_tools().values()),
                allowed_models=self.allowed_models(),
                trusted_mcp_tools=self.trusted_mcp_tools(),
            )
        text = yaml.safe_dump(text_document, allow_unicode=True, sort_keys=False)
        self.validate(text, target)
        if source_manifest is not None:
            description, requires = source_manifest.description, list(source_manifest.requires)
            default_name = source_manifest.name
        else:
            description = source_system.description
            requires = list(source_system.requires)
            default_name = _title(source_key)
        created = self.store.create(
            SystemManifest(
                key=target,
                name=name or default_name,
                description=description,
                requires=requires,
                origin=SystemOrigin(
                    kind="admin" if self.shared else "user",
                    user_id=self.user_id,
                    username=self.user_id,
                    source=source_key,
                ),
                override_of=source_key if override else "",
            ),
            text,
            skills_from=source_path.parent / SKILLS_DIR,
        )
        try:
            tools = source_path.parent / "tools"
            if tools.is_dir() and not (directory / "tools").exists():
                shutil.copytree(tools, directory / "tools", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        except BaseException:
            self.store.delete(target)
            raise
        if publish and created.status != "published":
            try:
                created = self.store.set_status(target, "published")
            except BaseException:
                self.store.delete(target)
                raise
        return created

    def privatize_text(self, source_key: str) -> str:
        """A catalog system's config, written as this account's own copy would hold it.

        What ``/systems`` shows on the Edit tab before a copy exists: the preset's
        agents, its models (all the server offers), its tools and skills, with
        the operator's registry files, policy and host commands left out - the
        same document :meth:`copy_into_store` would write.
        """
        source_path = self.catalog_systems().get(source_key)
        if source_path is None:
            raise StoreError(f"No catalog system named '{source_key}'.")
        system = self.catalog.config.routing.systems[source_key]
        if system.admins_only and not self.shared:
            raise StoreError(f"'{source_key}' is not offered to accounts.")
        document = yaml.safe_load(source_path.read_text(encoding="utf-8")) or {}
        target = self.store.directory(source_key)
        text_document = privatize_document(
            document, self.base_config, source_path.parent, target,
            providers=self.providers(),
            trusted_project_tools=set(self.trusted_project_tools().values()),
            allowed_models=self.allowed_models(),
            trusted_mcp_tools=self.trusted_mcp_tools(),
        )
        text = yaml.safe_dump(text_document, allow_unicode=True, sort_keys=False)
        self.validate(text, source_key)
        return text

    def save_version(
        self, source_key: str, document: Dict[str, Any], *, name: Optional[str] = None, publish: bool = True,
        expected_config_text: Optional[str] = None,
    ) -> "SystemManifest":
        """Save the owner's own version of a catalog preset from an edited document.

        The document is the preset's own - what the settings drawer shows and
        the account changed (agents, tools, prompts, ``models.use``). It is made
        standalone for the private store exactly as :meth:`copy_into_store`
        does (:func:`privatize_document`), so the account's space routes with it
        in place of the preset; nothing of the operator's reaches the copy.
        A version that already exists is rewritten in place; the first save
        creates it with ``override_of``. The caller refreshes its own space.

        С *expected_config_text* перезапись существующей копии — CAS штатного
        хранилища по её текущему тексту; создание первой копии им не задаётся.
        """
        source_path = self.catalog_systems().get(source_key)
        if source_path is None:
            raise StoreError(f"No catalog system named '{source_key}'.")
        system = self.catalog.config.routing.systems[source_key]
        if system.admins_only and not self.shared:
            raise StoreError(f"'{source_key}' is not offered to accounts.")
        if self.shared:
            directory = self.store.directory(source_key)
            text_document = relocate_config(copy.deepcopy(document), source_path.parent, directory)
            text = yaml.safe_dump(text_document, allow_unicode=True, sort_keys=False)
            self.validate(text, source_key)
            if self.store.exists(source_key):
                self.store.write_config(source_key, text, expected=expected_config_text)
                if publish:
                    self.store.set_status(source_key, "published")
                return self.store.get(source_key)
            return self.copy_into_store(source_key, source_key, name=name, override=True, publish=publish,
                                        document=document)
        if self.store.exists(source_key):
            manifest = self.store.get(source_key)
            if not manifest.override_of:
                raise StoreError(
                    f"A system of your own is called '{source_key}'; it is not a copy of the preset."
                )
            text_document = privatize_document(
                document, self.base_config, source_path.parent, self.store.directory(source_key),
                providers=self.providers(),
                trusted_project_tools=set(self.trusted_project_tools().values()),
                allowed_models=self.allowed_models(),
                trusted_mcp_tools=self.trusted_mcp_tools(),
            )
            text = yaml.safe_dump(text_document, allow_unicode=True, sort_keys=False)
            self.validate(text, source_key)
            self.store.write_config(source_key, text, expected=expected_config_text)
            if publish:
                self.store.set_status(source_key, "published")
            return self.store.get(source_key)
        return self.copy_into_store(source_key, source_key, name=name, override=True, publish=publish,
                                    document=document)

    def examples(self) -> Dict[str, Path]:
        found = {}
        for key, path in self.catalog_systems().items():
            if self.catalog.config.routing.systems[key].admins_only:
                continue
            document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if "builder_create" not in (document.get("tools") or {}):
                found[key] = path
        return found

    def providers(self) -> Dict[str, Any]:
        from core.models.model_registry import resolve_document
        from core import user_config

        # The config in force, not the checkout's default (core.user_config).
        document = yaml.safe_load(user_config.current_text(self.base_config.config_path)) or {}
        document = resolve_document(document, self.base_config.config_path)
        # A provider that serves the server's own calls is never a private
        # system's to copy: neither its key nor its name is offered.
        offered = {
            name: provider
            for name, provider in (document.get("providers") or {}).items()
            if not (isinstance(provider, dict) and provider.get("operator_only"))
        }
        return self.redact_providers(offered)

    def operator_only_providers(self) -> set:
        """Провайдеры с флагом ``operator_only`` в якорном документе и его реестре.

        Это реальное право доступа (не ``providers.use`` корня): модели таких
        провайдеров не предлагаются аккаунтам даже из живой цепочки агента.
        """
        names: set = set()
        try:
            from core import user_config
            from core.models.model_registry import load_registry_entries

            anchor_path = self.base_config.config_path
            document = user_config.current_document(anchor_path) or {}
            if not isinstance(document, dict):
                return names
            sections: List[Any] = []
            inline = document.get("providers")
            if isinstance(inline, Mapping):
                sections.append(inline)
            refs = document.get("providers_file")
            ref_list = refs if isinstance(refs, (list, tuple)) else [refs] if refs else []
            for ref in ref_list:
                candidate = Path(str(ref))
                if not candidate.is_absolute():
                    candidate = Path(anchor_path).parent / candidate
                if user_config.readable(candidate):
                    sections.append(load_registry_entries([candidate], "providers"))
            for section in sections:
                for name, spec in section.items():
                    if isinstance(spec, Mapping) and spec.get("operator_only"):
                        names.add(str(name))
        except Exception:
            return names
        return names

    @staticmethod
    def redact_providers(providers: Dict[str, Any]) -> Dict[str, Any]:
        import copy

        providers = copy.deepcopy(providers)
        for name, provider in providers.items():
            if name == "refine" and isinstance(provider, dict):
                providers[name] = BuilderAccess.redact_providers(provider)
                continue
            if not isinstance(provider, dict):
                continue
            if provider.get("api_key"):
                provider["api_key"] = "<hidden: use api_key_env>"
            entries = provider.get("api_keys")
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict) and entry.get("api_key"):
                        entry["api_key"] = "<hidden: use api_key_env>"
            for name in provider.get("default_headers", {}):
                if name.lower() in {"authorization", "x-api-key", "api-key", "cookie"}:
                    provider["default_headers"][name] = "<hidden>"
        return providers

    def _resolve_against_server(self, document: Mapping[str, Any]) -> Dict[str, Any]:
        """A private config with the server's providers and models filled in.

        A copy names no provider and no registry file: it selects models, and
        each one takes its provider, base URL, keys and subscription from what
        this server offers (``providers`` and ``allowed_models``). Resolving it
        here rather than from a ``catalog/`` beside the copy keeps validation
        independent of whatever happens to sit on the machine, and keeps the
        server's own catalog the one authority.
        """
        from core.models.model_registry import _resolve_section
        from utils.exceptions import ConfigError

        resolved = copy.deepcopy(dict(document))
        offered_providers = self.providers()
        offered_models = self.allowed_models()
        section = document.get("models")
        # The deployment path's own resolver, against what this server offers:
        # '*'/'all', refine-only pulls and partial inline specs mean the same
        # here as in a catalog file, and a malformed 'use' is refused here
        # instead of iterating its characters. validate() above still holds
        # every resolved name/provider/price to the offered entry.
        registry = {key: model.model_dump(exclude_none=True) for key, model in offered_models.items()}
        try:
            selected = _resolve_section("models", section or {}, registry, has_explicit_file=False)
        except ConfigError as exc:
            raise StoreError(
                f"{exc} A key that is not a model this server offers to accounts "
                "cannot be selected; pick one from builder_catalog."
            ) from exc
        resolved["providers"] = copy.deepcopy(offered_providers)
        resolved["models"] = selected
        return resolved

    def validate(self, text: str, key: str) -> None:
        """Private systems cannot import uploaded Python into the server or redirect its credentials."""
        from schemas import GridConfig

        document = yaml.safe_load(text) or {}
        if not isinstance(document, dict):
            raise StoreError("A config is a YAML mapping.")
        if self.shared:
            from core.models.model_registry import resolve_document

            try:
                GridConfig(**resolve_document(document, self.store.config_path(key)))
            except Exception as exc:  # ConfigError, or a schema error below it
                raise StoreError(str(exc)) from exc
            return
        # Providers are the server's, never a system's: a copy names no provider,
        # no provider file and no model file, only the models it selects. Its
        # models resolve against the catalog in force, so a base URL, a key or a
        # subscription window cannot travel with a system.
        for field in ("providers", "providers_file", "models_file"):
            if document.get(field) is not None:
                raise StoreError(
                    f"Providers are the server's: a private system keeps no '{field}' section. "
                    "Select models with 'models: {use: [...]}'."
                )
        try:
            config = GridConfig(**self._resolve_against_server(document))
        except StoreError:
            raise
        except Exception as exc:  # ConfigError, or a schema error below it
            raise StoreError(str(exc)) from exc
        settings = config.settings
        self._validate_project_tools(settings, key)
        if not settings.allow_path_override or settings.config_directory != "." or settings.logs_directory is not None:
            raise StoreError("Private systems keep allow_path_override: true, config_directory: . and the server's logs.")
        policy = settings.action_policy
        if policy.policy_file or policy.system or policy.system_file or document.get("routing"):
            raise StoreError("Private systems inherit the server's policy and routing; do not reference other config files.")
        # What tools may do unjudged, and what is protected, is the operator's to say.
        if policy.model_fields_set & _OPERATOR_POLICY_FIELDS:
            raise StoreError("Private systems inherit the server's policy filters, protected paths and tool effects.")
        allowed_providers = self.providers()
        offered_models = self.allowed_models()
        for name, model in config.models.items():
            trusted = offered_models.get(name) or self.base_config.config.models.get(name)
            if trusted is None or (model.name, model.provider) != (trusted.name, trusted.provider):
                raise StoreError("Private systems use model keys and model names from builder_catalog.")
            server_provider = self.base_config.config.providers.get(trusted.provider)
            if server_provider is not None and getattr(server_provider, "operator_only", False):
                raise StoreError(
                    f"The provider '{trusted.provider}' serves the server's own calls only; "
                    "pick a model from another provider."
                )
            if model.price != trusted.price:
                # A price here would decide what the owner's calls cost the operator.
                raise StoreError("Private systems use the model prices of the server; do not set price.")
            if trusted.provider not in allowed_providers:
                raise StoreError("Private systems use the models and providers of the server, as builder_catalog lists them.")
        for agent in config.agents.values():
            for skill in agent.system_skills or []:
                if "/" in skill or "\\" in skill or skill in {".", ".."}:
                    raise StoreError("A system skill is a name inside the system's skills/ directory.")
        root = self.store.directory(key).resolve()
        trusted_mcp = self.trusted_mcp_tools()
        for name, tool in config.tools.items():
            if tool.type not in ("mcp", "function"):
                continue
            if tool.type == "function" and not tool.tool_package:
                continue
            if tool.server_command:
                # Only the server's own MCP code, exactly as the catalog declares it.
                declared = tool.model_dump(exclude_none=True)
                if tool.type != "mcp" or not _same_mcp_declaration(declared, trusted_mcp.get(name)):
                    raise StoreError(
                        "Private systems run MCP servers from tool packages, or the server's own "
                        "(builder_catalog lists them); a command of your own would run on the operator's host."
                    )
                continue
            if not tool.tool_package or (tool.type == "function" and tool.env_vars):
                raise StoreError(
                    "Private MCP tools use tool_package, with no server_command; "
                    "private function tools with a tool_package have no server_command or env_vars."
                )
            package = (root / tool.tool_package).resolve()
            if root not in package.parents:
                raise StoreError("A tool package stays inside the private system's directory.")

    def load(
        self, key: str, working_directory: Optional[str] = None, *, model_profiles: Optional[Any] = None
    ) -> Any:
        from core.config import Config

        self.validate(self.store.config_text(key), key)
        config = Config(str(self.store.config_path(key)), working_directory, model_profiles=model_profiles)
        if not self.shared:
            # Secrets stay in the trusted config, never in the user's files.
            config.config.providers = {name: self.base_config.config.providers[name].model_copy(deep=True)
                                       for name in config.config.providers}
        return config

    def catalog_systems(self) -> Dict[str, Path]:
        """The catalog's systems by key, with their config files."""
        if self.catalog is None:
            return {}
        base = Path(self.catalog.config_path).resolve().parent
        found = {}
        for key, system in self.catalog.config.routing.systems.items():
            path = Path(system.config)
            found[key] = (path if path.is_absolute() else base / path).resolve()
        return found

    def done(self, key: str, event: str, note: str = "") -> None:
        """Record what the builder did to *key* and let every space pick it up."""
        try:
            self._record(key, event, note)
        finally:
            self._changed()
