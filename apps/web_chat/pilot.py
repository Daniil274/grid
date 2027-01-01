"""Пилот: знакомство с интерфейсом и быстрые оценки ответов.

Модуль держит маленькое SQLite-хранилище рядом с остальными базами сервера:

* ``seen`` — кто уже прошёл пять слайдов знакомства;
* ``ratings`` — быстрые оценки ответов «+» / «−» (без отчётов и модерации).

Админская сводка собирает только счётчики и последние оценки. Никакого
текста сообщений и никаких секретов здесь нет: идентификаторы чата и
сообщения нужны лишь для того, чтобы одна оценка не задваивалась и
переключалась между «+» и «−».
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger("grid.web_chat.pilot")

#: Пять слайдов знакомства: короткие метаданные для API и проверок.
#: Сами SVG-иллюстрации живут в клиенте (web_chat/js/ui/pilot.js).
SLIDES: tuple[dict[str, str], ...] = (
    {
        "id": "projects",
        "title": "Проекты и инструкции",
        "summary": "Проект собирает чаты, файлы и своё пространство. Инструкции проекта — общий контекст для всех его чатов.",
    },
    {
        "id": "systems",
        "title": "Системы и субагенты",
        "summary": "Системы задают набор инструментов и агентов. Субагенты получают отдельную роль и возвращают результат в текущий чат.",
    },
    {
        "id": "paths",
        "title": "/workspace · /user · /project",
        "summary": "Рабочая папка чата — /workspace. Ваши файлы — /user, файлы проекта — /project; агент видит их как папки.",
    },
    {
        "id": "nodes",
        "title": "Ноды",
        "summary": "Ноды — это браузеры и компьютеры, на которых агент может работать. Подключённые устройства видны в разделе Devices.",
    },
    {
        "id": "models",
        "title": "Модели и размышления",
        "summary": "Модель и уровень размышлений выбираются прямо в композере. Длинные рассуждения сворачиваются, ответ остаётся на виду.",
    },
)

#: Максимальная длина идентификаторов, которые принимает API оценок.
_ID_LIMIT = 200


class PilotError(ValueError):
    """Некорректный запрос к пилоту; текст можно показать пользователю."""


class RatingIn(BaseModel):
    """Оценка ответа: +1 — нравится, −1 — не нравится, 0 — снять оценку."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    context_id: str = Field(alias="contextId", min_length=1, max_length=_ID_LIMIT)
    message_id: str = Field(alias="messageId", min_length=1, max_length=_ID_LIMIT)
    value: Any = 0

    @field_validator("value")
    @classmethod
    def _rating_value(cls, value: Any) -> int:
        if isinstance(value, str):
            text = value.strip().lower()
            if text in {"1", "+1", "up", "plus", "good", "+"}:
                return 1
            if text in {"-1", "−1", "down", "minus", "bad", "-", "−"}:
                return -1
            if text in {"0", "none", "clear", ""}:
                return 0
        if isinstance(value, bool):
            return 1 if value else -1
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError("Rating must be +1, -1 or 0.") from None
        if number not in (-1, 0, 1):
            raise ValueError("Rating must be +1, -1 or 0.")
        return number

    @field_validator("context_id", "message_id")
    @classmethod
    def _identifier(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("Identifier is required.")
        if len(text) > _ID_LIMIT:
            raise ValueError("Identifier is too long.")
        return text


class PilotStore:
    """SQLite-хранилище знакомства и оценок одного сервера.

    ``path=None`` открывает базу в памяти: так сервер без файла данных
    (например, в тестах) всё равно работает, просто ничего не переживает
    перезапуск.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            str(self.path) if self.path is not None else ":memory:",
            check_same_thread=False,
            isolation_level=None,
        )
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS pilot_seen (
                    user_id TEXT PRIMARY KEY,
                    seen_at REAL NOT NULL,
                    opens INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS pilot_ratings (
                    user_id TEXT NOT NULL,
                    context_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    value INTEGER NOT NULL CHECK(value IN (-1, 1)),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (user_id, context_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS pilot_ratings_by_user
                    ON pilot_ratings(user_id, context_id);
                """
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- знакомство ---------------------------------------------------------
    def seen(self, user_id: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM pilot_seen WHERE user_id = ? AND seen_at > 0", (str(user_id),)
            ).fetchone()
        return row is not None

    def mark_seen(self, user_id: str, *, opened: bool = False) -> bool:
        """Отметить знакомство пройденным; повторный вызов безвреден."""
        now = time.time()
        with self._lock:
            row = self._db.execute(
                "SELECT seen_at, opens FROM pilot_seen WHERE user_id = ?", (str(user_id),)
            ).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO pilot_seen (user_id, seen_at, opens) VALUES (?, ?, ?)",
                    (str(user_id), now, 1 if opened else 0),
                )
            else:
                if row["seen_at"] <= 0:
                    self._db.execute(
                        "UPDATE pilot_seen SET seen_at = ? WHERE user_id = ?", (now, str(user_id))
                    )
                if opened:
                    self._db.execute(
                        "UPDATE pilot_seen SET opens = opens + 1 WHERE user_id = ?", (str(user_id),)
                    )
        return True

    def mark_opened(self, user_id: str) -> None:
        """Учесть показ знакомства (повтор из More или первый показ)."""
        now = time.time()
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM pilot_seen WHERE user_id = ?", (str(user_id),)
            ).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO pilot_seen (user_id, seen_at, opens) VALUES (?, ?, 1)",
                    (str(user_id), 0.0),
                )
            else:
                self._db.execute(
                    "UPDATE pilot_seen SET opens = opens + 1 WHERE user_id = ?", (str(user_id),)
                )

    # -- оценки -------------------------------------------------------------
    def rate(self, user_id: str, context_id: str, message_id: str, value: int) -> int:
        """Поставить, изменить или снять оценку; вернуть итоговое значение."""
        now = time.time()
        uid = str(user_id)
        with self._lock:
            if value == 0:
                self._db.execute(
                    "DELETE FROM pilot_ratings WHERE user_id = ? AND context_id = ? AND message_id = ?",
                    (uid, context_id, message_id),
                )
                return 0
            if value not in (-1, 1):
                raise PilotError("Rating must be +1, -1 or 0.")
            self._db.execute(
                """
                INSERT INTO pilot_ratings
                    (user_id, context_id, message_id, value, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, context_id, message_id) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (uid, context_id, message_id, int(value), now, now),
            )
        return int(value)

    def ratings_for(self, user_id: str, context_id: str) -> Dict[str, int]:
        with self._lock:
            rows = self._db.execute(
                "SELECT message_id, value FROM pilot_ratings WHERE user_id = ? AND context_id = ?",
                (str(user_id), context_id),
            ).fetchall()
        return {str(row["message_id"]): int(row["value"]) for row in rows}

    def rating_of(self, user_id: str, context_id: str, message_id: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT value FROM pilot_ratings WHERE user_id = ? AND context_id = ? AND message_id = ?",
                (str(user_id), context_id, message_id),
            ).fetchone()
        return int(row["value"]) if row is not None else 0

    # -- сводка -------------------------------------------------------------
    def summary(self, *, recent: int = 50) -> dict[str, Any]:
        """Админская сводка пилота: сколько прошли, сколько и каких оценок."""
        limit = max(0, min(int(recent), 200))
        with self._lock:
            seen_row = self._db.execute(
                "SELECT COUNT(*) AS users, COALESCE(SUM(opens), 0) AS opens FROM pilot_seen WHERE seen_at > 0"
            ).fetchone()
            opened_row = self._db.execute(
                "SELECT COUNT(*) AS users FROM pilot_seen WHERE opens > 0"
            ).fetchone()
            ratings = self._db.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN value = 1 THEN 1 ELSE 0 END), 0) AS up,
                    COALESCE(SUM(CASE WHEN value = -1 THEN 1 ELSE 0 END), 0) AS down,
                    COUNT(*) AS total,
                    COUNT(DISTINCT user_id) AS users
                FROM pilot_ratings
                """
            ).fetchone()
            recent_rows = self._db.execute(
                """
                SELECT user_id, context_id, message_id, value, created_at, updated_at
                FROM pilot_ratings
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return {
            "ok": True,
            "slides": len(SLIDES),
            "tour": {
                "seen_users": int(seen_row["users"] or 0),
                "opened_users": int(opened_row["users"] or 0),
                "opens": int(seen_row["opens"] or 0),
            },
            "ratings": {
                "up": int(ratings["up"] or 0),
                "down": int(ratings["down"] or 0),
                "total": int(ratings["total"] or 0),
                "users": int(ratings["users"] or 0),
            },
            "recent": [
                {
                    "user_id": str(row["user_id"]),
                    "context_id": str(row["context_id"]),
                    "message_id": str(row["message_id"]),
                    "value": int(row["value"]),
                    "created_at": float(row["created_at"]),
                    "updated_at": float(row["updated_at"]),
                }
                for row in recent_rows
            ],
        }


def state_payload(store: PilotStore, user: Any) -> dict[str, Any]:
    """Состояние пилота для клиента: пройдено ли знакомство и список слайдов."""
    return {
        "seen": store.seen(user.id),
        "slides": [dict(slide) for slide in SLIDES],
        "is_admin": bool(getattr(user, "is_admin", False)),
    }


def register_pilot_routes(
    api: APIRouter,
    current_user: Callable[..., Any],
    store: PilotStore,
    admin: Optional[Callable[..., Any]] = None,
) -> None:
    """Подключить маршруты пилота к *api*.

    ``current_user`` — зависимость идентификации пользователя. ``admin`` —
    зависимость «только админ»; если не передана, берётся :func:`admins_only`.
    """
    if admin is None:
        from web_chat.identity import admins_only

        admin = admins_only(current_user)

    @api.get("/api/pilot")
    @api.get("/api/pilot/state")
    async def pilot_state(user: Any = Depends(current_user)) -> JSONResponse:
        return JSONResponse(state_payload(store, user), headers={"Cache-Control": "no-store"})

    @api.post("/api/pilot/seen")
    @api.post("/api/pilot/tour/seen")
    async def pilot_seen(user: Any = Depends(current_user)) -> JSONResponse:
        store.mark_seen(user.id)
        return JSONResponse({"ok": True, "seen": True})

    @api.post("/api/pilot/tour/opened")
    async def pilot_tour_opened(user: Any = Depends(current_user)) -> JSONResponse:
        store.mark_opened(user.id)
        return JSONResponse({"ok": True})

    @api.get("/api/pilot/ratings")
    async def pilot_ratings(
        context_id: Optional[str] = None,
        contextId: Optional[str] = None,  # noqa: N803 - совместимость с camelCase
        user: Any = Depends(current_user),
    ) -> JSONResponse:
        context = (context_id or contextId or "").strip()
        if not context:
            return JSONResponse({"context_id": "", "ratings": {}})
        return JSONResponse(
            {"context_id": context, "ratings": store.ratings_for(user.id, context)},
            headers={"Cache-Control": "no-store"},
        )

    @api.post("/api/pilot/rating")
    @api.post("/api/pilot/ratings")
    async def pilot_rate(body: RatingIn, user: Any = Depends(current_user)) -> JSONResponse:
        rating = store.rate(user.id, body.context_id, body.message_id, body.value)
        return JSONResponse(
            {
                "ok": True,
                "context_id": body.context_id,
                "message_id": body.message_id,
                "value": rating,
            }
        )

    @api.get("/api/pilot/summary", dependencies=[Depends(admin)])
    async def pilot_summary(recent: int = 50) -> JSONResponse:
        return JSONResponse(store.summary(recent=recent), headers={"Cache-Control": "no-store"})
