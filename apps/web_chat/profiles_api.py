"""HTTP-контракт профилей моделей: GET/PUT /api/model-profiles.

Модуль намеренно не зависит от server.py: сервер подключает его одной
строкой ``register_model_profile_routes(api, self.current_space)``.
Изменения хранятся вне workspace агентов и не содержат секретов
(core.model_profiles).
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, status
from fastapi.responses import JSONResponse

from core.model_profiles import ProfileError, ProfilePermissionError


def register_model_profile_routes(
    router: APIRouter,
    current_space: Callable[..., Any],
    current_user: Optional[Callable[..., Any]] = None,
) -> None:
    """Зарегистрировать GET/PUT /api/model-profiles в переданном APIRouter.

    ``current_space`` — зависимость FastAPI, возвращающая UserSpace текущего
    пользователя. ``current_user`` оставлен для совместимости с другими
    *_api-модулями; права администратора берутся из пространства (space.admin).
    """

    def _admin(space: Any) -> bool:
        return bool(getattr(space, "admin", False))

    @router.get("/api/model-profiles")
    async def get_model_profiles(space: Any = Depends(current_space)) -> JSONResponse:
        try:
            service = space.model_profile_service()
            return JSONResponse(service.snapshot(admin=_admin(space)))
        except ProfileError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from None

    @router.put("/api/model-profiles")
    async def put_model_profiles(
        payload: Any = Body(default_factory=dict),
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Тело запроса должно быть JSON-объектом",
            )
        try:
            service = space.model_profile_service()
            result = service.update(payload, admin=_admin(space))
            sync = getattr(space, "sync_model_profiles", None)
            if callable(sync):
                sync()
            return JSONResponse(result)
        except ProfilePermissionError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
            ) from None
        except ProfileError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from None
