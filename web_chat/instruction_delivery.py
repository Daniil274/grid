"""Наблюдаемость фактической доставки инструкций проекта (только метаданные).

События сюда пишет хост-приёмник фабрик (``UserSpace`` ставит его как
``project_instructions_delivery_sink``, рядом с доверенной привязкой снимка)
в момент реального Runner-вызова запуска: событие фиксирует включение секции
инструкций в ``agent.instructions`` именно этого запроса, а не соблюдение
правил моделью. Содержания правил, их заголовков и id в событиях нет по
построению (``core.instruction_snapshot.build_delivery_event``): только
проект/ревизия, система-получатель, запуски (run/context), путь доставки,
счётчики включённых правил по происхождению и длина секции.

Хранилище — приватная SQLite рядом с базой инструкций пространства (файл
0600, каталог при создании 0700), вне рабочих каталогов агента. Читает его
только API владельца (``GET /api/projects/{id}/instruction-deliveries`` через
``current_space``); в общий трейс чата события не пишутся никогда.

Ограничения (см. также docs/ru/workspace.md#инструкции-проекта): отсутствие события —
не доказательство «не доставлено» (без снимка в контексте события нет вовсе);
файл метаданных не шифруется конвертом (в нём нет текстов — только id
запусков, ключи систем и счётчики), но права файла те же, что у базы
инструкций. На проект хранятся последние ``KEEP_PER_PROJECT`` событий.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from web_chat.project_instructions import (
    InstructionsNotFound,
    InstructionsUnavailable,
    InstructionsValidationError,
    db_path,
)

logger = logging.getLogger("grid.web_chat.instruction_delivery")

#: Файл базы событий доставки пространства (рядом с инструкциями).
DB_NAME = "project_instruction_deliveries.sqlite"

#: Сколько событий держать на проект: диагностика последних запусков, а не архив.
KEEP_PER_PROJECT = 1000

#: Потолок одного читаемого батча API.
MAX_LIMIT = 500

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL,
        payload TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS deliveries_by_project ON deliveries (project_id, id)",
)

#: Разрешённые поля события и их типы: всё, что не здесь, в хранилище не пишется
#: (даже если вызывающий прислал лишнее — это вторая линия после core).
_STRING_FIELDS = (
    "kind",
    "ts",
    "path",
    "project_id",
    "system_key",
    "agent_key",
    "context_id",
    "run_id",
    "parent_run_id",
    "reason",
)
_INT_FIELDS = (
    "rules_expected",
    "rules_included",
    "rules_user",
    "rules_agent",
    "section_chars",
)


def _get(space: Any, name: str) -> Any:
    """``getattr`` пространства, не падающий на его свойствах/заглушках."""
    try:
        return getattr(space, name, None)
    except Exception:  # noqa: BLE001 - пространство обязано отвечать, а не падать
        return None


def delivery_db_path(space: Any) -> Optional[Path]:
    """Куда класть SQLite событий доставки этого пространства (``None`` — некуда).

    Тот же каталог, что у базы инструкций пространства (``db_path`` хоста
    уже вывел путь из-под workspace и проверил источники пространства):
    файл событий — сосед ``project_instructions.sqlite``.
    """
    base = db_path(space)
    if base is None:
        return None
    return base.parent / DB_NAME


@contextmanager
def _connect(path: Path, *, create: bool) -> Iterator[sqlite3.Connection]:
    parent_existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None, check_same_thread=False)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA busy_timeout = 5000")
        if create:
            for statement in _SCHEMA:
                conn.execute(statement)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        yield conn
    finally:
        conn.close()


def _clean_event(event: Any) -> Optional[Dict[str, Any]]:
    """Событие к записи: только разрешённые поля с приведёнными типами."""
    if not isinstance(event, dict):
        return None
    project_id = event.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        return None
    cleaned: Dict[str, Any] = {}
    for field in _STRING_FIELDS:
        value = event.get(field)
        cleaned[field] = value if isinstance(value, str) else ("" if value is None else str(value))
    revision = event.get("revision")
    cleaned["revision"] = (
        revision if isinstance(revision, int) and not isinstance(revision, bool) else None
    )
    attempt = event.get("attempt")
    cleaned["attempt"] = (
        attempt if isinstance(attempt, int) and not isinstance(attempt, bool) else None
    )
    cleaned["included"] = event.get("included") is True
    for field in _INT_FIELDS:
        value = event.get(field)
        cleaned[field] = (
            value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
        )
    return cleaned


def record_delivery(space: Any, event: Any) -> None:
    """Записать событие доставки в приватное хранилище пространства.

    Молча ничего не делает при негодном событии или отсутствии пути базы:
    наблюдаемость не должна ломать запуск, ради которого событие возникло
    (вызывающий хост дополнительно ловит исключения и пишет только их тип).
    """
    cleaned = _clean_event(event)
    if cleaned is None:
        return
    path = delivery_db_path(space)
    if path is None:
        return
    payload = json.dumps(cleaned, ensure_ascii=False, sort_keys=True)
    project_id = cleaned["project_id"]
    with _connect(path, create=True) as conn:
        conn.execute(
            "INSERT INTO deliveries (project_id, payload) VALUES (?, ?)",
            (project_id, payload),
        )
        # Удержание: только последние события проекта, хранилище не растёт бесконечно.
        conn.execute(
            """
            DELETE FROM deliveries
            WHERE project_id = ?
              AND id NOT IN (
                  SELECT id FROM deliveries
                  WHERE project_id = ? ORDER BY id DESC LIMIT ?
              )
            """,
            (project_id, project_id, KEEP_PER_PROJECT),
        )


def _require_project(space: Any, project_id: str) -> None:
    """Проект пространства или ошибка API: чужой id не виден (404, не 403)."""
    if not project_id or not isinstance(project_id, str):
        raise InstructionsValidationError("A project id is required")
    store = _get(space, "project_store")
    getter = getattr(store, "get", None) if store is not None else None
    if getter is None:
        raise InstructionsUnavailable("Instruction deliveries are unavailable: no project store")
    try:
        project = getter(project_id)
    except Exception as exc:  # noqa: BLE001 - магазин проектов недоступен
        raise InstructionsUnavailable(
            "Instruction deliveries are unavailable: no project store"
        ) from exc
    if project is None:
        raise InstructionsNotFound("Project not found")


def read_deliveries(space: Any, project_id: str, *, limit: int = 100) -> Dict[str, Any]:
    """Последние события доставки проекта (новые сверху), только для владельца.

    ``limit`` режется в ``[1, MAX_LIMIT]``; проект чужого пространства —
    :class:`InstructionsNotFound`, как в API инструкций.
    """
    _require_project(space, project_id)
    try:
        bounded = int(limit)
    except (TypeError, ValueError):
        bounded = 100
    bounded = max(1, min(bounded, MAX_LIMIT))
    path = delivery_db_path(space)
    if path is None:
        raise InstructionsUnavailable("Instruction deliveries are unavailable: no storage path")
    if not path.exists():
        return {"project_id": project_id, "deliveries": []}
    deliveries = []
    with _connect(path, create=False) as conn:
        rows = conn.execute(
            "SELECT payload FROM deliveries WHERE project_id = ? ORDER BY id DESC LIMIT ?",
            (project_id, bounded),
        ).fetchall()
    for (payload,) in rows:
        try:
            parsed = json.loads(payload)
        except (TypeError, ValueError):
            continue
        cleaned = _clean_event(parsed)
        if cleaned is not None:
            deliveries.append(cleaned)
    return {"project_id": project_id, "deliveries": deliveries}
