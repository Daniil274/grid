"""Routes for exporting a chat and publishing it as a read-only page.

Export belongs to the chat's owner and runs in that user's space; a share is a
snapshot written by :mod:`web_chat.shares` and read by anyone with the link
through :mod:`web_chat.public_share`. The two are separate on purpose: an
export is a file the owner downloads, a share is a copy the owner publishes,
and neither gives the public route a way back into the conversation.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from web_chat.export import (
    SnapshotTooLarge,
    content_disposition,
    document_docx,
    document_markdown,
    document_of,
    document_pdf,
    filename,
    snapshot_of,
)
from web_chat.public_share import CSP, missing_page, share_page
from web_chat.shares import ShareError, ShareStore

ExportFormat = Literal["md", "docx", "pdf"]

_MEDIA = {
    "md": "text/markdown; charset=utf-8",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}


def _require_share_store(shares: Optional[ShareStore]) -> ShareStore:
    if shares is None:
        raise HTTPException(status_code=503, detail="Sharing is not available on this server.")
    return shares


def register_export_routes(
    api: APIRouter,
    current_user: Callable[..., Any],
    current_space: Callable[..., Any],
    shares: Optional[ShareStore],
) -> None:
    """The owner's export and share routes, under ``/api/chat/conversations``."""

    @api.get("/api/chat/conversations/{context_id}/export")
    async def export_conversation(
        context_id: str,
        format: ExportFormat = "md",
        user: Any = Depends(current_user),
        space: Any = Depends(current_space),
    ) -> Response:
        """The chat as a file: Markdown, Word or PDF, without its working trace."""
        view = space.context_manager().conversation_view(context_id)
        if view is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        document = document_of(view)
        if format == "md":
            body = document_markdown(document).encode("utf-8")
        elif format == "docx":
            try:
                body = await asyncio.to_thread(document_docx, document)
            except ImportError as exc:  # python-docx is a declared dependency
                raise HTTPException(
                    status_code=503,
                    detail="DOCX export is not installed on this server. Run `python -m pip install -e .` and restart.",
                ) from exc
        else:
            try:
                body = await asyncio.to_thread(document_pdf, document)
            except ImportError as exc:  # reportlab is a declared dependency
                raise HTTPException(
                    status_code=503,
                    detail="PDF export is not installed on this server. Run `python -m pip install -e .` and restart.",
                ) from exc
        name = filename(document.title, format)
        return Response(
            body,
            media_type=_MEDIA[format],
            headers={
                "Content-Disposition": content_disposition(name),
                "Cache-Control": "private, no-store",
            },
        )

    @api.get("/api/chat/conversations/{context_id}/share")
    async def share_state(
        context_id: str, user: Any = Depends(current_user), space: Any = Depends(current_space)
    ) -> JSONResponse:
        store = _require_share_store(shares)
        if space.context_manager().conversation_view(context_id) is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return JSONResponse(store.state(user.id, context_id), headers={"Cache-Control": "no-store"})

    @api.post("/api/chat/conversations/{context_id}/share")
    async def publish_conversation(
        context_id: str,
        body: Optional[dict] = None,
        user: Any = Depends(current_user),
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        """Publish this chat as a read-only copy; ``refresh`` updates an old copy."""
        store = _require_share_store(shares)
        view = space.context_manager().conversation_view(context_id)
        if view is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        document = document_of(view)
        if not document.messages:
            raise HTTPException(status_code=400, detail="This chat has nothing to share yet.")
        try:
            _, snapshot = snapshot_of(view)
            share = store.publish(user.id, context_id, snapshot, refresh=bool((body or {}).get("refresh")))
        except SnapshotTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from None
        except ShareError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        return JSONResponse(share.public(), headers={"Cache-Control": "no-store"})

    @api.delete("/api/chat/conversations/{context_id}/share")
    async def stop_sharing(
        context_id: str, user: Any = Depends(current_user), space: Any = Depends(current_space)
    ) -> JSONResponse:
        store = _require_share_store(shares)
        try:
            removed = store.revoke(user.id, context_id)
        except ShareError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        return JSONResponse({"shared": False, "removed": removed}, headers={"Cache-Control": "no-store"})


def register_public_share_routes(app: Any, shares: Optional[ShareStore]) -> None:
    """The link itself: a page anyone can open, and the same copy as JSON."""
    if shares is None:
        return

    @app.get("/s/{token}", response_class=HTMLResponse)
    async def shared_chat(token: str) -> HTMLResponse:
        share = shares.get(token)
        headers = {
            "Content-Security-Policy": CSP,
            "X-Robots-Tag": "noindex, nofollow",
            # A stopped share must stop being served at once, at any cache.
            "Cache-Control": "private, no-cache",
        }
        if share is None:
            return HTMLResponse(missing_page(), status_code=404, headers=headers)
        return HTMLResponse(share_page(share.document), headers=headers)

    @app.get("/api/public/shares/{token}")
    async def shared_chat_json(token: str) -> JSONResponse:
        share = shares.get(token)
        if share is None:
            raise HTTPException(status_code=404, detail="Shared chat not found")
        return JSONResponse(
            {"token": share.token, "shared_at": share.updated_at, "document": share.document},
            headers={"Cache-Control": "no-store"},
        )
