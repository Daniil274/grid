"""HTTP-контракт поиска: ``GET /api/chat/search`` только по своему space.

Маршрут получает ``current_space`` из сессии/аутентификации и никогда не
принимает user_id из запроса. Чужие/несуществующие проекты — 404, лимиты и
таймауты — 400/429/200 degraded по контракту.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from web_chat.search.service import RateLimitError, SearchService

logger = logging.getLogger("grid.web_chat.search.api")


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)


def _parse_datetime(value: Optional[str], *, end: bool = False) -> Optional[str]:
    if value is None or value == "":
        return None
    raw = value.strip()
    if not raw or len(raw) > 64:
        raise _bad("Invalid date filter")
    try:
        if len(raw) == 10:
            parsed = datetime.strptime(raw, "%Y-%m-%d")
            if end:
                return parsed.strftime("%Y-%m-%d") + "T23:59:59.999999"
            return parsed.strftime("%Y-%m-%d") + "T00:00:00"
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed.isoformat()
    except ValueError:
        raise _bad("Invalid date filter") from None


def _project_tree(space: Any, project_id: str) -> Set[str]:
    """Валидировать проект и собрать id его подпроектов (фильтр родителя)."""
    store = getattr(space, "project_store", None)
    if store is None:
        raise HTTPException(status_code=404, detail="Project not found")
    parent = store.get(project_id)
    if parent is None:
        raise HTTPException(status_code=404, detail="Project not found")
    allowed: Set[str] = {project_id}
    try:
        projects = list(store.list())
    except Exception:  # noqa: BLE001
        return allowed
    changed = True
    while changed:
        changed = False
        for project in projects:
            pid = getattr(project, "id", None)
            parent_id = getattr(project, "parent_id", None)
            if pid and parent_id in allowed and pid not in allowed:
                allowed.add(pid)
                changed = True
    return allowed


def register_search_routes(api: APIRouter, current_space: Callable[..., Any]) -> None:
    @api.get("/api/chat/search")
    async def chat_search(
        request: Request,
        q: str = Query(default=""),
        project_id: Optional[str] = Query(default=None),
        agent_key: Optional[str] = Query(default=None),
        date_from: Optional[str] = Query(default=None, alias="from"),
        date_to: Optional[str] = Query(default=None, alias="to"),
        role: Optional[str] = Query(default=None),
        limit: int = Query(default=20),
        offset: int = Query(default=0),
        mode: Optional[str] = Query(default=None),
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        service: Optional[SearchService] = getattr(space, "search", None)
        settings = getattr(service, "settings", None)
        max_query = int(getattr(settings, "max_query_chars", 512))
        max_results = int(getattr(settings, "max_results", 50))
        max_offset = int(getattr(settings, "max_offset", 200))

        if len(q) > max_query:
            raise _bad("Query is too long")
        if limit < 1 or limit > max_results:
            raise _bad(f"limit must be between 1 and {max_results}")
        if offset < 0 or offset > max_offset:
            raise _bad(f"offset must be between 0 and {max_offset}")
        if mode is not None and mode not in ("lexical", "hybrid"):
            raise _bad("mode must be 'lexical' or 'hybrid'")
        if role is not None and role not in ("user", "assistant"):
            raise _bad("role must be 'user' or 'assistant'")
        if agent_key is not None and len(agent_key) > 200:
            raise _bad("agent_key is too long")
        if project_id == "":
            project_id = None
        normalized_from = _parse_datetime(date_from, end=False)
        normalized_to = _parse_datetime(date_to, end=True)
        if normalized_from and normalized_to and normalized_from > normalized_to:
            raise _bad("from must not be after to")

        project_ids: Optional[Set[str]] = None
        if project_id:
            project_ids = _project_tree(space, project_id)

        if await request.is_disconnected():
            visibility = (
                service.visibility_stats()
                if service is not None
                else {"pending_jobs": 0, "pending_chats": 0, "deferred_limit": 0}
            )
            return JSONResponse({
                "query": q, "mode": mode or getattr(settings, "mode", "lexical"),
                "degraded": False, "degraded_reason": None, "indexing": False,
                "took_ms": 0.0, "results": [], "next_offset": None,
                **visibility,
            })

        if service is None:
            return self_fallback(space, q, settings, project_ids, agent_key,
                                 normalized_from, normalized_to, limit, offset, mode, role)

        try:
            timeout = max(0.05, float(getattr(settings, "query_timeout_ms", 1000)) / 1000.0 + 0.25)
            payload = await asyncio.wait_for(
                service.search(
                    q,
                    project_ids=project_ids,
                    agent_key=agent_key,
                    date_from=normalized_from,
                    date_to=normalized_to,
                    role=role,
                    limit=limit,
                    offset=offset,
                    mode=mode,
                ),
                timeout=timeout,
            )
        except RateLimitError as exc:
            raise HTTPException(
                status_code=429,
                detail="Too many search requests",
                headers={"Retry-After": str(exc.retry_after)},
            ) from None
        except asyncio.TimeoutError:
            visibility = service.visibility_stats()
            payload = {
                "query": q,
                "mode": mode or getattr(settings, "mode", "lexical"),
                "degraded": True,
                "degraded_reason": "model_timeout",
                "indexing": not getattr(service.indexer, "is_idle", True),
                "took_ms": float(getattr(settings, "query_timeout_ms", 1000)),
                "results": [],
                "next_offset": None,
                **visibility,
            }
        return JSONResponse(payload)


def self_fallback(
    space: Any,
    q: str,
    settings: Any,
    project_ids: Optional[Set[str]],
    agent_key: Optional[str],
    date_from: Optional[str],
    date_to: Optional[str],
    limit: int,
    offset: int,
    mode: Optional[str],
    role_filter: Optional[str] = None,
) -> JSONResponse:
    """Каталожный фолбэк, когда индекс поиска выключен или не поднялся."""
    results = []
    query = q.strip()
    if query and hasattr(space, "conversations"):
        try:
            rows = space.conversations.search_conversations(query, limit=min(limit + offset, 50))
        except Exception:  # noqa: BLE001
            rows = []
        for row in rows or []:
            metadata = row.get("metadata") or {}
            if project_ids is not None and (metadata.get("project_id") or None) not in project_ids:
                continue
            if agent_key and metadata.get("agent_key") != agent_key:
                continue
            updated = row.get("updated_at") or ""
            if date_from and updated and updated < date_from:
                continue
            if date_to and updated and updated > date_to:
                continue
            first = (row.get("messages") or [None])[0]
            text = ""
            message_id = ""
            role = "user"
            timestamp = ""
            if first is not None:
                if isinstance(first, dict):
                    content = first.get("content")
                    text = content if isinstance(content, str) else str(content or "")
                    role = str(first.get("role") or "user")
                    timestamp = str(first.get("timestamp") or "")
                    message_id = str((first.get("metadata") or {}).get("message_id") or "")
                else:
                    text = str(
                        first.get_text_content()
                        if hasattr(first, "get_text_content")
                        else getattr(first, "content", "")
                    )
                    role = str(getattr(first, "role", "user"))
                    timestamp = str(getattr(first, "timestamp", "") or "")
                if role_filter and role != role_filter:
                    continue
                results.append({
                    "context_id": row.get("id"),
                    "root_id": metadata.get("branch_root") or row.get("id"),
                    "message_id": message_id,
                    "role": role,
                    "title": metadata.get("title") or "",
                    "project_id": metadata.get("project_id"),
                    "agent_key": metadata.get("agent_key"),
                    "updated_at": updated,
                    "timestamp": timestamp,
                    "score": 0.0,
                    "match": "lexical",
                    "snippet": {"text": text[:240], "highlights": []},
                    "truncated": False,
                })
    page = results[offset:offset + limit]
    return JSONResponse({
        "query": q,
        "mode": mode or getattr(settings, "mode", "lexical"),
        "degraded": True,
        "degraded_reason": "index_unavailable",
        "indexing": False,
        "took_ms": 0.0,
        "results": page,
        "next_offset": offset + limit if len(results) > offset + limit else None,
        "pending_jobs": 0,
        "pending_chats": 0,
        "deferred_limit": 0,
    })
