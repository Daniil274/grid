"""Административные типы моделей, профили и персональные источники.

Здесь живёт вся логика, не зависящая от HTTP: хранение вне workspace
агентов, валидация, безопасная санитизация персональных провайдеров/моделей
и разрешение цепочек при сборке агентов и динамическом ``orchestrate``.

Хранилище — два JSON-документа без секретов:

* общий (админский) — в каталоге пользовательской конфигурации
  (``core.user_config.user_config_dir()/model_profiles.json``);
* персональный — рядом со служебными файлами пространства пользователя,
  но никогда внутри workspace агентов.

Форма профиля: ``{"name": str, "providers": [provider_id],
"types": {type_id: [model_key, ...]}}``. Профиль ``custom`` (и любая
отсутствующая привязка типа) наследует текущие цепочки конфига.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from core import user_config
from schemas import ModelConfig, ProviderConfig

logger = logging.getLogger("grid.model_profiles")

ADMIN_FILE = "model_profiles.json"
DEFAULT_CATALOG = Path("catalog") / "model_profiles.yaml"

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SECRET_FIELDS = frozenset({
    "api_key", "api_key_env", "api_keys", "key", "keys", "secret", "secrets",
    "token", "tokens", "password", "authorization", "auth_token", "headers",
})
_PROVIDER_FIELDS = frozenset({
    "name", "label", "base_url", "auth", "timeout", "max_retries",
    "price_source", "usage", "subscription", "kind",
})
_MODEL_FIELDS = frozenset({
    "name", "provider", "policy_api", "temperature", "max_tokens",
    "context_window", "description", "use_responses_api", "reasoning",
    "capabilities", "request_timeout", "response_timeout", "vision",
    "input_modalities", "modalities", "price", "prompt_cache",
    "preserve_reasoning_content",
})

_BUILTIN_DEFAULTS: Dict[str, Any] = {
    "types": {"default": "Default", "fast": "Fast", "strong": "Strong"},
    "profiles": {
        "opencode_go": {"name": "OpenCode Go", "providers": ["opencode"], "types": {}},
        "chatgpt": {"name": "ChatGPT", "providers": ["chatgpt"], "types": {}},
        "openrouter": {"name": "OpenRouter", "providers": ["openrouter"], "types": {}},
        "custom": {"name": "Custom (current config)", "providers": [], "types": {}},
    },
    "orchestrate": {"default": "default", "tiers": {}},
    "active": "custom",
}


class ProfileError(ValueError):
    """Некорректный запрос или состояние профилей (безопасно показывать)."""


class ProfilePermissionError(ProfileError):
    """Недостаточно прав для изменения админской части."""


def _norm_token(value: str) -> str:
    return str(value).strip().lower().replace("-", "_")


_PROVIDER_ALIASES = {
    "opencode_go": {"opencode_go", "opencode", "opencode_go_api"},
    "opencode": {"opencode", "opencode_go"},
    "chatgpt": {"chatgpt", "openai", "openai_chatgpt"},
    "openrouter": {"openrouter"},
}


def provider_kind(provider: Any) -> str:
    """Вид провайдера для UI: пресет ключа, план-логин или custom."""
    if isinstance(provider, Mapping):
        auth = str(provider.get("auth") or "api_key")
        base_url = str(provider.get("base_url") or "")
        explicit_kind = provider.get("kind")
    else:
        auth = str(getattr(provider, "auth", "api_key") or "api_key")
        base_url = str(getattr(provider, "base_url", "") or "")
        explicit_kind = getattr(provider, "kind", None)
    if explicit_kind:
        return str(explicit_kind)
    if auth in ("chatgpt", "claude"):
        return auth
    try:
        from core.credentials import preset_for

        preset = preset_for(base_url)
    except Exception:  # noqa: BLE001 - неизвестный URL = custom
        preset = None
    return preset or "custom"


def _provider_token_match(token: str, provider_id: str, provider: Any) -> bool:
    kind = provider_kind(provider)
    normalized = _norm_token(token)
    candidates = {_norm_token(provider_id), _norm_token(kind)}
    for key, aliases in _PROVIDER_ALIASES.items():
        if normalized == key or normalized in aliases:
            candidates |= aliases
    return normalized in candidates


def _atomic_write(path: Path, document: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + f".tmp.{os.getpid()}")
    part.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(part, path)


def _read_json(path: Optional[Path]) -> Optional[Dict[str, Any]]:
    if path is None or not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProfileError(f"Файл профилей {path} нечитаем: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ProfileError(f"Файл профилей {path} должен содержать JSON-объект")
    return loaded


def admin_store_path() -> Path:
    return user_config.user_config_dir() / ADMIN_FILE


def _catalog_defaults() -> Dict[str, Any]:
    path = user_config.PROJECT_ROOT / DEFAULT_CATALOG
    try:
        if user_config.readable(path):
            loaded = user_config.load_document(path)
        else:
            loaded = None
    except Exception as exc:  # noqa: BLE001 - битый каталог не должен ронять сервер
        logger.warning("Не удалось прочитать %s: %s", path, exc)
        loaded = None
    if not isinstance(loaded, Mapping):
        return copy.deepcopy(_BUILTIN_DEFAULTS)
    defaults = copy.deepcopy(_BUILTIN_DEFAULTS)
    for key in ("types", "profiles", "orchestrate", "active"):
        if key in loaded:
            defaults[key] = copy.deepcopy(loaded[key])
    return defaults


def _normalize_types(raw: Any) -> Dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ProfileError("types должен быть объектом {id: label}")
    result: Dict[str, str] = {}
    for key, label in raw.items():
        ident = str(key).strip()
        if not _SAFE_ID.fullmatch(ident):
            raise ProfileError(f"Недопустимый идентификатор типа: {key!r}")
        text = str(label).strip() if label is not None else ident
        result[ident] = text or ident
    return result


def _normalize_chain(raw: Any, where: str) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = list(raw)
    else:
        raise ProfileError(f"{where}: цепочка должна быть списком ключей моделей")
    chain: List[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ProfileError(f"{where}: пустой или нестроковый ключ модели")
        key = item.strip()
        if not _SAFE_ID.fullmatch(key) and "/" in key:
            # Ключи каталога бывают с точками/дефисами, но не с путями/пробелами.
            if any(ch.isspace() for ch in key):
                raise ProfileError(f"{where}: недопустимый ключ модели {key!r}")
        chain.append(key)
    return chain


def _normalize_profile(raw: Any, where: str) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ProfileError(f"{where} должен быть объектом")
    name = str(raw.get("name") or "").strip()
    providers_raw = raw.get("providers") or []
    if isinstance(providers_raw, str):
        providers_raw = [providers_raw]
    if not isinstance(providers_raw, Sequence):
        raise ProfileError(f"{where}.providers должен быть списком providerId")
    providers: List[str] = []
    for item in providers_raw:
        pid = str(item).strip()
        if not pid or not _SAFE_ID.fullmatch(pid):
            raise ProfileError(f"{where}.providers: недопустимый providerId {item!r}")
        if pid not in providers:
            providers.append(pid)
    types_raw = raw.get("types") or {}
    if not isinstance(types_raw, Mapping):
        raise ProfileError(f"{where}.types должен быть объектом {{typeId: [modelKey]}}")
    types: Dict[str, List[str]] = {}
    for type_id, chain in types_raw.items():
        tid = str(type_id).strip()
        if not _SAFE_ID.fullmatch(tid):
            raise ProfileError(f"{where}.types: недопустимый typeId {type_id!r}")
        types[tid] = _normalize_chain(chain, f"{where}.types.{tid}")
    return {"name": name, "providers": providers, "types": types}


def _normalize_profiles(raw: Any, where: str) -> Dict[str, Dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ProfileError(f"{where} должен быть объектом {{id: профиль}}")
    result: Dict[str, Dict[str, Any]] = {}
    for key, value in raw.items():
        pid = str(key).strip()
        if not _SAFE_ID.fullmatch(pid):
            raise ProfileError(f"{where}: недопустимый id профиля {key!r}")
        profile = _normalize_profile(value, f"{where}.{pid}")
        if not profile["name"]:
            profile["name"] = pid
        result[pid] = profile
    return result


def _normalize_orchestrate(raw: Any) -> Dict[str, Any]:
    if raw is None:
        return {"default": "", "tiers": {}}
    if not isinstance(raw, Mapping):
        raise ProfileError("orchestrate должен быть объектом {default, tiers}")
    default = raw.get("default")
    default_id = "" if default is None else str(default).strip()
    if default_id and not _SAFE_ID.fullmatch(default_id):
        raise ProfileError(f"orchestrate.default: недопустимый typeId {default!r}")
    tiers_raw = raw.get("tiers") or {}
    if not isinstance(tiers_raw, Mapping):
        raise ProfileError("orchestrate.tiers должен быть объектом {tierId: typeId}")
    tiers: Dict[str, str] = {}
    for tier_id, type_id in tiers_raw.items():
        tid = str(tier_id).strip()
        if not _SAFE_ID.fullmatch(tid):
            raise ProfileError(f"orchestrate.tiers: недопустимый tierId {tier_id!r}")
        tval = str(type_id).strip() if type_id is not None else ""
        if tval and not _SAFE_ID.fullmatch(tval):
            raise ProfileError(f"orchestrate.tiers.{tid}: недопустимый typeId {type_id!r}")
        tiers[tid] = tval
    return {"default": default_id, "tiers": tiers}


def _normalize_admin(raw: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    defaults = _catalog_defaults()
    raw = raw or {}
    state = {
        "version": 1,
        "types": _normalize_types(raw["types"] if "types" in raw else defaults.get("types")),
        "profiles": _normalize_profiles(
            raw["profiles"] if "profiles" in raw else defaults.get("profiles"),
            "profiles",
        ),
        "orchestrate": _normalize_orchestrate(
            raw["orchestrate"] if "orchestrate" in raw else defaults.get("orchestrate")
        ),
        "active": str(raw.get("active") or defaults.get("active") or "custom").strip(),
    }
    if not state["active"]:
        state["active"] = "custom"
    return state


def _normalize_personal(raw: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    raw = raw or {}
    active = raw.get("active")
    active_text = str(active).strip() if active else None
    providers_raw = raw.get("providers") or {}
    models_raw = raw.get("models") or {}
    return {
        "version": 1,
        "active": active_text,
        "personal": _normalize_profiles(raw.get("personal"), "personal"),
        "providers": copy.deepcopy(dict(providers_raw)) if isinstance(providers_raw, Mapping) else {},
        "models": copy.deepcopy(dict(models_raw)) if isinstance(models_raw, Mapping) else {},
    }


def _safe_url(base_url: str) -> str:
    text = str(base_url or "").strip().rstrip("/")
    if not text:
        raise ProfileError("providers: нужен base_url")
    parsed = urlparse(text)
    if parsed.username or parsed.password:
        raise ProfileError("providers: учётные данные в URL запрещены")
    if parsed.scheme == "https":
        if not parsed.hostname:
            raise ProfileError("providers: base_url без хоста")
        return text
    if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"):
        return text
    raise ProfileError("providers: разрешён только https (или http на localhost)")


def sanitize_personal_provider(
    provider_id: str,
    spec: Any,
    *,
    allowed_endpoints: Optional[Iterable[str]] = None,
    allowed_ids: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Безопасная запись персонального провайдера: без секретов и опасных URL.

    A personal connection may point only at an endpoint the administrator
    declared in the server config (or at a built-in preset endpoint), never
    at an arbitrary URL typed by the user.
    """
    pid = str(provider_id).strip()
    if not _SAFE_ID.fullmatch(pid):
        raise ProfileError(f"providers: недопустимый id {provider_id!r}")
    try:
        from core.credentials import PROVIDER_PRESETS
    except Exception:  # noqa: BLE001
        PROVIDER_PRESETS = {}
    if pid in tuple(PROVIDER_PRESETS) + ("chatgpt", "claude"):
        raise ProfileError(f"providers: id {pid!r} зарезервирован за встроенным провайдером")
    if isinstance(spec, str):
        spec = {"kind": spec}
    if not isinstance(spec, Mapping):
        raise ProfileError(f"providers.{pid} должен быть объектом")
    if any(field in spec for field in _SECRET_FIELDS):
        logger.warning("Секретные поля персонального провайдера '%s' удалены", pid)
    clean: Dict[str, Any] = {}
    for key, value in spec.items():
        if key in _SECRET_FIELDS:
            continue
        if key not in _PROVIDER_FIELDS:
            continue
        clean[key] = copy.deepcopy(value)
    kind = str(clean.get("kind") or "").strip()
    base_url = str(clean.get("base_url") or "").strip()
    endpoint_ref = str(spec.get("endpoint") or "").strip()
    if endpoint_ref:
        resolved: Any = None
        if isinstance(allowed_ids, Mapping):
            resolved = allowed_ids.get(endpoint_ref)
        if resolved is not None:
            if isinstance(resolved, Mapping):
                base_url = str(resolved.get("base_url") or "").strip()
            elif isinstance(resolved, str):
                base_url = resolved
                if not kind:
                    kind = endpoint_ref
            else:
                base_url = str(getattr(resolved, "base_url", "") or "").strip()
            if not kind:
                resolved_kind = (
                    resolved.get("kind") if isinstance(resolved, Mapping) else getattr(resolved, "kind", None)
                )
                kind = str(resolved_kind or "custom").strip()
        elif endpoint_ref in PROVIDER_PRESETS:
            base_url = PROVIDER_PRESETS[endpoint_ref]
            kind = kind or endpoint_ref
        else:
            raise ProfileError(f"providers.{pid}: endpoint {endpoint_ref!r} не разрешён администратором")
    if not base_url and kind:
        base_url = PROVIDER_PRESETS.get(kind) or ""
        if not base_url:
            raise ProfileError(f"providers.{pid}: неизвестный kind {kind!r}")
    safe_base = _safe_url(base_url)
    if allowed_endpoints is not None:
        normalized = {
            str(item).strip().rstrip("/").lower() for item in allowed_endpoints if str(item).strip()
        }
        if safe_base.rstrip("/").lower() not in normalized:
            raise ProfileError(f"providers.{pid}: endpoint не разрешён администратором")
    clean["base_url"] = safe_base
    auth = str(clean.get("auth") or "api_key").strip()
    if auth not in ("api_key", "chatgpt"):
        raise ProfileError(f"providers.{pid}: auth может быть только api_key/chatgpt")
    clean["auth"] = auth
    clean["name"] = str(clean.get("name") or clean.get("label") or pid).strip() or pid
    if "timeout" in clean:
        clean["timeout"] = max(1, min(300, int(clean["timeout"])))
    if "max_retries" in clean:
        clean["max_retries"] = max(0, min(1000, int(clean["max_retries"])))
    # Проверяем итоговую форму схемой, чтобы не хранить заведомо битое.
    ProviderConfig(**clean)
    return clean


def sanitize_personal_model(model_key: str, spec: Any, provider_ids: Iterable[str]) -> Dict[str, Any]:
    key = str(model_key).strip()
    if not _SAFE_ID.fullmatch(key):
        raise ProfileError(f"models: недопустимый ключ {model_key!r}")
    if not isinstance(spec, Mapping):
        raise ProfileError(f"models.{key} должен быть объектом")
    clean: Dict[str, Any] = {}
    for field, value in spec.items():
        if field in _SECRET_FIELDS:
            continue
        if field in _MODEL_FIELDS:
            clean[field] = copy.deepcopy(value)
    name = str(clean.get("name") or "").strip()
    provider = str(clean.get("provider") or "").strip()
    if not name:
        raise ProfileError(f"models.{key}: нужен name")
    if not provider:
        raise ProfileError(f"models.{key}: нужен provider")
    allowed_providers = set(provider_ids)
    if allowed_providers and provider not in allowed_providers:
        raise ProfileError(f"models.{key}: провайдер {provider!r} не подключён")
    clean["name"] = name
    clean["provider"] = provider
    model = ModelConfig(**clean)
    return model.model_dump(exclude_none=True)


class ModelProfiles:
    """Хранилище и резолвер профилей одного пользователя/пространства."""

    def __init__(
        self,
        *,
        personal_path: Optional[Path] = None,
        admin_path: Optional[Path] = None,
        is_admin: bool = False,
        user_id: str = "",
        server_providers: Optional[Callable[[], Mapping[str, Any]]] = None,
        server_models: Optional[Callable[[], Mapping[str, Any]]] = None,
        connected: Optional[Callable[[str, Any], bool]] = None,
    ) -> None:
        self.personal_path = Path(personal_path) if personal_path is not None else None
        self.admin_path = Path(admin_path) if admin_path is not None else admin_store_path()
        self.is_admin = bool(is_admin)
        self.user_id = user_id or ""
        self._server_providers = server_providers or (lambda: {})
        self._server_models = server_models or (lambda: {})
        self._connected = connected

    # -- stores -------------------------------------------------------------
    def source_paths(self) -> List[Path]:
        """Файлы состояния, которые конфиг должен перечитывать при изменении."""
        return [path for path in (self.admin_path, self.personal_path) if path is not None]

    def admin_state(self) -> Dict[str, Any]:
        return _normalize_admin(_read_json(self.admin_path))

    def personal_state(self) -> Dict[str, Any]:
        if self.personal_path is None:
            return _normalize_personal({})
        return _normalize_personal(_read_json(self.personal_path))

    def _save_admin(self, state: Mapping[str, Any]) -> None:
        _atomic_write(self.admin_path, dict(state))

    def _save_personal(self, state: Mapping[str, Any]) -> None:
        if self.personal_path is None:
            raise ProfileError("Персональное хранилище недоступно")
        _atomic_write(self.personal_path, dict(state))

    # -- profiles -----------------------------------------------------------
    def active_profile(
        self,
        admin_state: Optional[Mapping[str, Any]] = None,
        personal_state: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        admin = admin_state if isinstance(admin_state, Mapping) else self.admin_state()
        personal = personal_state if isinstance(personal_state, Mapping) else self.personal_state()
        active = personal.get("active") or admin.get("active") or "custom"
        profiles = admin.get("profiles") or {}
        own = personal.get("personal") or {}
        if active in own:
            return str(active), copy.deepcopy(own[active])
        if active in profiles:
            return str(active), copy.deepcopy(profiles[active])
        if "custom" in profiles:
            return "custom", copy.deepcopy(profiles["custom"])
        return "custom", {"name": "Custom (current config)", "providers": [], "types": {}}

    def _all_referenced_models(
        self, admin: Mapping[str, Any], personal: Mapping[str, Any]
    ) -> List[str]:
        keys: List[str] = []
        seen: set[str] = set()

        def add(chain: Any) -> None:
            if not isinstance(chain, Sequence) or isinstance(chain, str):
                return
            for item in chain:
                if isinstance(item, str) and item.strip() and item.strip() not in seen:
                    seen.add(item.strip())
                    keys.append(item.strip())

        for collection in (admin.get("profiles") or {}, personal.get("personal") or {}):
            if not isinstance(collection, Mapping):
                continue
            for profile in collection.values():
                if not isinstance(profile, Mapping):
                    continue
                types = profile.get("types") or {}
                if isinstance(types, Mapping):
                    for chain in types.values():
                        add(chain)
        return keys

    # -- config integration -------------------------------------------------
    def expand_document(self, raw_config: Mapping[str, Any], base_dir: Optional[Path] = None) -> Dict[str, Any]:
        """Расширить документ конфига персональными провайдерами/моделями и
        моделями, на которые ссылаются профили (до resolve_document)."""
        raw = copy.deepcopy(dict(raw_config or {}))
        admin = self.admin_state()
        personal = self.personal_state()

        providers = raw.get("providers")
        if not isinstance(providers, dict):
            providers = {}
        for pid, spec in (personal.get("providers") or {}).items():
            if isinstance(spec, Mapping) and pid not in providers:
                providers[pid] = copy.deepcopy(spec)
        if providers:
            raw["providers"] = providers

        models_section = raw.get("models")
        if not isinstance(models_section, dict):
            models_section = {}
        for key, spec in (personal.get("models") or {}).items():
            if isinstance(spec, Mapping) and key not in models_section:
                models_section[key] = copy.deepcopy(spec)
        if models_section:
            raw["models"] = models_section

        needed = self._all_referenced_models(admin, personal)
        if needed:
            registry_keys: set[str] = set()
            try:
                from core.models.model_registry import (
                    default_registry,
                    ensure_model_keys_resolvable,
                    load_registry_entries,
                )

                registry = default_registry(base_dir)
                registry_keys |= {str(key) for key in registry.models}
                # Свой models_file конфига тоже источник ключей: профиль может
                # ссылаться на модель из него, даже если её нет в use.
                refs = raw.get("models_file")
                if isinstance(refs, str):
                    refs = [refs]
                if isinstance(refs, Sequence) and not isinstance(refs, (str, bytes, bytearray)):
                    anchor = Path(base_dir) if base_dir is not None else Path.cwd()
                    for item in refs:
                        if not isinstance(item, str) or not item.strip():
                            continue
                        path = Path(item.strip()).expanduser()
                        if not path.is_absolute():
                            path = anchor / path
                        registry_keys |= {
                            str(key)
                            for key in load_registry_entries(
                                [path.resolve(strict=False)], "models"
                            )
                        }
                ensure_model_keys_resolvable(
                    raw, needed, registry_keys=registry_keys
                )
            except Exception as exc:  # noqa: BLE001 - не роняем конфиг из-за каталога
                logger.warning("Не удалось добавить модели профилей в конфиг: %s", exc)
        return raw

    def _filter_chain(
        self,
        chain: Sequence[str],
        profile: Mapping[str, Any],
        grid: Any,
    ) -> List[str]:
        raw_providers = profile.get("providers") or []
        if not raw_providers:
            return [key for key in chain]
        model_map = getattr(grid, "models", {}) or {}
        provider_map = getattr(grid, "providers", {}) or {}
        result: List[str] = []
        for key in chain:
            model = model_map.get(key)
            if model is None:
                # Неизвестную модель не выдумываем: её отсутствие поймает сборка.
                continue
            provider_id = getattr(model, "provider", "")
            provider = provider_map.get(provider_id)
            if any(_provider_token_match(str(token), provider_id, provider) for token in raw_providers):
                if key not in result:
                    result.append(key)
        return result

    def _assigned_type_chain(
        self,
        profile: Mapping[str, Any],
        type_id: Optional[str],
        grid: Any,
    ) -> Optional[List[str]]:
        """Явно назначенная профилем цепочка типа или None, если назначения нет.

        Пустой список — это тоже назначение (например, фильтр провайдеров
        выкинул все модели): такой тип не должен откатываться на чужую
        legacy-цепочку.
        """
        if not type_id:
            return None
        types = profile.get("types") or {}
        if isinstance(types, Mapping) and type_id in types:
            explicit = types[type_id]
            if isinstance(explicit, Sequence) and not isinstance(explicit, (str, bytes)):
                return self._filter_chain(
                    [str(x).strip() for x in explicit if str(x).strip()],
                    profile,
                    grid,
                )
        return None

    def _resolve_type_chain(
        self,
        profile: Mapping[str, Any],
        type_id: Optional[str],
        legacy: Sequence[str],
        grid: Any,
    ) -> List[str]:
        assigned = self._assigned_type_chain(profile, type_id, grid)
        if assigned is not None:
            return assigned
        return list(legacy)

    def resolve_agent(self, agent_key: str, agent: Any, grid: Any) -> Any:
        type_id = str(getattr(agent, "type", None) or "").strip()
        admin = self.admin_state()
        personal = self.personal_state()
        _, profile = self.active_profile(admin, personal)
        if not type_id:
            # Прежние агенты не объявляют type: для них действует тип,
            # назначенный админом как orchestrate.default. Если назначенной
            # цепочки нет (Custom без назначений), legacy-цепочка сохраняется.
            type_id = str((admin.get("orchestrate") or {}).get("default") or "").strip()
        legacy: List[str] = []
        model_keys = getattr(agent, "model_keys", None)
        if callable(model_keys):
            try:
                legacy = list(model_keys())
            except Exception:  # noqa: BLE001
                legacy = []
        if not type_id:
            return agent
        chain = self._assigned_type_chain(profile, type_id, grid)
        if chain is None:
            # Профиль не назначал этот тип — сохраняем текущую цепочку.
            return agent
        if chain == legacy and getattr(agent, "model", None) == chain:
            return agent
        update: Dict[str, Any] = {"model": chain}
        return agent.model_copy(update=update) if hasattr(agent, "model_copy") else agent

    def resolve_tool(self, tool_key: str, tool: Any, grid: Any) -> Any:
        if tool_key != "orchestrate":
            return tool
        admin = self.admin_state()
        personal = self.personal_state()
        _, profile = self.active_profile(admin, personal)
        orchestrate = admin.get("orchestrate") or {}
        default_type = str(orchestrate.get("default") or "").strip()
        tier_types = orchestrate.get("tiers") or {}
        default_models = getattr(tool, "models", None)
        if isinstance(default_models, str):
            legacy_default = [default_models]
        elif isinstance(default_models, Sequence):
            legacy_default = [str(x) for x in default_models if str(x).strip()]
        else:
            legacy_default = []
        updates: Dict[str, Any] = {}
        if default_type:
            chain = self._assigned_type_chain(profile, default_type, grid)
            if chain is not None:
                updates["models"] = chain
        existing_tiers = getattr(tool, "tiers", None)
        tiers: Dict[str, List[str]] = {
            str(k): list(v) for k, v in (existing_tiers or {}).items()
        } if isinstance(existing_tiers, Mapping) else {}
        changed_tiers = False
        if isinstance(tier_types, Mapping):
            for tier_id, type_id in tier_types.items():
                tid = str(tier_id)
                legacy = tiers.get(tid) or legacy_default
                chain = self._assigned_type_chain(
                    profile, str(type_id or "").strip(), grid
                )
                if chain is not None:
                    tiers[tid] = chain
                    changed_tiers = True
                elif tid not in tiers and legacy:
                    tiers[tid] = list(legacy)
                    changed_tiers = True
        # Tiers, названные как типы, но не перечисленные в orchestrate.tiers,
        # тоже получают цепочку типа (если она задана явно).
        profile_types = profile.get("types") or {}
        if isinstance(profile_types, Mapping):
            for tid in list(tiers):
                if tid in (tier_types or {}):
                    continue
                if tid in profile_types:
                    chain = self._assigned_type_chain(profile, tid, grid)
                    if chain is not None and chain != tiers[tid]:
                        tiers[tid] = chain
                        changed_tiers = True
        if changed_tiers or updates:
            updates["tiers"] = tiers if tiers else None
        if not updates:
            return tool
        return tool.model_copy(update=updates) if hasattr(tool, "model_copy") else tool

    def config_signature(self) -> str:
        """Метка состояния для сброса кэша агентов при смене профиля/активности."""
        try:
            admin = self.admin_state()
            personal = self.personal_state()
            active_id, profile = self.active_profile(admin, personal)
            return json.dumps(
                [active_id, profile, admin.get("orchestrate"), personal.get("providers"),
                 personal.get("models"), personal.get("active")],
                sort_keys=True, ensure_ascii=False, default=str,
            )
        except Exception:  # noqa: BLE001
            return ""

    # -- validation for updates --------------------------------------------
    def _server_provider_ids(self) -> set[str]:
        try:
            data = self._server_providers() or {}
            return {str(k) for k in data}
        except Exception:  # noqa: BLE001
            return set()

    def _allowed_custom_providers(self) -> Dict[str, Any]:
        """Admin-configured OpenAI-compatible endpoints open to personal keys."""
        try:
            from core.credentials import allowed_custom_providers

            return dict(allowed_custom_providers(self._server_providers() or {}))
        except Exception:  # noqa: BLE001
            return {}

    def _personal_endpoint_allowlist(self) -> Tuple[set[str], Dict[str, Any]]:
        """Endpoints/ids a user's personal connection may reference."""
        try:
            from core.credentials import PROVIDER_PRESETS
        except Exception:  # noqa: BLE001
            PROVIDER_PRESETS = {}
        endpoints = {str(url).strip().rstrip("/") for url in PROVIDER_PRESETS.values()}
        ids: Dict[str, Any] = {kind: url for kind, url in PROVIDER_PRESETS.items()}
        try:
            server = dict(self._server_providers() or {})
        except Exception:  # noqa: BLE001
            server = {}
        for pid, spec in server.items():
            if isinstance(spec, Mapping):
                auth = str(spec.get("auth") or "api_key")
                operator_only = bool(spec.get("operator_only", False))
                base_url = str(spec.get("base_url") or "").strip().rstrip("/")
            else:
                auth = str(getattr(spec, "auth", "api_key") or "api_key")
                operator_only = bool(getattr(spec, "operator_only", False))
                base_url = str(getattr(spec, "base_url", "") or "").strip().rstrip("/")
            if auth != "api_key" or operator_only or not base_url:
                continue
            endpoints.add(base_url)
            ids[str(pid)] = spec
        return endpoints, ids

    def _known_provider_ids(self) -> set[str]:
        ids = set(self._server_provider_ids())
        try:
            from core.models import model_registry

            ids |= set(model_registry.default_registry(None).providers)
        except Exception:  # noqa: BLE001
            pass
        return ids

    def _server_model_ids(self) -> set[str]:
        try:
            data = self._server_models() or {}
            return {str(k) for k in data}
        except Exception:  # noqa: BLE001
            return set()

    def _available_model_ids(self, personal_models: Mapping[str, Any], extra: Optional[Iterable[str]] = None) -> Optional[set[str]]:
        server_ids = self._server_model_ids()
        ids = set(server_ids) | {str(k) for k in personal_models} | {str(k) for k in (extra or ())}
        # Модели каталога, доступные для будущих цепочек, тоже считаются известными.
        try:
            from core.models import model_registry

            registry = model_registry.default_registry(None)
            ids |= set(registry.models)
            for model in (self._server_models() or {}).values():
                name = getattr(model, "name", None) or (model.get("name") if isinstance(model, Mapping) else None)
                if name:
                    ids.add(str(name))
        except Exception:  # noqa: BLE001
            pass
        # Без серверного контекста (юнит-тест без конфига) строгую проверку
        # имён моделей не применяем: допустим синтаксически верные ключи.
        if not server_ids:
            return None
        return ids

    def _validate_models_exist(self, profiles: Mapping[str, Mapping[str, Any]], available: Optional[set[str]]) -> None:
        if not available:
            return
        for pid, profile in profiles.items():
            for type_id, chain in (profile.get("types") or {}).items():
                for key in chain:
                    if key not in available:
                        raise ProfileError(
                            f"Профиль '{pid}', тип '{type_id}': неизвестная модель '{key}'"
                        )

    def _validate_types_exist(self, profiles: Mapping[str, Mapping[str, Any]], types: Mapping[str, Any]) -> None:
        for pid, profile in profiles.items():
            for type_id in (profile.get("types") or {}):
                if type_id not in types:
                    raise ProfileError(
                        f"Профиль '{pid}' ссылается на неизвестный тип '{type_id}'"
                    )

    def _validate_providers_exist(
        self,
        profiles: Mapping[str, Mapping[str, Any]],
        known: set[str],
        where: str,
    ) -> None:
        if not known:
            return
        for pid, profile in profiles.items():
            for provider_id in profile.get("providers") or []:
                if provider_id not in known:
                    raise ProfileError(
                        f"{where} '{pid}' ссылается на неизвестный провайдер '{provider_id}'"
                    )

    def _available_connections(self) -> bool:
        if self._connected is None:
            return True
        try:
            providers = self._server_providers() or {}
            return any(bool(self._connected(str(pid), spec)) for pid, spec in providers.items())
        except Exception:  # noqa: BLE001
            return True

    # -- HTTP-level snapshot/update ----------------------------------------
    def snapshot(self, admin: Optional[bool] = None) -> Dict[str, Any]:
        admin_flag = self.is_admin if admin is None else bool(admin)
        admin_state = self.admin_state()
        personal_state = self.personal_state()
        active_id, _ = self.active_profile(admin_state, personal_state)

        profiles_out = {
            pid: {
                "name": p.get("name") or pid,
                "providers": list(p.get("providers") or []),
                "types": {tid: list(chain) for tid, chain in (p.get("types") or {}).items()},
            }
            for pid, p in (admin_state.get("profiles") or {}).items()
        }
        personal_out = {
            pid: {
                "name": p.get("name") or pid,
                "providers": list(p.get("providers") or []),
                "types": {tid: list(chain) for tid, chain in (p.get("types") or {}).items()},
            }
            for pid, p in (personal_state.get("personal") or {}).items()
        }

        provider_specs: Dict[str, Any] = {}
        try:
            provider_specs.update(dict(self._server_providers() or {}))
        except Exception:  # noqa: BLE001
            pass
        # В каталоге могут быть провайдеры, не выбранные в конфиге системы,
        # но нужные для профилей и проверки подключения.
        try:
            from core.models import model_registry

            registry = model_registry.default_registry(None)
            for pid, spec in registry.providers.items():
                provider_specs.setdefault(str(pid), spec)
            # Провайдеры, упомянутые в профилях, тоже показываем.
            for collection in (profiles_out, personal_out):
                for profile in collection.values():
                    for pid in profile.get("providers") or []:
                        provider_specs.setdefault(pid, {"name": pid})
        except Exception:  # noqa: BLE001
            pass
        for pid, spec in (personal_state.get("providers") or {}).items():
            provider_specs[str(pid)] = spec

        providers_out: Dict[str, Dict[str, Any]] = {}
        allowed_custom = self._allowed_custom_providers()
        personal_providers = personal_state.get("providers") or {}
        all_personal_models = personal_state.get("models") or {}
        try:
            from core.credentials import PROVIDER_PRESETS as _PRESETS, preset_for as _preset_for
        except Exception:  # noqa: BLE001
            _PRESETS, _preset_for = {}, lambda _url: None
        for pid, spec in provider_specs.items():
            name = getattr(spec, "name", None) if not isinstance(spec, Mapping) else spec.get("name")
            label = getattr(spec, "label", None) if not isinstance(spec, Mapping) else spec.get("label")
            kind = provider_kind(spec)
            spec_url = (
                str(spec.get("base_url") or "") if isinstance(spec, Mapping)
                else str(getattr(spec, "base_url", "") or "")
            ).strip().rstrip("/")
            is_personal = str(pid) in personal_providers
            custom_id = str(pid) if str(pid) in allowed_custom else None
            if custom_id is None and spec_url:
                for aid, aspec in allowed_custom.items():
                    aurl = (
                        str(aspec.get("base_url") or "") if isinstance(aspec, Mapping)
                        else str(getattr(aspec, "base_url", "") or "")
                    ).strip().rstrip("/")
                    if aurl and aurl.lower() == spec_url.lower():
                        custom_id = str(aid)
                        break
            credential_kind: Optional[str] = custom_id
            if credential_kind is None and kind == "chatgpt":
                credential_kind = "chatgpt"
            if credential_kind is None:
                preset = _preset_for(spec_url)
                if preset:
                    credential_kind = preset
            personal_key_allowed = bool(
                custom_id is not None or credential_kind in tuple(_PRESETS) or credential_kind == "chatgpt"
            )
            connected = False
            if self._connected is not None:
                try:
                    connected = bool(self._connected(str(pid), spec))
                except Exception:  # noqa: BLE001
                    connected = False
            entry = {
                "name": str(label or name or pid),
                "connected": connected,
                "kind": kind,
                "personal": is_personal,
                "personal_key_allowed": personal_key_allowed,
                "credential_kind": credential_kind or "",
            }
            if spec_url:
                entry["base_url"] = spec_url
            own_models = {
                str(key): copy.deepcopy(value)
                for key, value in all_personal_models.items()
                if isinstance(value, Mapping) and str(value.get("provider") or "") == str(pid)
            }
            if own_models:
                entry["personal_models"] = own_models
            providers_out[str(pid)] = entry

        model_specs: Dict[str, Any] = {}
        try:
            model_specs.update(dict(self._server_models() or {}))
        except Exception:  # noqa: BLE001
            pass
        try:
            from core.models import model_registry

            registry = model_registry.default_registry(None)
            for key, spec in registry.models.items():
                model_specs.setdefault(str(key), spec)
        except Exception:  # noqa: BLE001
            pass
        for key, spec in (personal_state.get("models") or {}).items():
            model_specs[str(key)] = spec
        models_out: Dict[str, Dict[str, Any]] = {}
        for key, spec in model_specs.items():
            if isinstance(spec, Mapping):
                name = spec.get("name")
                provider = spec.get("provider")
            else:
                name = getattr(spec, "name", None)
                provider = getattr(spec, "provider", None)
            models_out[str(key)] = {"name": str(name or key), "provider": str(provider or "")}

        return {
            "admin": admin_flag,
            "types": dict(admin_state.get("types") or {}),
            "profiles": profiles_out,
            "personal": personal_out,
            "active": active_id,
            # Версия API умеет хранить выбор активного профиля лично у администратора.
            "personal_active_supported": True,
            "models": models_out,
            "providers": providers_out,
            "orchestrate": {
                "default": str((admin_state.get("orchestrate") or {}).get("default") or ""),
                "tiers": dict((admin_state.get("orchestrate") or {}).get("tiers") or {}),
            },
        }

    def update(self, payload: Any, admin: Optional[bool] = None) -> Dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise ProfileError("Тело запроса должно быть JSON-объектом")
        admin_flag = self.is_admin if admin is None else bool(admin)

        admin_fields = {"types", "profiles", "orchestrate"}
        requested_admin = [k for k in admin_fields if k in payload]
        if requested_admin and not admin_flag:
            raise ProfilePermissionError(
                "Изменять типы, общие профили и orchestrate может только администратор"
            )

        admin_state = self.admin_state()
        personal_state = self.personal_state()
        admin_changed = False
        personal_changed = False

        # 1. Персональные провайдеры/модели (до валидации профилей).
        new_personal_providers = dict(personal_state.get("providers") or {})
        providers_payload = payload.get("providers")
        if providers_payload is None:
            providers_payload = payload.get("personal_providers")
        if providers_payload is not None:
            if not isinstance(providers_payload, Mapping):
                raise ProfileError("providers должен быть объектом")
            cleaned_providers: Dict[str, Any] = {}
            server_provider_ids = self._server_provider_ids()
            allowed_endpoints, allowed_ids = self._personal_endpoint_allowlist()
            allowed_ids = dict(allowed_ids)
            allowed_ids.update(self._allowed_custom_providers())
            for pid, spec in providers_payload.items():
                cleaned = sanitize_personal_provider(
                    str(pid),
                    spec,
                    allowed_endpoints=allowed_endpoints,
                    allowed_ids=allowed_ids,
                )
                if str(pid) in server_provider_ids:
                    raise ProfileError(f"Провайдер '{pid}' уже объявлен сервером")
                cleaned_providers[str(pid)] = cleaned
            new_personal_providers = cleaned_providers
            personal_changed = True

        new_personal_models = dict(personal_state.get("models") or {})
        models_payload = payload.get("models")
        if models_payload is None:
            models_payload = payload.get("personal_models")
        if models_payload is not None:
            if not isinstance(models_payload, Mapping):
                raise ProfileError("models должен быть объектом")
            allowed = set(self._server_provider_ids()) | set(new_personal_providers)
            if not allowed:
                # Если серверных провайдеров нет в контексте (юнит-тест),
                # разрешаем провайдеров из нового payload.
                allowed = set(new_personal_providers)
            cleaned_models: Dict[str, Any] = {}
            for mkey, spec in models_payload.items():
                cleaned_models[str(mkey)] = sanitize_personal_model(
                    str(mkey), spec, allowed
                )
            new_personal_models = cleaned_models
            personal_changed = True

        # 2. Админские поля.
        new_types = dict(admin_state.get("types") or {})
        new_profiles = copy.deepcopy(admin_state.get("profiles") or {})
        new_orchestrate = copy.deepcopy(admin_state.get("orchestrate") or {})
        if "types" in payload:
            new_types = _normalize_types(payload.get("types"))
            admin_changed = True
        if "profiles" in payload:
            new_profiles = _normalize_profiles(payload.get("profiles"), "profiles")
            admin_changed = True
        if "orchestrate" in payload:
            new_orchestrate = _normalize_orchestrate(payload.get("orchestrate"))
            admin_changed = True

        available_models = self._available_model_ids(new_personal_models)
        server_provider_ids = self._server_provider_ids()
        known_providers = self._known_provider_ids() | set(new_personal_providers)
        self._validate_types_exist(new_profiles, new_types)
        self._validate_models_exist(new_profiles, available_models)
        if server_provider_ids:
            self._validate_providers_exist(new_profiles, known_providers, "profiles")
        # orchestrate ссылается на существующие типы (пустой typeId — валидный
        # сброс на цепочку по умолчанию). Проверяем только присланный
        # orchestrate: частичное обновление types не должно падать из-за
        # прежней записи, которая безопасно падает на цепочки конфигов.
        orchestrate = _normalize_orchestrate(new_orchestrate)
        if "orchestrate" in payload:
            for label, type_id in [("orchestrate.default", orchestrate["default"]), *[
                (f"orchestrate.tiers.{k}", v) for k, v in orchestrate["tiers"].items()
            ]]:
                if type_id and new_types and type_id not in new_types:
                    raise ProfileError(f"{label}: неизвестный тип '{type_id}'")
        new_orchestrate = orchestrate

        # 3. Персональные профили.
        new_personal_profiles = copy.deepcopy(personal_state.get("personal") or {})
        if "personal" in payload:
            new_personal_profiles = _normalize_profiles(payload.get("personal"), "personal")
            personal_changed = True
        self._validate_types_exist(new_personal_profiles, new_types)
        self._validate_models_exist(new_personal_profiles, available_models)
        if server_provider_ids:
            self._validate_providers_exist(new_personal_profiles, known_providers, "personal")

        # 4. Активность.
        new_admin_active = admin_state.get("active") or "custom"
        new_personal_active = personal_state.get("active")
        if "active" in payload:
            active = str(payload.get("active") or "").strip()
            if not active:
                raise ProfileError("active не может быть пустым")
            if active not in new_profiles and active not in new_personal_profiles and active != "custom":
                raise ProfileError(f"Неизвестный профиль '{active}'")
            # Выбор активного профиля всегда личный, даже у администратора:
            # он не должен менять выбор других аккаунтов.
            new_personal_active = active
            personal_changed = True

        if admin_changed:
            new_admin_state = {
                "version": 1,
                "types": new_types,
                "profiles": new_profiles,
                "orchestrate": new_orchestrate,
                "active": new_admin_active,
            }
            self._save_admin(new_admin_state)
        if personal_changed:
            new_personal_state = {
                "version": 1,
                "active": new_personal_active,
                "personal": new_personal_profiles,
                "providers": new_personal_providers,
                "models": new_personal_models,
            }
            self._save_personal(new_personal_state)
        return self.snapshot(admin=admin_flag)
