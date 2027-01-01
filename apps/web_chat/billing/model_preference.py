"""Предпочтения модели чата (v2): независимая карта per system/agent + orchestrate.

Предпочтения — authoritative серверные настройки конкретного разговора
(метаданные, ключ KEY). Менять их может только HTTP PUT
/api/chat/conversations/{id}/model-preferences с CAS-ревизией; обычный send
сообщения их не несёт и не меняет: клиент маршрутизирует ход полями
system_key/agent_key как раньше, а выбор модели сам маршрут не пинит.

Форма хранимого значения:

    targets:     {system_key: {agent_key: entry}}   # независимые записи per пары
    orchestrate: entry                              # отдельно, для динамических агентов

entry = {mode: auto|manual, model_key: str|null, effort: str|null}.

Обобщённые настройки инструмента могут дополнительно нести per-tier
значения полей model/effort (scope=tier): ``tool_settings[system][tool]
.tiers[имя] = {model_key, effort}``, ключ ``""`` — базовый Default.
Отсутствие записи tier (нет ключа ``tiers`` или нет этого имени при
непустом ``tiers``) наследует легаси-flat значение инструмента; явный
пустой объект (``tiers={}`` целиком или ``tiers[имя]={}``) — это Auto
для этого tier и он сильнее легаси-flat.
Записи для пары нет — штатный Auto (цепочка агента с fallback).
manual — строгий выбор ровно одной модели (см. resolve_manual): недоступность
выбранной — отказ хода, не подмена другой моделью.

Снимок очереди (selection) хранит копию всей карты в момент постановки:
что бы ни изменил пользователь позже, ожившее сообщение идёт по снимку,
а запись для пары берётся по фактически разрешённой маршрутом паре.

Неверная сохранённая карта — не тихий Auto: чтение бросает
ModelPreferenceError, и ход отказывается, а не подменяет выбор.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

KEY = "model_preferences"
MODES = ("auto", "manual")
EFFORTS = ("none", "low", "medium", "high", "xhigh")
_ENTRY_FIELDS = frozenset({"mode", "model_key", "effort"})
# Инструмент, чья легаси-запись orchestrate сшивается с обобщёнными
# tool_settings: только эта сшивка знает имя, capabilities — нет.
LEGACY_ORCHESTRATE_TOOL = "orchestrate"


class ModelPreferenceError(ValueError):
    """Предпочтения не проходят контракт: их нельзя молча подменить дефолтом."""


def _text(value: Any, name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ModelPreferenceError(f"{name} must be a non-empty string")
    return value.strip()


@dataclass(frozen=True)
class TargetPreference:
    """Запись выбора одной цели: пары system/agent либо orchestrate."""

    mode: str = "auto"
    model_key: Optional[str] = None
    effort: Optional[str] = None

    @property
    def manual(self) -> bool:
        return self.mode == "manual"

    def to_dict(self) -> Dict[str, Any]:
        return {"mode": self.mode, "model_key": self.model_key, "effort": self.effort}

    @classmethod
    def from_dict(cls, raw: Any, where: str = "entry") -> "TargetPreference":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ModelPreferenceError(f"{where} must be an object")
        unknown = sorted(set(raw) - _ENTRY_FIELDS)
        if unknown:
            raise ModelPreferenceError(f"Unknown {where} fields: {', '.join(unknown)}")
        mode = raw.get("mode", "auto")
        if mode not in MODES:
            raise ModelPreferenceError(f"Unknown model mode '{mode}' in {where}")
        model_key = _text(raw.get("model_key"), "model_key")
        effort = raw.get("effort")
        if effort is not None:
            if not isinstance(effort, str) or effort.strip().lower() not in EFFORTS:
                raise ModelPreferenceError(f"Unknown effort '{effort}'")
            effort = effort.strip().lower()
        if mode == "manual":
            if not model_key:
                raise ModelPreferenceError(f"A manual choice in {where} needs model_key")
        elif model_key is not None or effort is not None:
            raise ModelPreferenceError(f"An auto choice in {where} takes no model_key/effort")
        return cls(mode=mode, model_key=model_key, effort=effort)


@dataclass(frozen=True)
class ModelPreferences:
    """Карта предпочтений чата: per system/agent плюс orchestrate по системам.

    ``orchestrate_systems`` — своя запись области orchestrate для каждой
    системы; ``orchestrate_fallback`` — легаси-синглтон старой записи
    (``{"mode": ...}`` целиком): применяется к системе без своей записи
    ровно как раньше (резолв по каталогу разрешённой системы, без подмены),
    а сохранение в одной системе пишет только её запись и не трогает прочие.
    """

    targets: Mapping[str, Mapping[str, TargetPreference]] = field(default_factory=dict)
    orchestrate_systems: Mapping[str, TargetPreference] = field(default_factory=dict)
    orchestrate_fallback: Optional[TargetPreference] = None
    # Обобщённые настройки инструментов по ключу инструмента: {system:{tool:{field:value}}}.
    # orchestrate сюда не хранится — его каноническая запись выше, а в
    # tool_settings он появляется только производным представлением to_dict.
    tool_settings: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(default_factory=dict)
    # Per-tier значения легаси-инструмента orchestrate: {system:{tier:{field:value}}}.
    # Присутствие системы в карте (даже с {}) = tiers записан явно и сильнее
    # легаси-flat; отсутствие системы = tiers нет, наследуется flat-запись.
    # Generic-инструменты держат tiers внутри своего значения tool_settings.
    orchestrate_tiers: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(
        default_factory=dict
    )

    def for_target(self, system_key: Optional[str], agent_key: Optional[str]) -> TargetPreference:
        """Запись разрешённой пары; отсутствующая пара — штатный Auto."""
        if system_key and agent_key:
            entry = (self.targets.get(system_key) or {}).get(agent_key)
            if entry is not None:
                return entry
        return TargetPreference()

    def orchestrate_for(self, system_key: Optional[str]) -> TargetPreference:
        """Запись orchestrate этой системы: своя, иначе легаси-fallback, иначе Auto."""
        if system_key:
            entry = self.orchestrate_systems.get(system_key)
            if entry is not None:
                return entry
        if self.orchestrate_fallback is not None:
            return self.orchestrate_fallback
        return TargetPreference()

    def tool_values(
        self, system_key: Optional[str], tool_key: str
    ) -> Dict[str, Any]:
        """Эффективные пользовательские значения инструмента в системе.

        Для легаси-инструмента orchestrate значения выводятся из его записи
        (manual — {model_key, effort}, иначе пусто); для прочих — из
        обобщённого поля tool_settings. Неизвестная система — пусто.
        """
        if not system_key:
            return {}
        if tool_key == LEGACY_ORCHESTRATE_TOOL:
            entry = self.orchestrate_systems.get(system_key)
            values: Dict[str, Any] = {}
            if entry is not None and entry.mode == "manual":
                values = {"model_key": entry.model_key}
                if entry.effort is not None:
                    values["effort"] = entry.effort
            # Явные tiers показываем и поверх пустого flat: {"tiers": {...}}
            # или {"tiers": {}} (явный Auto) не должны теряться в снимке.
            if system_key in self.orchestrate_tiers:
                values["tiers"] = {
                    name: dict(tier_values)
                    for name, tier_values in self.orchestrate_tiers[system_key].items()
                }
            return values
        raw = (self.tool_settings.get(system_key) or {}).get(tool_key) or {}
        copied = dict(raw)
        tiers_value = raw.get("tiers")
        if isinstance(tiers_value, dict):
            # Копия вложенных tier-записей: снимок хода нельзя править алиасом.
            copied["tiers"] = {
                name: dict(tier_values) if isinstance(tier_values, dict) else tier_values
                for name, tier_values in tiers_value.items()
            }
        return copied

    def tool_tiers(
        self, system_key: Optional[str], tool_key: str
    ) -> Optional[Dict[str, Dict[str, Any]]]:
        """Явная карта tiers инструмента в системе; None — записи нет.

        Пустой словарь — тоже запись (явный Auto), отличная от отсутствия:
        отсутствие наследует легаси-flat, пустой tiers его отменяет.
        """
        if not system_key:
            return None
        if tool_key == LEGACY_ORCHESTRATE_TOOL:
            if system_key not in self.orchestrate_tiers:
                return None
            return {
                name: dict(tier_values)
                for name, tier_values in self.orchestrate_tiers[system_key].items()
            }
        raw = (self.tool_settings.get(system_key) or {}).get(tool_key) or {}
        tiers_value = raw.get("tiers")
        if not isinstance(tiers_value, dict):
            return None
        return {
            name: dict(tier_values) if isinstance(tier_values, dict) else tier_values
            for name, tier_values in tiers_value.items()
        }

    def tool_tier_values(
        self, system_key: Optional[str], tool_key: str, tier: str = ""
    ) -> Dict[str, Any]:
        """Эффективные значения одного tier инструмента ("" — Default).

        Приоритет: явная запись этого tier (пустой {} = Auto) → явный
        пустой tiers={} (Auto для всех) → легаси-flat значения.
        """
        tiers = self.tool_tiers(system_key, tool_key)
        flat = {
            name: value
            for name, value in self.tool_values(system_key, tool_key).items()
            if name != "tiers"
        }
        if tiers is None:
            return flat
        if tier in tiers:
            return dict(tiers[tier])
        if not tiers:
            return {}
        return flat

    def tool_settings_for(
        self, system_key: Optional[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Все пользовательские значения инструментов системы (снимок хода)."""
        if not system_key:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        for tool_key in (self.tool_settings.get(system_key) or {}):
            values = self.tool_values(system_key, tool_key)
            if values:
                out[tool_key] = values
        legacy = self.tool_values(system_key, LEGACY_ORCHESTRATE_TOOL)
        if legacy:
            out[LEGACY_ORCHESTRATE_TOOL] = legacy
        return out

    @property
    def orchestrate(self) -> TargetPreference:
        """Легаси-доступ: fallback-запись (или Auto). Новый код — orchestrate_for."""
        return self.orchestrate_fallback or TargetPreference()

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "targets": {
                system: {agent: entry.to_dict() for agent, entry in agents.items()}
                for system, agents in self.targets.items()
            },
            "orchestrate": {
                "systems": {
                    system: entry.to_dict() for system, entry in self.orchestrate_systems.items()
                },
                "fallback": self.orchestrate_fallback.to_dict()
                if self.orchestrate_fallback is not None
                else None,
            },
        }
        # Обобщённые настройки — производное представление: generic-значения
        # плюс manual-записи orchestrate под ключом инструмента. Пустая карта
        # опускается, чтобы старая форма записи осталась байт-в-байт прежней.
        derived: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for system_key in dict.fromkeys(
            list(self.tool_settings)
            + list(self.orchestrate_systems)
            + list(self.orchestrate_tiers)
        ):
            values_by_tool = self.tool_settings_for(system_key)
            if values_by_tool:
                derived[system_key] = values_by_tool
        if derived:
            data["tool_settings"] = derived
        return data

    @classmethod
    def from_dict(cls, raw: Any) -> "ModelPreferences":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ModelPreferenceError("model_preferences must be an object")
        unknown = sorted(set(raw) - {"targets", "orchestrate", "tool_settings"})
        if unknown:
            raise ModelPreferenceError(f"Unknown model_preferences fields: {', '.join(unknown)}")
        raw_targets = raw.get("targets")
        if raw_targets is None:
            raw_targets = {}
        if not isinstance(raw_targets, dict):
            raise ModelPreferenceError("targets must be an object")
        targets: Dict[str, Dict[str, TargetPreference]] = {}
        for system_key, agents in raw_targets.items():
            if not isinstance(system_key, str) or not system_key:
                raise ModelPreferenceError("targets keys must be system keys")
            if not isinstance(agents, dict):
                raise ModelPreferenceError(f"targets['{system_key}'] must be an object")
            parsed: Dict[str, TargetPreference] = {}
            for agent_key, entry_raw in agents.items():
                if not isinstance(agent_key, str) or not agent_key:
                    raise ModelPreferenceError("agent keys must be non-empty strings")
                parsed[agent_key] = TargetPreference.from_dict(
                    entry_raw, where=f"targets['{system_key}']['{agent_key}']"
                )
            if parsed:
                targets[system_key] = parsed
        systems, fallback = cls._parse_orchestrate(raw.get("orchestrate"))
        generic, orch_values = cls._parse_tool_settings(raw.get("tool_settings"))
        # Сшивка легаси: явная запись orchestrate в tool_settings побеждает
        # запись той же системы в поле orchestrate; пустой объект = сброс в Auto.
        orch_tiers: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for system_key, values in orch_values.items():
            if "tiers" in values:
                # tiers сшивки с flat не смешиваются: плоская часть решает
                # systems-запись ниже, tiers живёт отдельным явным слоем.
                orch_tiers[system_key] = {
                    name: dict(tier_values)
                    for name, tier_values in values["tiers"].items()
                }
            flat_values = {k: v for k, v in values.items() if k != "tiers"}
            model_key = values.get("model_key")
            if flat_values and model_key:
                systems[system_key] = TargetPreference.from_dict(
                    {"mode": "manual", "model_key": model_key, "effort": values.get("effort")},
                    where=f"tool_settings['{system_key}']['{LEGACY_ORCHESTRATE_TOOL}']",
                )
            elif flat_values or not values:
                # Пустой объект целиком = сброс; плоская часть без модели
                # (напр. только effort) — прежняя семантика сброса в Auto.
                # Запись только с tiers плоскую systems-запись не трогает:
                # tier без своей записи наследует её как легаси-flat.
                systems.pop(system_key, None)
        return cls(
            targets=targets,
            orchestrate_systems=systems,
            orchestrate_fallback=fallback,
            tool_settings=generic,
            orchestrate_tiers=orch_tiers,
        )

    @staticmethod
    def _parse_orchestrate(raw: Any) -> Tuple[Dict[str, TargetPreference], Optional[TargetPreference]]:
        """Три формы orchestrate: легаси-синглтон, каноническая и plain-карта."""
        if raw is None:
            return {}, None
        if not isinstance(raw, dict):
            raise ModelPreferenceError("orchestrate must be an object")
        if "mode" in raw:
            # Старая запись одним объектом: глобальный fallback, как работала раньше.
            return {}, TargetPreference.from_dict(raw, where="orchestrate")
        if "systems" in raw or "fallback" in raw:
            unknown = sorted(set(raw) - {"systems", "fallback"})
            if unknown:
                raise ModelPreferenceError(f"Unknown orchestrate fields: {', '.join(unknown)}")
            raw_systems = raw.get("systems") or {}
            if not isinstance(raw_systems, dict):
                raise ModelPreferenceError("orchestrate.systems must be an object")
            systems: Dict[str, TargetPreference] = {}
            for system_key, entry_raw in raw_systems.items():
                if not isinstance(system_key, str) or not system_key:
                    raise ModelPreferenceError("orchestrate.systems keys must be system keys")
                systems[system_key] = TargetPreference.from_dict(
                    entry_raw, where=f"orchestrate['{system_key}']"
                )
            raw_fallback = raw.get("fallback")
            fallback = (
                TargetPreference.from_dict(raw_fallback, where="orchestrate.fallback")
                if raw_fallback is not None
                else None
            )
            return systems, fallback
        # Plain-карта {system: entry} без обёртки.
        systems = {}
        for system_key, entry_raw in raw.items():
            if not isinstance(system_key, str) or not system_key:
                raise ModelPreferenceError("orchestrate keys must be system keys")
            systems[system_key] = TargetPreference.from_dict(
                entry_raw, where=f"orchestrate['{system_key}']"
            )
        return systems, None

    @staticmethod
    def _parse_tool_settings(
        raw: Any,
    ) -> Tuple[Dict[str, Dict[str, Dict[str, Any]]], Dict[str, Dict[str, Any]]]:
        """Форма: {system:{tool:{field:value}}}; None-значения = «не задано».

        Возвращает (generic-значения без легаси-инструмента, orchestrate-
        значения по системам как есть, включая пустой объект сброса).
        Семантику полей (kind/опции) проверяет PUT-слой по декларации.
        """
        if raw is None:
            return {}, {}
        if not isinstance(raw, dict):
            raise ModelPreferenceError("tool_settings must be an object")
        generic: Dict[str, Dict[str, Dict[str, Any]]] = {}
        orch_values: Dict[str, Dict[str, Any]] = {}
        for system_key, tools in raw.items():
            if not isinstance(system_key, str) or not system_key:
                raise ModelPreferenceError("tool_settings keys must be system keys")
            if not isinstance(tools, dict):
                raise ModelPreferenceError(f"tool_settings['{system_key}'] must be an object")
            for tool_key, values in tools.items():
                if not isinstance(tool_key, str) or not tool_key:
                    raise ModelPreferenceError("tool keys must be non-empty strings")
                if not isinstance(values, dict):
                    raise ModelPreferenceError(
                        f"tool_settings['{system_key}']['{tool_key}'] must be an object"
                    )
                cleaned: Dict[str, Any] = {}
                for field_name, value in values.items():
                    if not isinstance(field_name, str) or not field_name:
                        raise ModelPreferenceError("setting field names must be non-empty strings")
                    if value is not None:
                        cleaned[field_name] = value
                # Псевдо-поле tiers: {""|имя: {field: value}}. Форма строгая,
                # а имена tier/полей проверяет PUT-слой по декларации
                # инструмента (здесь конфига нет). Пустой {} сохраняется
                # как есть: это явный Auto, а не отсутствие записи.
                if "tiers" in cleaned:
                    tiers_raw = cleaned["tiers"]
                    where_tiers = f"tool_settings['{system_key}']['{tool_key}'].tiers"
                    if not isinstance(tiers_raw, dict):
                        raise ModelPreferenceError(f"{where_tiers} must be an object")
                    tiers_cleaned: Dict[str, Dict[str, Any]] = {}
                    for tier_name, tier_values in tiers_raw.items():
                        if not isinstance(tier_name, str):
                            raise ModelPreferenceError(f"{where_tiers} keys must be tier names")
                        if not isinstance(tier_values, dict):
                            raise ModelPreferenceError(
                                f"{where_tiers}['{tier_name}'] must be an object"
                            )
                        inner: Dict[str, Any] = {}
                        for inner_name, inner_value in tier_values.items():
                            if not isinstance(inner_name, str) or not inner_name:
                                raise ModelPreferenceError(
                                    f"{where_tiers}['{tier_name}'] field names must be non-empty strings"
                                )
                            if inner_value is not None:
                                inner[inner_name] = inner_value
                        tiers_cleaned[tier_name] = inner
                    cleaned["tiers"] = tiers_cleaned
                if tool_key == LEGACY_ORCHESTRATE_TOOL:
                    orch_values[system_key] = cleaned
                elif cleaned:
                    generic.setdefault(system_key, {})[tool_key] = cleaned
        return generic, orch_values

    def with_target(self, system_key: str, agent_key: str, entry: TargetPreference) -> "ModelPreferences":
        targets = {system: dict(agents) for system, agents in self.targets.items()}
        if entry.mode == "auto":
            agents = targets.get(system_key) or {}
            agents.pop(agent_key, None)
            if agents:
                targets[system_key] = agents
            else:
                targets.pop(system_key, None)
        else:
            targets.setdefault(system_key, {})[agent_key] = entry
        return ModelPreferences(
            targets=targets,
            orchestrate_systems=self.orchestrate_systems,
            orchestrate_fallback=self.orchestrate_fallback,
            tool_settings=self.tool_settings,
            orchestrate_tiers=self.orchestrate_tiers,
        )

    def with_orchestrate(
        self, entry: TargetPreference, system_key: Optional[str] = None
    ) -> "ModelPreferences":
        """Запись orchestrate: с системой — только её; без — легаси-fallback."""
        if system_key:
            systems = dict(self.orchestrate_systems)
            systems[system_key] = entry
            return ModelPreferences(
                targets=self.targets,
                orchestrate_systems=systems,
                orchestrate_fallback=self.orchestrate_fallback,
                tool_settings=self.tool_settings,
                orchestrate_tiers=self.orchestrate_tiers,
            )
        return ModelPreferences(
            targets=self.targets,
            orchestrate_systems=self.orchestrate_systems,
            orchestrate_fallback=entry,
            tool_settings=self.tool_settings,
            orchestrate_tiers=self.orchestrate_tiers,
        )

def default_preferences() -> ModelPreferences:
    return ModelPreferences()


def stored_preferences(metadata: Mapping[str, Any]) -> ModelPreferences:
    """Предпочтения из метаданных чата; отсутствие — пустая карта, порча — отказ."""
    raw = (metadata or {}).get(KEY)
    if raw is None:
        return default_preferences()
    return ModelPreferences.from_dict(raw)


def preferences_revision(preferences: Mapping[str, Any]) -> str:
    """CAS-отпечаток формы карты для GET/PUT диалога настроек чата."""
    canonical = json.dumps(preferences, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def selection_snapshot(
    preferences: ModelPreferences,
    *,
    system_key: Optional[str] = None,
    agent_key: Optional[str] = None,
    chain: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Снимок выбора пункта очереди: маршрут, копия карты и порядок цепочки.

    Карта копируется целиком: пара назначения может определиться только
    роутингом при оживлении, а выбор применяется по снимку, не по текущим
    настройкам чата. ``chain`` — порядок Auto-цепочки пары, зафиксированный
    на приёме (None — пара на приёме неизвестна, порядок возьмётся при
    выполнении по текущему конфигу); членство и права перепроверяются при
    выполнении по снимку порядка, а не молча по новой цепочке.
    """
    return {
        "system_key": system_key or None,
        "agent_key": agent_key or None,
        "model_preferences": preferences.to_dict(),
        "chain": list(chain) if chain is not None else None,
    }


def snapshot_chain(selection: Any) -> Optional[List[str]]:
    """Зафиксированный порядок цепочки снимка; None — снимка цепочки нет (легаси)."""
    if not isinstance(selection, dict):
        return None
    raw = selection.get("chain")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        return None
    return [key for key in raw if isinstance(key, str) and key]


def preferences_from_snapshot(selection: Any) -> Optional[ModelPreferences]:
    """Карта из снимка очереди; None — у снимка её нет (легаси-пункт)."""
    if not isinstance(selection, dict):
        return None
    raw = selection.get("model_preferences")
    if raw is None:
        return None
    return ModelPreferences.from_dict(raw)


def snapshot_target(selection: Any) -> Tuple[Optional[str], Optional[str]]:
    """(system_key, agent_key) из снимка очереди; (None, None) у легаси."""
    if not isinstance(selection, dict):
        return (None, None)
    system_key = selection.get("system_key")
    agent_key = selection.get("agent_key")
    return (
        system_key if isinstance(system_key, str) and system_key else None,
        agent_key if isinstance(agent_key, str) and agent_key else None,
    )


# -- каталог и effort ----------------------------------------------------------


def spec_dict(spec: Any) -> Dict[str, Any]:
    """Спецификация модели как словарь: из словаря каталога или объекта конфига."""
    if isinstance(spec, Mapping):
        return dict(spec)
    dump = getattr(spec, "model_dump", None)
    if callable(dump):
        try:
            value = dump(exclude_none=True)
        except TypeError:
            value = dump()
        return dict(value) if isinstance(value, Mapping) else {}
    return {}


def _reasoning(spec: Mapping[str, Any]) -> Dict[str, Any]:
    reasoning = spec.get("reasoning")
    return dict(reasoning) if isinstance(reasoning, Mapping) else {}


def spec_effort(spec: Any) -> Optional[str]:
    effort = _reasoning(spec_dict(spec)).get("effort")
    return effort if isinstance(effort, str) and effort else None


def spec_reasoning_disabled(spec: Any) -> bool:
    return _reasoning(spec_dict(spec)).get("enabled") is False


def _same_gateway(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Один шлюзовый продукт: общий name и provider."""
    return (
        bool(left.get("name"))
        and left.get("name") == right.get("name")
        and left.get("provider") == right.get("provider")
    )


def efforts_for(catalog: Mapping[str, Any], model_key: str) -> List[str]:
    """Меню усилий ключа: усилия вариант-ключей того же продукта.

    Без вариант-усилий — канонический список (override допустим сервером);
    у ключа с reasoning.enabled: false усилий нет.
    """
    if model_key not in catalog:
        raise ModelPreferenceError(f"Unknown model '{model_key}' for this server")
    mine = spec_dict(catalog[model_key])
    if spec_reasoning_disabled(mine):
        return []
    known = {
        effort
        for spec in catalog.values()
        if _same_gateway(spec_dict(spec), mine)
        for effort in [spec_effort(spec)]
        if effort in EFFORTS
    }
    if not known:
        return list(EFFORTS)
    return [effort for effort in EFFORTS if effort in known]


def resolve_manual(
    catalog: Mapping[str, Any], entry: TargetPreference
) -> Tuple[str, Optional[str]]:
    """(ключ запуска, применённое усилие) для strict-manual записи.

    Усилие сначала ищется среди вариант-ключей каталога; без варианта ключ
    остаётся выбранным, усилие уходит override в настройки кандидата.
    effort=None — каталожное усилие ключа.
    """
    if not entry.manual:
        raise ModelPreferenceError("An auto choice has no manual model to resolve")
    key = entry.model_key or ""
    if key not in catalog:
        raise ModelPreferenceError(f"Unknown model '{key}' for this server")
    mine = spec_dict(catalog[key])
    catalog_effort = spec_effort(mine)
    if entry.effort is None:
        return key, catalog_effort
    if spec_reasoning_disabled(mine):
        raise ModelPreferenceError(f"Model '{key}' does not take a reasoning effort")
    if catalog_effort == entry.effort:
        return key, entry.effort
    variants = sorted(
        name
        for name, spec in catalog.items()
        if _same_gateway(spec_dict(spec), mine) and spec_effort(spec) == entry.effort
    )
    if variants:
        return variants[0], entry.effort
    return key, entry.effort


def validate_against_catalog(catalog: Mapping[str, Any], entry: TargetPreference) -> None:
    """Запись обязана разрешаться в предложенном каталоге."""
    if entry.manual:
        resolve_manual(catalog, entry)
