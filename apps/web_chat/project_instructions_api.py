"""API инструкций проекта для владельца: два блока, предложения, история.

``GET  /api/projects/{project_id}/instructions``
``POST /api/projects/{project_id}/instructions`` — тело
``{base_revision, action, user_text?, proposal_id?, target_revision?}``,
где ``action`` — ``save`` (только пользовательский блок), ``accept`` /
``reject`` (предложение агента), ``restore`` (откат к ревизии новой
ревизией). Ответ — полное состояние; хранилище и правила CAS живут в
:mod:`web_chat.project_instructions`.

Роуты действуют только в пространстве идентифицированного владельца
(``current_space``): чужой ``project_id`` в чужом пространстве не виден и
отвечает 404, гостевые/публичные ссылки сюда не ведут.
"""

from __future__ import annotations

import logging
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from web_chat.project_instructions import (
    InstructionsArchived,
    InstructionsConflict,
    InstructionsError,
    InstructionsNotFound,
    InstructionsUnavailable,
    InstructionsValidationError,
    ProposalNotFound,
    apply_action,
    is_available,
    read_state,
)
from web_chat.instruction_registry import UNSET, apply_registry_action, read_registry
from web_chat.instruction_delivery import read_deliveries

logger = logging.getLogger("grid.web_chat.project_instructions_api")

__all__ = [
    "InstructionsActionRequest",
    "ProjectInstructionsActionRequest",
    "InstructionRegistryRequest",
    "register_project_instructions_routes",
    "register_instructions_routes",
    "register_project_instruction_routes",
    "is_available",
]


class InstructionsActionRequest(BaseModel):
    """Одно действие над инструкциями проекта.

    ``base_revision`` обязателен у всех действий: это CAS, устаревшая
    ревизия получает 409 и ничего не меняет. Поля по действию: ``save`` —
    ``user_text``; ``accept``/``reject`` — ``proposal_id``; ``restore`` —
    ``target_revision``. ``agent_text`` здесь нет намеренно: агентский блок
    меняется только утверждением предложения целиком.
    """

    base_revision: int = Field(ge=0)
    action: Literal["save", "accept", "reject", "restore"]
    user_text: Optional[str] = None
    proposal_id: Optional[str] = None
    target_revision: Optional[int] = Field(default=None, ge=0)


#: Совместимое имя схемы (проект — в пути, а не в теле).
ProjectInstructionsActionRequest = InstructionsActionRequest


class InstructionRegistryRequest(BaseModel):
    """Одно действие над реестром правил проекта.

    ``section_id`` различает «не передан» (у update — без изменения) и явный
    ``null`` («Общие»); остальные пропущенные поля у ``update_rule`` не
    меняют правило. ``agent_text`` здесь нет: точечно агентское правило
    меняется только утверждением предложения.
    """

    base_revision: int = Field(ge=0)
    action: Literal[
        "create_rule", "update_rule", "create_section", "accept", "reject", "restore_rule"
    ]
    rule_id: Optional[str] = None
    section_id: Optional[str] = None
    title: Optional[str] = None
    content: Optional[str] = None
    enabled: Optional[bool] = None
    # Системы межсистемной передачи правила: конкретные ключи чужих систем.
    # Пусто при создании / не передано при обновлении — правило не передаётся
    # ни в одну другую систему; внутренние исполнители получают все
    # опубликованные активные правила независимо от этого списка.
    # Wildcard реестр отклоняет.
    delivery_systems: Optional[list[str]] = None
    proposal_id: Optional[str] = None
    history_id: Optional[str] = None


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ProposalNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, InstructionsNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (InstructionsArchived, InstructionsConflict)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, InstructionsUnavailable):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, (InstructionsValidationError, InstructionsError)):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


def register_project_instructions_routes(api: APIRouter, current_space: Any) -> None:
    """Подключить инструкции проекта к *api*; каждое действие — от владельца."""
    if not callable(current_space):
        raise TypeError("current_space dependency is required")

    @api.get("/api/projects/{project_id}/instructions")
    async def get_project_instructions(
        project_id: str, space: Any = Depends(current_space)
    ) -> JSONResponse:
        try:
            return JSONResponse(read_state(space, project_id))
        except Exception as exc:  # noqa: BLE001 - ошибки хранилища мапятся честно
            if isinstance(exc, InstructionsError):
                raise _http_error(exc) from None
            raise

    @api.get("/api/projects/{project_id}/instruction-deliveries")
    async def get_instruction_deliveries(
        project_id: str, limit: int = 100, space: Any = Depends(current_space)
    ) -> JSONResponse:
        """Метаданные фактической доставки инструкций: только владелец.

        События фиксируют включение секции в запрос запуска, а не соблюдение
        правил; текстов правил в ответе нет (см. web_chat.instruction_delivery).
        Чужой проект в этом пространстве — 404, как у инструкций.
        """
        try:
            return JSONResponse(read_deliveries(space, project_id, limit=limit))
        except Exception as exc:  # noqa: BLE001 - ошибки хранилища мапятся честно
            if isinstance(exc, InstructionsError):
                raise _http_error(exc) from None
            raise

    @api.post("/api/projects/{project_id}/instructions")
    async def act_on_project_instructions(
        project_id: str, body: InstructionsActionRequest, space: Any = Depends(current_space)
    ) -> JSONResponse:
        try:
            state = apply_action(
                space,
                project_id,
                action=body.action,
                base_revision=body.base_revision,
                user_text=body.user_text,
                proposal_id=body.proposal_id,
                target_revision=body.target_revision,
            )
        except Exception as exc:  # noqa: BLE001 - ошибки хранилища мапятся честно
            if isinstance(exc, InstructionsError):
                raise _http_error(exc) from None
            raise
        return JSONResponse(state)


    @api.get("/api/projects/{project_id}/instruction-registry")
    async def get_instruction_registry(
        project_id: str, space: Any = Depends(current_space)
    ) -> JSONResponse:
        try:
            return JSONResponse(read_registry(space, project_id))
        except Exception as exc:  # noqa: BLE001 - ошибки хранилища мапятся честно
            if isinstance(exc, InstructionsError):
                raise _http_error(exc) from None
            raise

    @api.post("/api/projects/{project_id}/instruction-registry")
    async def act_on_instruction_registry(
        project_id: str, body: InstructionRegistryRequest, space: Any = Depends(current_space)
    ) -> JSONResponse:
        section_id = body.section_id if "section_id" in body.model_fields_set else UNSET
        try:
            state = apply_registry_action(
                space,
                project_id,
                action=body.action,
                base_revision=body.base_revision,
                rule_id=body.rule_id,
                section_id=section_id,
                title=body.title,
                content=body.content,
                enabled=body.enabled,
                delivery_systems=body.delivery_systems,
                proposal_id=body.proposal_id,
                history_id=body.history_id,
            )
        except Exception as exc:  # noqa: BLE001 - ошибки хранилища мапятся честно
            if isinstance(exc, InstructionsError):
                raise _http_error(exc) from None
            raise
        return JSONResponse(state)


#: Короткий алиас для мест регистрации вне server.py.
register_instructions_routes = register_project_instructions_routes
register_project_instruction_routes = register_project_instructions_routes
