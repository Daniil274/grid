"""The configuration drawer for an account that is not an admin.

The server's config files (the routing catalog, the global model and provider
registries, the systems the operator ships) are the operator's: an account must
not change them, and must not read the operator's own text either. But the
settings drawer is exactly the right place for an account to change *its* copy
of a system - its agents, their models, the tools they may use, their prompts -
and the chat then runs that copy in place of the preset
(core.system_store.BuilderAccess.copy_into_store, ``override_of``).

So the drawer for such an account shows the presets it is offered and the
systems it built itself, and reads them:

* a preset it has not changed yet: the preset's own document, which is the
  structure the forms are drawn from (``models.use``, ``agents``, ``tools``,
  ``prompt_templates``, ``settings``) - never the standalone rewrite the private
  store holds;
* a preset it has changed: its own edited document, kept in
  ``users/<id>/preset_configs/<key>.yaml`` (beside the private systems, under
  the account's own directory; nothing of the operator's file paths is shown);
* a system it built with the builder: the private config itself.

Saving validates the document against the schema (the preset's own relative
references resolve, so the model and provider registries are exactly the ones
the preset uses), refuses the operator's fields - ``providers_file``,
``models_file``, inline provider definitions, ``routing``, the action policy,
logging, isolation, the project tools and MCP commands - and then writes both
layers: the edited document (so the next visit shows the account's edit) and the
standalone private copy the space routes with. Only this account's space is
refreshed; no other user and no global config changes.

``Reset to default`` throws both away: the preset applies again.
"""

from __future__ import annotations

import copy
import hashlib
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from core import user_config
from core.system_store import BuilderAccess, StoreError, SystemManifest
from web_chat.schemas import config_schema

logger = logging.getLogger("grid.web_chat.user_settings")

#: The account's edited documents of presets, under its own directory.
PRESET_DIR = "preset_configs"

#: Settings a system's owner may not change: they are the operator's, or they
#: would move the account's agents out of the space the server confines them to.
OPERATOR_SETTINGS = (
    "action_policy",
    "logs_directory",
    "project_tools",
    "config_directory",
    "allow_path_override",
    "working_directory",
    "proxy",
)

#: Fields of a preset's document that only the operator may change.
OPERATOR_SECTIONS = ("providers_file", "models_file", "routing", "isolation")


class UserSettingsError(ValueError):
    """An edit an account may not make, or one that does not validate."""


def _title(key: str) -> str:
    return key.replace("_", " ").replace("-", " ").strip().title() or key


# -- the files an account may open ------------------------------------------------
def _preset(deployment: Any, key: str) -> Optional[Any]:
    """The catalog system *key*, when the account is offered it."""
    catalog = deployment.catalog
    if catalog is None:
        return None
    system = catalog.config.routing.systems.get(key)
    if system is None or system.admins_only:
        return None
    return system


def preset_path(deployment: Any, key: str) -> Path:
    return Path(deployment.system_config_path(key))


def files(deployment: Any, space: Any) -> List[Dict[str, Any]]:
    """The presets this account is offered, then the systems it built itself."""
    found: List[Dict[str, Any]] = []
    catalog = getattr(deployment, "catalog", None)
    for key, system in (catalog.config.routing.systems.items() if catalog is not None else []):
        if system.admins_only:
            continue
        found.append({"key": key, "name": _title(key), "kind": "system", "path": ""})
    store = getattr(space, "built_systems", None)
    listed = {entry["key"] for entry in found}
    if store is not None:
        for manifest in store.list():
            # A copy of a preset is that preset's entry above, not a second one.
            if manifest.override_of or manifest.status == "archived" or manifest.key in listed:
                continue
            found.append({"key": manifest.key, "name": manifest.name, "kind": "system", "path": ""})
    return found


def overlay_path(space: Any, key: str) -> Optional[Path]:
    """Where this account's edited document of the preset *key* lives."""
    layout = getattr(space, "layout", None)
    if layout is None:
        return None
    return Path(layout.user_systems).parent / PRESET_DIR / f"{key}.yaml"


def _copy_of(space: Any, key: str) -> Optional[SystemManifest]:
    store = getattr(space, "built_systems", None)
    if store is None:
        return None
    try:
        manifest = store.get(key)
    except StoreError:
        return None
    return manifest if manifest.override_of else None


def _read_overlay(space: Any, key: str) -> Optional[str]:
    path = overlay_path(space, key)
    if path is None or not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        logger.warning("The edited document of %s cannot be read", key, exc_info=True)
        return None


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


# Особое значение аргумента CAS: проверку неизменности не делать.
_CAS_UNSET = object()


def _write_if_unchanged(path: Path, text: str, before: Optional[str]) -> None:
    """Заменить overlay только если он остался тем, что читался при загрузке.

    Overlay лежит вне слоя user_config, поэтому штатный CAS здесь — проверка
    неизменности перед той же атомарной заменой файла; исполняемая копия в
    хранилище при этом пишется через user_config.write_text с expected.
    """
    from web_chat.deployment import ModelChainConflict

    current = path.read_text(encoding="utf-8") if path.exists() else None
    if current != before:
        raise ModelChainConflict("Configuration changed since it was loaded; reload before saving.")
    _write(path, text)


def forget(space: Any, key: str) -> bool:
    """Throw this account's edited document of *key* away. True when one existed."""
    path = overlay_path(space, key)
    if path is None or not path.exists():
        return False
    path.unlink()
    return True


def text_in_force(deployment: Any, space: Any, key: str) -> str:
    """The document the drawer shows for *key*: the account's edit, else the original."""
    overlay = _read_overlay(space, key)
    if overlay is not None:
        return overlay
    if _preset(deployment, key) is not None:
        copy_manifest = _copy_of(space, key)
        if copy_manifest is not None:
            # An old version made before the edited document was kept: the
            # standalone copy is all there is, and it stays editable.
            return space.built_systems.config_text(key)
        return user_config.current_text(preset_path(deployment, key))
    store = getattr(space, "built_systems", None)
    if store is not None and store.exists(key):
        return store.config_text(key)
    raise KeyError(f"No config file '{key}'")


# -- the drawer's payload ---------------------------------------------------------
def _access(space: Any) -> BuilderAccess:
    builder = getattr(space, "_builder_access", None)
    access = builder() if builder is not None else None
    if access is None:
        raise UserSettingsError("Your own systems need a server with accounts.")
    return access


def payload(deployment: Any, space: Any, target: Optional[str] = None) -> Dict[str, Any]:
    """One system as the drawer edits it, and the others it may open."""
    entries = files(deployment, space)
    if not entries:
        raise KeyError("This server offers no system to configure")
    chosen = next((entry for entry in entries if entry["key"] == target), None) if target else entries[0]
    if chosen is None:
        raise KeyError(f"No config file '{target}'")
    key = chosen["key"]
    text = text_in_force(deployment, space, key)
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict):
        raise UserSettingsError("A config is a YAML mapping.")
    access = _access(space)
    offered = access.allowed_models()
    registry_models = {
        name: model.model_dump(exclude_none=True) for name, model in offered.items()
    }
    # Список для редактора — общий каталог аккаунта, а не models.use пресета:
    # ключи инлайн-секции добавляются только как уже определённые в документе.
    model_keys = sorted(
        set(registry_models)
        | {name for name in (raw.get("models") or {}) if name not in {"use", "refine"} and isinstance(name, str)}
    )
    customized = _read_overlay(space, key) is not None or _copy_of(space, key) is not None
    return {
        "target": key,
        "kind": "system",
        "is_admin": False,
        "files": entries,
        "config": raw,
        "model_catalog": registry_models,
        "registry_models": registry_models,
        "provider_catalog": access.providers(),
        "revision": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "raw_yaml": text,
        "schema": config_schema(),
        "customized": customized,
        "reset": customized,
        "meta": {
            "config_path": f"{PRESET_DIR}/{key}.yaml",
            "workspace_path": str(getattr(space, "workspace_path", "") or ""),
            "isolation_enabled": bool(getattr(space, "require_isolation", False)),
            "container_id": getattr(space, "container_id", None),
            "agent_options": [],
            "systems": [],
            "model_keys": model_keys,
            "tool_keys": sorted((raw.get("tools") or {}).keys()),
            "prompt_keys": sorted((raw.get("prompt_templates") or {}).keys()),
        },
    }


# -- saving -----------------------------------------------------------------------
def _dedupe_models(document: Dict[str, Any]) -> bool:
    """The same model twice in a fallback chain is meaningless, and the schema refuses it."""
    changed = False
    agents = document.get("agents")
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


def _check_preset_edit(original: Dict[str, Any], edited: Dict[str, Any]) -> None:
    """An account changes what runs for it, never what the operator owns."""
    for field in OPERATOR_SECTIONS:
        if original.get(field) != edited.get(field):
            raise UserSettingsError(f"'{field}' is the server's setting; it cannot be changed here.")
    if (original.get("providers") or {}) != (edited.get("providers") or {}):
        raise UserSettingsError("Providers are the server's; this system selects among them.")
    before = original.get("models") or {}
    after = edited.get("models") or {}
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise UserSettingsError("'models' must be a mapping")
    definitions = lambda section: {key: value for key, value in section.items() if key not in {"use", "refine"}}
    if definitions(before) != definitions(after):
        raise UserSettingsError("Models are defined by the server; a system only selects among them.")
    original_settings = original.get("settings") or {}
    edited_settings = edited.get("settings") or {}
    for field in OPERATOR_SETTINGS:
        if original_settings.get(field) != edited_settings.get(field):
            raise UserSettingsError(f"'settings.{field}' is the server's; it cannot be changed here.")
    original_tools = original.get("tools") or {}
    for name, tool in (edited.get("tools") or {}).items():
        declared = original_tools.get(name) or {}
        if isinstance(tool, dict) and tool.get("server_command") != (
            declared.get("server_command") if isinstance(declared, dict) else None
        ):
            raise UserSettingsError(
                "An MCP server runs on the server's host: a system cannot add or change one."
            )


def _validate_preset(document: Dict[str, Any], path: Path) -> None:
    """The edited document must load exactly as the preset's own does."""
    from core.model_registry import resolve_document
    from schemas import GridConfig

    try:
        GridConfig(**resolve_document(copy.deepcopy(document), path))
    except Exception as exc:  # ConfigError, or a schema error below it
        raise UserSettingsError(str(exc)) from None


def _save_preset(
    deployment: Any,
    space: Any,
    key: str,
    text: str,
    document: Dict[str, Any],
    *,
    expected_config_text: Optional[str] = None,
    cas_overlay_before: Any = _CAS_UNSET,
) -> SystemManifest:
    access = _access(space)
    try:
        original = yaml.safe_load(user_config.current_text(preset_path(deployment, key))) or {}
    except OSError as exc:
        raise UserSettingsError(str(exc)) from None
    if not isinstance(original, dict):
        raise UserSettingsError("The preset's own config is not a mapping.")
    _check_preset_edit(original, document)
    _validate_preset(document, preset_path(deployment, key))
    try:
        manifest = access.save_version(key, document, publish=True, expected_config_text=expected_config_text)
    except (StoreError, ValueError) as exc:
        raise UserSettingsError(str(exc)) from None
    path = overlay_path(space, key)
    if path is not None:
        if cas_overlay_before is _CAS_UNSET:
            _write(path, text)
        else:
            _write_if_unchanged(path, text, cas_overlay_before)
    return manifest


def _save_built(space: Any, key: str, text: str, *, expected: Optional[str] = None) -> None:
    store = getattr(space, "built_systems", None)
    if store is None or not store.exists(key) or store.get(key).override_of:
        raise KeyError(f"No config file '{key}'")
    access = _access(space)
    try:
        access.validate(text, key)
        store.write_config(key, text, expected=expected)
    except (StoreError, ValueError) as exc:
        raise UserSettingsError(str(exc)) from None


def save(
    deployment: Any,
    space: Any,
    target: Optional[str],
    *,
    config: Optional[Dict[str, Any]] = None,
    yaml_content: Optional[str] = None,
    revision: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate what the drawer sent and save it as this account's own version."""
    entries = files(deployment, space)
    chosen = next((entry for entry in entries if entry["key"] == target), None) if target else None
    if chosen is None and target is None and entries:
        chosen = entries[0]
    if chosen is None:
        raise KeyError(f"No config file '{target}'")
    key = chosen["key"]
    current = text_in_force(deployment, space, key)
    if revision and revision != hashlib.sha256(current.encode("utf-8")).hexdigest():
        raise UserSettingsError("Configuration changed since it was loaded; reload before saving.")
    from web_chat.deployment import merge_yaml

    if yaml_content is not None:
        document = yaml.safe_load(yaml_content) or {}
        if not isinstance(document, dict):
            raise UserSettingsError("A config is a YAML mapping.")
        text = yaml_content
        if _dedupe_models(document):
            # Keep the file's comments while dropping a repeated fallback key.
            text = merge_yaml(text, {"agents": document["agents"]})
    else:
        payload_document = copy.deepcopy(config or {})
        _dedupe_models(payload_document)
        text = merge_yaml(current, payload_document)
        document = yaml.safe_load(text) or {}
        if not isinstance(document, dict):
            raise UserSettingsError("A config is a YAML mapping.")
    if _preset(deployment, key) is not None:
        _save_preset(deployment, space, key, text, document)
    else:
        _save_built(space, key, text)
    space.refresh_extras()
    access = _access(space)
    access.done(key, "edited", "in settings")
    return payload(deployment, space, key)


def model_chain(deployment: Any, space: Any, target: Optional[str], agent_key: str) -> Dict[str, Any]:
    """Каталог аккаунта (общий реестр, не models.use пресета) и цепочка агента."""
    from web_chat.deployment import document_model_chain

    entries = files(deployment, space)
    if not entries:
        raise KeyError("This server offers no system to configure")
    chosen = next((entry for entry in entries if entry["key"] == target), None) if target else entries[0]
    if chosen is None:
        raise KeyError(f"No config file '{target}'")
    key = chosen["key"]
    current = text_in_force(deployment, space, key)
    document = yaml.safe_load(current) or {}
    if not isinstance(document, dict):
        raise UserSettingsError("A config is a YAML mapping.")
    access = _access(space)
    return {
        "target": key,
        "agent_key": agent_key,
        "model_keys": document_model_chain(document, agent_key),
        "catalog": {
            name: model.model_dump(exclude_none=True) for name, model in access.allowed_models().items()
        },
        "revision": hashlib.sha256(current.encode("utf-8")).hexdigest(),
    }


def save_model_chain(
    deployment: Any,
    space: Any,
    target: Optional[str],
    agent_key: str,
    model_keys: Any,
    *,
    revision: str,
) -> Dict[str, Any]:
    """Узкая запись цепочки агента аккаунта с проверкой ревизии и CAS.

    Меняется только поле model выбранного агента; недостающие ключи общего
    каталога сервер технически добавляет в models.use в той же записи.
    Модели, провайдер которых аккаунту не предлагается (включая
    operator-only провайдеры), отклоняются до любой записи.
    """
    from core.model_registry import ensure_model_keys_resolvable
    from web_chat.deployment import (
        ModelChainConflict,
        document_model_chain,
        inline_model_keys,
        merge_yaml,
        normalize_model_chain,
    )

    current = model_chain(deployment, space, target, agent_key)  # ключи и агент существуют
    if revision != current["revision"]:
        raise ModelChainConflict("Configuration changed since it was loaded; reload before saving.")
    key = current["target"]
    text_in_force_now = text_in_force(deployment, space, key)
    document = yaml.safe_load(text_in_force_now) or {}
    if not isinstance(document, dict):
        raise UserSettingsError("A config is a YAML mapping.")
    document_model_chain(document, agent_key)
    chain = normalize_model_chain(model_keys)
    access = _access(space)
    offered_models = access.allowed_models()
    offered_providers = set(access.providers())
    inline = inline_model_keys(document)
    section = document.get("models") if isinstance(document.get("models"), dict) else {}
    for model_key in chain:
        if model_key in inline:
            spec = section.get(model_key)
            provider = spec.get("provider") if isinstance(spec, dict) else None
            if provider is None and model_key in offered_models:
                provider = offered_models[model_key].provider
            if provider not in offered_providers:
                raise UserSettingsError(f"Model '{model_key}' is not offered to your account.")
        elif model_key not in offered_models:
            raise UserSettingsError(f"Unknown model '{model_key}' for this server.")
        elif offered_models[model_key].provider not in offered_providers:
            raise UserSettingsError(f"Model '{model_key}' is not offered to your account.")
    prospective = copy.deepcopy(document)
    prospective["agents"][agent_key]["model"] = chain[0] if len(chain) == 1 else chain
    ensure_model_keys_resolvable(
        prospective, chain, registry_keys=set(offered_models) | inline
    )
    text = merge_yaml(text_in_force_now, prospective)
    try:
        if _preset(deployment, key) is not None:
            store = getattr(space, "built_systems", None)
            standalone_expected = None
            if store is not None and _copy_of(space, key) is not None:
                try:
                    standalone_expected = store.config_text(key)
                except OSError:
                    standalone_expected = None
            _save_preset(
                deployment,
                space,
                key,
                text,
                prospective,
                expected_config_text=standalone_expected,
                cas_overlay_before=_read_overlay(space, key),
            )
        else:
            _save_built(space, key, text, expected=text_in_force_now)
    except RuntimeError as exc:
        raise ModelChainConflict(str(exc)) from exc
    space.refresh_extras()
    access.done(key, "edited", "model chain in settings")
    return model_chain(deployment, space, key, agent_key)


def reset(deployment: Any, space: Any, target: Optional[str]) -> Dict[str, Any]:
    """Throw this account's version of a preset away; the preset applies again."""
    if not target:
        raise KeyError("No config file named")
    if _preset(deployment, target) is None:
        raise UserSettingsError("Only your own version of a preset can be reset.")
    removed = forget(space, target)
    store = getattr(space, "built_systems", None)
    if store is not None:
        manifest = _copy_of(space, target)
        if manifest is not None:
            store.set_status(manifest.key, "draft")
            store.delete(manifest.key)
            removed = True
    if not removed:
        raise KeyError(f"No version of '{target}' to reset")
    space.refresh_extras()
    access = _access(space)
    access.done(target, "reset", "back to the preset")
    return payload(deployment, space, target)
