"""Immutable snapshot of a project's instructions for one root turn.

Хост (web_chat.space) собирает снимок из опубликованных активных правил
реестра по доверенной привязке корневого чата; фабрика берёт его один раз
на ход, кладёт в ``GridRunContext`` и компилирует из него секцию промпта
корня. Дочерние запуски внутри дерева хода получают тот же объект (пин),
но компилируют только правила с явным opt-in в дочернюю доставку
(``apply_to_children``): правила без него — в том числе все старые и
legacy — остаются только у корня и аудиторию не расширяют.

Снимок не пишется ни в память, ни в историю, ни в debug/metadata: в
промпт он попадает только откомпилированной секцией с ``redact_in_debug``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

_ORIGINS = ("user", "agent")


@dataclass(frozen=True, repr=False)
class ProjectInstructionRule:
    """Одно опубликованное активное правило в снимке (неизменяемо)."""

    content: str
    origin: str = "user"
    id: str = ""
    title: str = ""
    section_id: Optional[str] = None
    # Явный opt-in владельца: правило можно отдавать дочерним запускам
    # внутри дерева хода. По умолчанию False — старые правила корня.
    apply_to_children: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.content, str):
            raise TypeError("rule content must be text")
        if self.origin not in _ORIGINS:
            raise ValueError(f"unknown rule origin: {self.origin!r}")

    def __repr__(self) -> str:
        # Текст правила в диагностику не пишем: только метаданные и длину.
        return (
            f"ProjectInstructionRule(id={self.id!r}, origin={self.origin!r}, "
            f"apply_to_children={self.apply_to_children!r}, chars={len(self.content)})"
        )


@dataclass(frozen=True, repr=False)
class ProjectInstructionsSnapshot:
    """Снимок инструкций проекта на корневой ход: ревизия и правила пинованны."""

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
            f"child_rules={len(self.child_rules)})"
        )

    @property
    def child_rules(self) -> tuple[ProjectInstructionRule, ...]:
        """Правила с явным opt-in: только они уходят дочерним запускам."""
        return tuple(rule for rule in self.rules if rule.apply_to_children)

    @property
    def is_empty(self) -> bool:
        return not self.rules

    def render(self, *, for_children: bool = False) -> Optional[str]:
        """Единая компиляция снимка в секцию промпта.

        Корень видит все активные правила (формат прежней секции хода);
        дочерний запуск — только opt-in правила. Пустая выборка — ``None``:
        секцию в промпт не добавляем вовсе.
        """
        rules = self.child_rules if for_children else self.rules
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

    def render_child(self) -> Optional[str]:
        """Секция дочернего запуска: только правила с явным opt-in."""
        return self.render(for_children=True)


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
    return ProjectInstructionRule(
        content=content,
        origin=origin,
        id=str(raw.get("id") or ""),
        title=str(raw.get("title") or ""),
        section_id=section_id if isinstance(section_id, str) and section_id else None,
        # Opt-in строгий: только явный True расширяет аудиторию.
        apply_to_children=raw.get("apply_to_children") is True,
    )


def coerce_snapshot(value: Any) -> Optional[ProjectInstructionsSnapshot]:
    """Привести вывод провайдера хоста к снимку (или ``None``, если снимка нет).

    Принимает сам снимок, структурированный словарь с ``rules`` (реестр)
    и прежний legacy-словарь ``{revision, user_text, agent_text}``: блоки
    становятся синтетическими правилами без opt-in — старая форма правила
    только корню. Любой другой вывод снимка не даёт, ход не падает.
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


def child_section_of_context(context: Any) -> Optional[str]:
    """Скомпилированная дочерняя секция из контекста призывающего запуска."""
    snapshot = snapshot_of_context(context)
    return snapshot.render_child() if snapshot is not None else None


def append_section(instructions: Optional[str], section: Optional[str]) -> str:
    """Дочерняя секция в инструкции агента: без секции текст не трогаем."""
    if not section:
        return instructions or ""
    base = (instructions or "").strip()
    return f"{base}\n\n{section}" if base else section
