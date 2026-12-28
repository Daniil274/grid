"""Immutable snapshot of a project's instructions for one root turn.

Хост (web_chat.space) собирает снимок из опубликованных активных правил
реестра по доверенной привязке корневого чата; фабрика берёт его один раз
на ход, кладёт в ``GridRunContext`` и компилирует из него секцию промпта
корня. Дочерние запуски внутри дерева хода получают тот же объект (пин),
но компилируют только правила, чья явная аудитория (``delivery_systems``)
содержит ключ системы этого дочернего запуска: владелец выбирает
конкретные системы, allow-all по умолчанию нет. Правила без аудитории —
в том числе все старые и legacy — остаются только у корня и аудиторию
не расширяют; прежний boolean opt-in в список не превращается (неизвестно,
к каким системам он относился, поэтому сужаем до «только корень»).

Снимок не пишется ни в память, ни в историю, ни в debug/metadata: в
промпт он попадает только откомпилированной секцией с ``redact_in_debug``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable, Optional

_ORIGINS = ("user", "agent")

#: Токены, которые нельзя трактовать как «все системы»: аудитория — только
#: явный список конкретных ключей систем.
_WILDCARDS = frozenset({"*", "all"})


def _clean_delivery_systems(value: Any) -> tuple[str, ...]:
    """Нормализовать аудиторию правила: строки-ключи, без дублей и wildcard.

    ``None`` — пустая аудитория. Строка вместо списка — ошибка типа:
    обязана быть явной последовательностью ключей, иначе одна строка
    развалилась бы на символы.
    """
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        raise TypeError("delivery_systems must be a list of system keys")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise TypeError("delivery_systems entries must be text")
        key = item.strip()
        if not key:
            continue
        if key.casefold() in _WILDCARDS:
            raise ValueError(f"wildcard delivery system is not allowed: {item!r}")
        if key not in seen:
            seen.add(key)
            cleaned.append(key)
    return tuple(cleaned)


def _stored_delivery_systems(value: Any) -> list[str]:
    """Аудитория из хранилища/словаря: битое и wildcard сужаем, а не расширяем."""
    try:
        return list(_clean_delivery_systems(value))
    except (TypeError, ValueError):
        return []


@dataclass(frozen=True, repr=False)
class ProjectInstructionRule:
    """Одно опубликованное активное правило в снимке (неизменяемо)."""

    content: str
    origin: str = "user"
    id: str = ""
    title: str = ""
    section_id: Optional[str] = None
    # Явная аудитория владельца: конкретные ключи систем, которым правило
    # можно отдавать дочерним запускам. Пусто (по умолчанию) — только корень.
    delivery_systems: Iterable[str] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.content, str):
            raise TypeError("rule content must be text")
        if self.origin not in _ORIGINS:
            raise ValueError(f"unknown rule origin: {self.origin!r}")
        object.__setattr__(
            self, "delivery_systems", _clean_delivery_systems(self.delivery_systems)
        )

    def __repr__(self) -> str:
        # Текст правила в диагностику не пишем: только метаданные и длину.
        return (
            f"ProjectInstructionRule(id={self.id!r}, origin={self.origin!r}, "
            f"delivery_systems={self.delivery_systems!r}, chars={len(self.content)})"
        )

    def delivers_to(self, system_key: Optional[str]) -> bool:
        """Правило адресовано этой системе (неизвестная система — никогда)."""
        return bool(system_key) and system_key in self.delivery_systems


@dataclass(frozen=True, repr=False)
class ProjectInstructionsSnapshot:
    """Снимок инструкций проекта на корневой ход: ревизия и правила запиннены."""

    project_id: str = ""
    revision: Optional[int] = None
    rules: Iterable[ProjectInstructionRule] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", tuple(self.rules))
        revision = self.revision
        if isinstance(revision, bool) or not isinstance(revision, int):
            try:
                revision = int(revision) if str(revision).strip().isdigit() else None
            except (TypeError, ValueError):
                revision = None
            object.__setattr__(self, "revision", revision)
        if not isinstance(self.project_id, str):
            object.__setattr__(self, "project_id", str(self.project_id or ""))

    def __repr__(self) -> str:
        # Без текста правил: снимок может попасть в лог через контекст хода.
        return (
            f"ProjectInstructionsSnapshot(project_id={self.project_id!r}, "
            f"revision={self.revision!r}, rules={len(self.rules)}, "
            f"delivery_rules={sum(1 for rule in self.rules if rule.delivery_systems)})"
        )

    def rules_for_system(
        self, system_key: Optional[str]
    ) -> tuple[ProjectInstructionRule, ...]:
        """Правила с явной аудиторией этой системы: только они уходят её детям."""
        if not system_key:
            return ()
        return tuple(rule for rule in self.rules if system_key in rule.delivery_systems)

    def narrowed_for_system(
        self, system_key: Optional[str]
    ) -> Optional["ProjectInstructionsSnapshot"]:
        """Суженный снимок одной системы: только её правила, аудитория — она одна.

        Для межсистемной границы (broker): новый объект с подмножеством
        правил, чья явная аудитория содержит *system_key*, и у каждого
        правила аудитория переписана в ровно эту систему. Чужие правила
        физически отсутствуют, поэтому любой потомок этого снимка (пусть
        даже компиляция пойдёт через ``render_root``) не расширит выборку:
        повторное сужение другой системой даёт ``None``, той же — тот же
        набор. Нет ни одного разрешённого правила — ``None`` (deny-by-default).
        """
        if not system_key:
            return None
        rules = tuple(
            replace(rule, delivery_systems=(system_key,))
            for rule in self.rules
            if system_key in rule.delivery_systems
        )
        if not rules:
            return None
        return ProjectInstructionsSnapshot(
            project_id=self.project_id, revision=self.revision, rules=rules
        )

    @property
    def is_empty(self) -> bool:
        return not self.rules

    def render(
        self,
        *,
        for_children: bool = False,
        system_key: Optional[str] = None,
    ) -> Optional[str]:
        """Единая компиляция снимка в секцию промпта.

        Корень видит все активные правила (формат прежней секции хода);
        дочерний запуск — только правила, адресованные именно его системе.
        Пустая выборка — ``None``: секцию в промпт не добавляем вовсе.
        """
        rules = self.rules_for_system(system_key) if for_children else self.rules
        parts = []
        for origin, heading in (
            ("user", "Инструкции владельца проекта:"),
            ("agent", "Инструкции агента проекта:"),
        ):
            # Блок собирается как раньше: тексты через пустую строку,
            # полоса по краям — только у всего блока.
            block = "\n\n".join(rule.content for rule in rules if rule.origin == origin)
            if block.strip():
                parts.append(f"{heading}\n{block.strip()}")
        if not parts:
            return None
        revision_line = f"Ревизия: {self.revision}\n" if self.revision is not None else ""
        prefix = "Блок владельца приоритетнее агентского при противоречии.\n\n" if len(parts) > 1 else ""
        return "## Инструкции проекта\n" + revision_line + prefix + "\n\n".join(parts)

    def render_root(self) -> Optional[str]:
        """Секция корневого хода: все правила снимка."""
        return self.render(for_children=False)

    def render_child(self, system_key: Optional[str] = None) -> Optional[str]:
        """Секция дочернего запуска: только правила аудитории его системы."""
        return self.render(for_children=True, system_key=system_key)


def _rule_from_dict(raw: Any) -> Optional[ProjectInstructionRule]:
    """Активное правило из словаря реестра; битые записи пропускаем молча."""
    if isinstance(raw, ProjectInstructionRule):
        return raw
    if not isinstance(raw, dict) or raw.get("enabled") is False:
        return None
    content = raw.get("content")
    origin = raw.get("origin") or "user"
    if not isinstance(content, str) or not content.strip() or origin not in _ORIGINS:
        return None
    section_id = raw.get("section_id")
    # Аудитория строгая: только явный список конкретных систем. Прежнее
    # поле apply_to_children не читаем — boolean нельзя честно развернуть
    # в список систем, а угадывать список значило бы расширить аудиторию.
    return ProjectInstructionRule(
        content=content,
        origin=origin,
        id=str(raw.get("id") or ""),
        title=str(raw.get("title") or ""),
        section_id=section_id if isinstance(section_id, str) and section_id else None,
        delivery_systems=tuple(_stored_delivery_systems(raw.get("delivery_systems"))),
    )


def coerce_snapshot(value: Any) -> Optional[ProjectInstructionsSnapshot]:
    """Привести вывод провайдера хоста к снимку (или ``None``, если снимка нет).

    Принимает сам снимок, структурированный словарь с ``rules`` (реестр)
    и прежний legacy-словарь ``{revision, user_text, agent_text}``: блоки
    становятся синтетическими правилами без аудитории — старая форма
    правила только корню. Любой другой вывод снимка не даёт, ход не падает.
    """
    if isinstance(value, ProjectInstructionsSnapshot):
        return value
    if not isinstance(value, dict):
        return None
    project_id = value.get("project_id")
    project_id = project_id if isinstance(project_id, str) else ""
    raw_rules = value.get("rules")
    if isinstance(raw_rules, (list, tuple)):
        rules = tuple(
            rule
            for rule in (_rule_from_dict(raw) for raw in raw_rules)
            if rule is not None
        )
        return ProjectInstructionsSnapshot(
            project_id=project_id, revision=value.get("revision"), rules=rules
        )
    user_text = value.get("user_text") or ""
    agent_text = value.get("agent_text") or ""
    if not isinstance(user_text, str) or not isinstance(agent_text, str):
        return None
    rules = []
    if user_text.strip():
        rules.append(ProjectInstructionRule(content=user_text, origin="user"))
    if agent_text.strip():
        rules.append(ProjectInstructionRule(content=agent_text, origin="agent"))
    return ProjectInstructionsSnapshot(
        project_id=project_id, revision=value.get("revision"), rules=tuple(rules)
    )


def snapshot_of_context(context: Any) -> Optional[ProjectInstructionsSnapshot]:
    """Снимок из контекста запуска, если он там настоящий (не заглушка)."""
    snapshot = getattr(context, "project_instructions_snapshot", None)
    return snapshot if isinstance(snapshot, ProjectInstructionsSnapshot) else None


def system_key_of_factory(factory: Any) -> Optional[str]:
    """Доверенный ключ системы фабрики (ставит только хост при сборке)."""
    for source in (factory,):
        for attr in ("system_key", "_system_access_key"):
            key = getattr(source, attr, None)
            if isinstance(key, str) and key:
                return key
    return None


def system_key_of_context(context: Any) -> Optional[str]:
    """Ключ системы запуска: явный в контексте, иначе фабрики контекста."""
    key = getattr(context, "system_key", None)
    if isinstance(key, str) and key:
        return key
    return system_key_of_factory(getattr(context, "factory", None))


def child_section_of_context(context: Any) -> Optional[str]:
    """Скомпилированная дочерняя секция из контекста призывающего запуска."""
    snapshot = snapshot_of_context(context)
    if snapshot is None:
        return None
    return snapshot.render_child(system_key_of_context(context))


def narrowed_snapshot_of_context(
    context: Any, system_key: Optional[str]
) -> Optional[ProjectInstructionsSnapshot]:
    """Суженный снимок контекста для системы *system_key* (или ``None``).

    Снимок берётся только настоящий (``snapshot_of_context``); без него
    и без разрешённых правил результата нет — новый снимок не изобретается.
    """
    snapshot = snapshot_of_context(context)
    return snapshot.narrowed_for_system(system_key) if snapshot is not None else None


def append_section(instructions: Optional[str], section: Optional[str]) -> str:
    """Дочерняя секция в инструкции агента: без секции текст не трогаем."""
    if not section:
        return instructions or ""
    base = (instructions or "").strip()
    return f"{base}\n\n{section}" if base else section
