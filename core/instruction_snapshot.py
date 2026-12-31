"""Immutable snapshot of a project's instructions for one root turn.

Хост (web_chat.space) собирает снимок из опубликованных активных правил
реестра по доверенной привязке корневого чата; фабрика берёт его один раз
на ход, кладёт в ``GridRunContext`` и компилирует из него секцию промпта
корня. Все внутренние исполнители дерева хода (dynamic-агенты orchestrate,
configured-делегаты, вложенные потомки) получают весь активный снимок и
компилируют его как корень — независимо от ``delivery_systems``: это одна
доверенная ветка владельца, и правило проекта не должно теряться между
корнем и его внутренним исполнителем.

``delivery_systems`` — строгая аудитория только для межсистемной границы
(broker): снимок сужается до правил, чья явная аудитория содержит ключ
системы-получателя, и уже этот суженный снимок целиком (как корень) видят
все внутренние исполнители принявшей системы. Правила без аудитории — в
том числе все старые и legacy — через границу не уходят и аудиторию не
расширяют; прежний boolean opt-in в список не превращается.

Снимок не пишется ни в память, ни в историю, ни в debug/metadata: в
промпт он попадает только откомпилированной секцией с ``redact_in_debug``.
"""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

logger = logging.getLogger("grid.project_instruction_delivery")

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
        """Правила с явной аудиторией этой системы: фильтр межсистемной границы."""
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

        Корень и все внутренние исполнители видят все правила активного
        снимка (формат прежней секции хода). ``for_children`` — низкоуровневый
        фильтр явной аудитории для межсистемной границы; внутри системы
        снимок уже сужен брокером и компилируется как корень. Пустая
        выборка — ``None``: секцию в промпт не добавляем вовсе.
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
        """Секция с фильтром явной аудитории (межсистемная граница/legacy)."""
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


def intersect_current_audience(
    snapshot: Optional[ProjectInstructionsSnapshot],
    system_key: Optional[str],
    audience_fn: Any,
) -> Optional[ProjectInstructionsSnapshot]:
    """Монотонное пересечение снимка с актуальной аудиторией правил.

    *audience_fn* — host-проверка ``(project_id, rule_id) -> системы | None``:
    правило остаётся только если его актуальная аудитория всё ещё содержит
    *system_key*. ``None``/исключение/нет проекта — правило уходит
    (fail-closed). Без *audience_fn* снимок возвращается как есть: это
    чистый пересчёт пина, решение о fail-closed принимает вызывающий
    (см. ``refreshed_snapshot_of_context``). Ничего не убрано — возвращается
    тот же объект; правила только убираются, никогда не добавляются.
    """
    if snapshot is None or audience_fn is None or not system_key:
        return snapshot
    if not snapshot.project_id:
        return None
    kept = []
    for rule in snapshot.rules:
        try:
            current = audience_fn(snapshot.project_id, rule.id or "")
        except Exception:  # noqa: BLE001 - актуальность не проверить: правило не уходит
            current = None
        if current is not None and system_key in current:
            kept.append(rule)
    if not kept:
        return None
    if len(kept) == len(snapshot.rules):
        return snapshot
    return ProjectInstructionsSnapshot(
        project_id=snapshot.project_id, revision=snapshot.revision, rules=tuple(kept)
    )


def refreshed_snapshot_of_context(
    context: Any, audience_fn: Any = None
) -> Optional[ProjectInstructionsSnapshot]:
    """Снимок контекста с перепроверкой актуальности — для broker-потомков.

    Обычный внутрисистемный пин не трогаем (контекст не межсистемный).
    Контекст делегированного запуска (``system_access_active``) — другой
    случай: snapshot пришёл через границу системы, и каждый *новый*
    запуск внутри принявшей системы обязан видеть только актуальную
    аудиторию. Host-checker берём из явного аргумента вызывающей фабрики
    или из фабрики контекста (ставит хост пространства); нет checker'а —
    fail-closed ``None``. Уже запущенные агенты этим не отзываются:
    перепроверка только перед новым запуском/компиляцией секции.
    Checker живёт на фабрике хоста, в снимок/контекст не встраивается и
    никуда не сериализуется.
    """
    snapshot = snapshot_of_context(context)
    if snapshot is None or not getattr(context, "system_access_active", False):
        return snapshot
    fn = audience_fn or getattr(
        getattr(context, "factory", None), "_project_instruction_audience", None)
    if fn is None:
        return None
    return intersect_current_audience(
        snapshot, system_key_of_context(context), fn)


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


def child_section_of_context(
    context: Any, audience_fn: Any = None
) -> Optional[str]:
    """Секция внутреннего исполнителя из контекста призывающего запуска.

    Внутренний исполнитель получает весь активный снимок как корень,
    независимо от ``delivery_systems``. Для межсистемного контекста снимок
    уже сужен брокером и пересекается с актуальной аудиторией на момент
    компиляции (отзыв во время подготовки агента виден); обычный пин — как
    есть. Имя сохранено для совместимости вызовов и тестов.
    """
    snapshot = refreshed_snapshot_of_context(context, audience_fn)
    if snapshot is None:
        return None
    return snapshot.render_root()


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


# Маркер «точная секция не проставлена»: различает отсутствие штампа на
# агенте собранном вне create_dynamic_agent и штамп «секции не было» (None).
_SECTION_NOT_STAMPED = object()


def replace_snapshot_section(
    instructions: Optional[str],
    old_snapshot: Optional[ProjectInstructionsSnapshot],
    new_snapshot: Optional[ProjectInstructionsSnapshot],
    system_key: Optional[str],
    *,
    old_section: Any = _SECTION_NOT_STAMPED,
) -> str:
    """Инструкции с child-секцией *new_snapshot* вместо старой формы.

    Старая форма — точная секция *old_section*, проставленная на агенте
    при сборке, а без штампа — формы *old_snapshot* (child своей системы,
    затем корневая). Секция добавлялась :func:`append_section` в конец,
    поэтому снимается только точный суффикс: базовый промпт подстроками
    не редактируется. Если старая форма нашлась не суффиксом, текст
    возвращается как есть (и свежая секция не добавляется) — такую
    пересборку вызывающий обязан делать от известного базового текста.
    Свежая секция приклеивается обычным способом; без свежего снимка
    текст остаётся без секции.
    """
    text = instructions or ""
    fresh = new_snapshot.render_root() if new_snapshot is not None else None
    if old_section is not _SECTION_NOT_STAMPED:
        candidates = [old_section] if old_section else []
    elif old_snapshot is not None:
        candidates = []
        for candidate in (old_snapshot.render_root(), old_snapshot.render_child(system_key)):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
    else:
        candidates = []
    for candidate in candidates:
        stripped = text.rstrip()
        if stripped.endswith(candidate):
            return append_section(stripped[:len(stripped) - len(candidate)], fresh)
        if candidate in text:
            return text
    return append_section(text, fresh)


# -- наблюдаемость фактической доставки -------------------------------------
#
# Событие описывает включение секции снимка именно в инструкции агента на
# момент запроса модели (Runner-вызов), а не соблюдение правил моделью:
# что модель сделала с текстом, наблюдаемость не знает и не утверждает.
# В событие попадают только метаданные пина и запуска — без содержаний,
# заголовков и id правил, — поэтому его можно писать в серверный лог и в
# владелецское хранилище, но не в общий трейс чата (туда оно не идёт вовсе).


def build_delivery_event(
    snapshot: Optional[ProjectInstructionsSnapshot],
    *,
    path: str,
    agent: Any = None,
    context: Any = None,
    agent_key: Optional[str] = None,
    prefer_root: bool = False,
    attempt: Optional[int] = None,
) -> Optional[dict]:
    """Метаданные включения снимка в запрос запуска (``None`` без снимка).

    Факт включения проверяется по факту: скомпилированная секция (корневая
    или дочерняя по системе запуска) должна буквально присутствовать в
    ``agent.instructions`` агента, которого вот-вот отдадут Runner. Снимок
    есть, а секции в инструкциях нет — ``included=False`` с причиной:
    ``no_applicable_rules`` (аудитория системы пуста) или
    ``section_not_in_instructions`` (секция собрана, но в запрос не попала).
    ``prefer_root`` выбирает ожидаемую форму секции; вторая форма тоже
    засчитывается, если именно она фактически в инструкциях (отчёт после
    лимита и суженный снимок брокера не различают формы).
    """
    if not isinstance(snapshot, ProjectInstructionsSnapshot):
        return None
    system_key = system_key_of_context(context)
    root_candidate = (snapshot.render_root(), snapshot.rules)
    child_candidate = (
        snapshot.render_child(system_key),
        snapshot.rules_for_system(system_key),
    )
    candidates = (
        (root_candidate, child_candidate) if prefer_root
        else (child_candidate, root_candidate)
    )
    instructions = getattr(agent, "instructions", None)
    if not isinstance(instructions, str):
        instructions = ""
    found_section: Optional[str] = None
    found_rules: tuple = ()
    for section, rules in candidates:
        if section and section in instructions:
            found_section, found_rules = section, rules
            break
    expected_section, expected_rules = candidates[0]
    if found_section is not None:
        reason = ""
    elif not expected_section:
        reason = "no_applicable_rules"
    else:
        reason = "section_not_in_instructions"
    return {
        "kind": "project_instructions_delivery",
        "ts": datetime.now(timezone.utc).isoformat(),
        "path": str(path or ""),
        "project_id": snapshot.project_id,
        "revision": snapshot.revision,
        "system_key": system_key or "",
        "agent_key": str(agent_key or getattr(agent, "name", "") or ""),
        "context_id": str(getattr(context, "context_id", "") or ""),
        "run_id": str(getattr(context, "run_id", "") or ""),
        "parent_run_id": str(getattr(context, "parent_run_id", "") or ""),
        "attempt": (
            attempt
            if isinstance(attempt, int) and not isinstance(attempt, bool)
            else None
        ),
        "included": found_section is not None,
        "reason": reason,
        "rules_expected": len(expected_rules),
        "rules_included": len(found_rules),
        "rules_user": sum(1 for rule in found_rules if rule.origin == "user"),
        "rules_agent": sum(1 for rule in found_rules if rule.origin == "agent"),
        "section_chars": len(found_section) if found_section is not None else 0,
    }


def _exc_name() -> str:
    """Имя активного исключения для лога без его текста (служебная мелочь)."""
    exc = sys.exc_info()[1]
    return type(exc).__name__ if exc is not None else "error"


def emit_delivery_event(holders: Any, event: Optional[dict]) -> None:
    """Отдать событие приёмнику хоста, а без него — в серверный лог.

    Приёмник ищется как ``project_instructions_delivery_sink`` у держателей
    по очереди (брокер: сначала фабрика получателя, затем фабрика
    вызывающего). Сбой приёмника запуск не ломает: в лог уходит только тип
    ошибки, а само событие — одной metadata-строкой выделенного логгера.
    Текстов правил в событии нет по построению (см. ``build_delivery_event``).
    """
    if not isinstance(event, dict):
        return
    if not isinstance(holders, (list, tuple)):
        holders = (holders,)
    for holder in holders:
        try:
            sink = getattr(holder, "project_instructions_delivery_sink", None)
        except Exception:  # noqa: BLE001 - держатель-заглушка не должен ронять запуск
            continue
        if not callable(sink):
            continue
        try:
            sink(dict(event))
            return
        except Exception:  # noqa: BLE001 - наблюдаемость не ломает запуск
            logger.warning(
                "Project instruction delivery sink failed (%s)",
                _exc_name(),
            )
    try:
        logger.info(
            "project_instructions_delivery %s",
            json.dumps(event, ensure_ascii=False, sort_keys=True),
        )
    except Exception:  # noqa: BLE001 - лог не должен ронять запуск
        pass


def record_instruction_delivery(
    holders: Any,
    snapshot: Optional[ProjectInstructionsSnapshot],
    *,
    path: str,
    agent: Any = None,
    context: Any = None,
    agent_key: Optional[str] = None,
    prefer_root: bool = False,
    attempt: Optional[int] = None,
) -> None:
    """Зафиксировать фактическую доставку в момент Runner-вызова запуска.

    Вызывается только там, где агент с его инструкциями действительно
    передаётся модели: на сборке агента события нет (init/preamble могли
    ещё отказать). Без снимка в контексте события нет вовсе — обычный
    запуск без проекта в диагностику не шумит. Никогда не бросает.
    """
    try:
        event = build_delivery_event(
            snapshot,
            path=path,
            agent=agent,
            context=context,
            agent_key=agent_key,
            prefer_root=prefer_root,
            attempt=attempt,
        )
    except Exception:  # noqa: BLE001 - наблюдаемость не ломает запуск
        logger.warning(
            "Project instruction delivery event failed (%s)", _exc_name()
        )
        return
    emit_delivery_event(holders, event)
