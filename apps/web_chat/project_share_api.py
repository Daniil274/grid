"""The API of a shared project: the owner's link, and the public portal.

Two audiences, two routers, one store.

The **owner** works under ``identified`` (the owner's own space decides whose
project it is): ``GET|POST|DELETE /api/projects/{project_id}/share`` publish,
edit and revoke the link, and nothing here exposes a byte of the project.

The **public portal** is mounted on the app itself, because whoever holds the
link has no account: ``/p/{token}`` is the page (web_chat.public_project) and
``/api/public/projects/{token}/...`` is everything it shows. A guest joins by a
display name (and the invite code, when the owner set one) and gets a bearer
token - in an ``HttpOnly`` cookie and in the JSON answer - that is checked
against the share's own guests on every call. A guest may read the project's
files and chats, and, in ``contributor`` mode, add a folder, write into a chat,
open a topic and upload a file of up to ``max_file_mb`` in resumable chunks.

The space a public call may touch is the project's own, resolved by
:func:`web_chat.project_shares.resolve_project_space_root` - never the owner's
personal ``/user``. Every file is opened once, with ``O_NOFOLLOW``, while the
owner's space is lent to the request, and the descriptor is served afterwards by
:func:`web_chat.media_response.file_response`: the lease is released before the
first byte of a large file goes out.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from web_chat.files.chunked_uploads import (
    UploadSessionStore,
    create_chunked_uploads_router,
    target_for_root,
)
from web_chat.files.explorer_api import Conflict, ExplorerError, list_folder, make_folder, split
from web_chat.media.media_probe import probe_mp4_fd
from web_chat.media.media_response import CACHE_REVALIDATE, file_response, sniff_media_type
from web_chat.project_shares import (
    CONTRIBUTOR,
    DEFAULT_MAX_FILE_MB,
    DEFAULT_QUOTA_MB,
    GuestMember,
    ProjectShare,
    ProjectShareError,
    ProjectShareStore,
    VIEWER,
    build_public_project_chat_snapshot,
    project_conversation_ids,
    resolve_project_space_root,
)
from web_chat.public_project import (
    TABLE_HEADERS,
    missing_page,
    project_page,
)
from web_chat.files.uploads import UploadError, image_media_type, open_in_workspace

#: The guest's bearer token, kept in a cookie this page's script never reads
#: (``HttpOnly``): a cross-site script of a guest's browser must not lift it.
GUEST_COOKIE = "grid_project_guest"
#: A month: a guest who comes back to the project's folder does not re-join.
GUEST_COOKIE_AGE = 60 * 60 * 24 * 30

#: The ceilings a link may be raised to, taken from :class:`schemas.schemas.UploadsPolicy`:
#: no shared project may accept a file, or hold a quota, that a workspace upload
#: of this server could not. The link's own defaults are smaller
#: (``web_chat.project_shares.DEFAULT_MAX_FILE_MB`` / ``DEFAULT_QUOTA_MB``).
MAX_SHARE_FILE_MB = 102400
MAX_SHARE_QUOTA_MB = 10485760

#: One message a guest may write, and one topic's first message.
MAX_MESSAGE = 20000

#: Entries the portal never lists: the server's own service directories.
HIDDEN_PREFIX = ".grid"

#: Which share the upload store is serving right now. ``create_chunked_uploads_router``
#: hands the store one policy for every request, but a public project's limits
#: are the link's own; the resolver below sets this before any store call, and
#: ``asyncio.to_thread`` copies the context, so the store's reads see it.
_CURRENT_SHARE: ContextVar[Optional[ProjectShare]] = ContextVar(
    "grid_public_project_share", default=None
)


# -- request bodies ----------------------------------------------------------


class JoinRequest(BaseModel):
    """A guest joining a project link."""

    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(default="", max_length=60, description="The name the project shows")
    invite_code: Optional[str] = Field(default=None, max_length=200, description="If the owner set one")


class MessageRequest(BaseModel):
    """One message a guest adds to a discussion."""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=MAX_MESSAGE)


class TopicRequest(BaseModel):
    """A new discussion a guest opens in the project."""

    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(default=None, max_length=200)
    content: str = Field(min_length=1, max_length=MAX_MESSAGE)


class FolderRequest(BaseModel):
    """A folder a guest makes in the project's space."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=1000, description="e.g. docs/notes")


# -- small helpers -----------------------------------------------------------


@dataclass(frozen=True)
class _PublicSeat:
    """The owner's space, lent to one public request, and the project's root."""

    space: Any
    share: ProjectShare
    root: Path
    guest: GuestMember


def _no_store(payload: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store"})


def _project_root(space: Any, share: ProjectShare) -> Path:
    try:
        return resolve_project_space_root(space, share.project_id)
    except ProjectShareError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


def _rights(share: ProjectShare, guest: Optional[GuestMember]) -> dict[str, Any]:
    """What *guest* may do on this link right now."""
    contributor = share.mode == CONTRIBUTOR
    return {
        "can_upload": guest is not None and share.writable,
        "can_chat": guest is not None and contributor and share.allow_guest_chat,
    }


def _guest_tokens(request: Request, share_token: str) -> list[str]:
    """Every token this request offers, newest form first.

    Three ways in, so a client may choose: ``X-Grid-Guest-Token``, an
    ``Authorization: Bearer`` header, or the cookie the join set. The cookie
    names its share (``<token>.<guest token>``), so two projects can be open in
    one browser without one link's cookie answering for the other.
    """
    offered: list[str] = []
    header = (request.headers.get("x-grid-guest-token") or "").strip()
    if header:
        offered.append(header)
    authorization = request.headers.get("authorization") or ""
    if authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip()
        if bearer:
            offered.append(bearer)
    cookie = request.cookies.get(GUEST_COOKIE)
    if cookie:
        prefix = f"{share_token}."
        offered.append(cookie[len(prefix):] if cookie.startswith(prefix) else cookie)
    return [token for token in offered if token]


async def _off_loop(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Выполнить *func* в потоке и дождаться завершения потока при отмене.

    ``run_in_threadpool`` при отмене задачи возвращает отмену раньше, чем
    рабочий поток завершился. Отдельная задача под ``shield`` не отменяется:
    цикл ждёт её конца (и закрытия любых fd), и только потом пробрасывает
    отмену дальше.
    """
    task = asyncio.create_task(run_in_threadpool(func, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except BaseException:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        raise


async def _run_cleanup(func: Callable[..., Any], *args: Any) -> None:
    """Уборка в потоке, которая доводится до конца даже при отмене задачи."""
    task = asyncio.create_task(run_in_threadpool(func, *args))
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
            continue
        except BaseException:
            break
    if task.done() and not task.cancelled():
        try:
            task.result()
        except BaseException:
            pass
    if interrupted:
        raise asyncio.CancelledError()


def _close_fd_quiet(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def _close_response(response: Any) -> None:
    close = getattr(response, "close", None)
    if close is not None:
        try:
            close()
        except OSError:
            pass


def _guest_by(
    shares: Optional[ProjectShareStore], share: ProjectShare, tokens: list[str]
) -> Optional[GuestMember]:
    """The guest one of *tokens* names; a store read, so it runs in a thread.

    The request's headers are read on the loop (:func:`_guest_tokens`); only
    the check against the share store is done here.
    """
    if shares is None:
        return None
    for token in tokens:
        member = shares.authenticate_guest(share.token, token)
        if member is not None:
            return member
    return None


def _create_guest_topic(
    space: Any, share: ProjectShare, guest: GuestMember, title: str, content: str
) -> str:
    """Start a discussion of the project with its first message (disk I/O)."""
    manager = space.context_manager()
    context_id = manager.start_new_context()
    manager.update_context_metadata(
        context_id,
        {
            "project_id": share.project_id,
            "title": title,
            "created_by_web": True,
            "created_by_guest": guest.display_name,
        },
    )
    manager.append_message_to(
        context_id,
        "user",
        content,
        {"type": "guest_message", "guest_name": guest.display_name, "author": guest.display_name},
    )
    return context_id


def _append_guest_message(
    space: Any, share: ProjectShare, chat_id: str, guest: GuestMember, content: str
) -> bool:
    """Add one guest message to a chat of the project; False when it is not one."""
    if chat_id not in project_conversation_ids(space, share.project_id, share.include_subprojects):
        return False
    manager = space.context_manager()
    return bool(
        manager.append_message_to(
            chat_id,
            "user",
            content,
            {"type": "guest_message", "guest_name": guest.display_name, "author": guest.display_name},
        )
    )


def _public_chat(space: Any, share: ProjectShare, chat_id: str) -> Optional[dict[str, Any]]:
    """One chat's public snapshot; None when the chat is not of this project."""
    if chat_id not in project_conversation_ids(space, share.project_id, share.include_subprojects):
        return None
    return build_public_project_chat_snapshot(space, chat_id, share.token)


def _project_listing(space: Any, share: ProjectShare, path: str) -> dict[str, Any]:
    """The project's folder listing (resolves the root and reads it off the loop)."""
    return list_folder(_project_root(space, share), path)


def _project_mkdir(space: Any, share: ProjectShare, relative: str) -> dict[str, Any]:
    """Make a folder of the project (resolves the root and walks it off the loop)."""
    return _make_folders(_project_root(space, share), relative)


def _open_project_file(space: Any, share: ProjectShare, path: str) -> tuple[int, str, int]:
    """Open a project's file inside its own root; the descriptor stays open."""
    return open_in_workspace(_project_root(space, share), path)


def _public_file_response(
    space: Any,
    share: ProjectShare,
    path: str,
    request: Request,
    box: dict[str, Any],
) -> Response:
    """Open a project's file and answer it: pread, fstat and headers off the loop.

    Готовый ответ кладётся в *box* до возврата из потока: если запрос отменят,
    обработчик закроет дескриптор ответа после завершения потока.
    """
    fd, name, size = _open_project_file(space, share, path)
    try:
        media_type = _public_media(fd, name)
        response = file_response(
            fd,
            name,
            size=size,
            request=request,
            inline=True,
            media_type=media_type,
            extra_headers={"X-Robots-Tag": "noindex, nofollow"},
            cache_control=CACHE_REVALIDATE,
        )
    except BaseException:
        _close_fd_quiet(fd)  # file_response мог уже закрыть его сам
        raise
    box["response"] = response
    return response


def _probe_project_media(
    space: Any, share: ProjectShare, path: str
) -> tuple[Optional[dict[str, Any]], str]:
    """Открыть, прочитать заголовки MP4 и закрыть fd в одном потоке."""
    fd, name, size = _open_project_file(space, share, path)
    try:
        return probe_mp4_fd(fd, size), name
    finally:
        _close_fd_quiet(fd)


def _chat_summaries(space: Any, share: ProjectShare) -> list[dict[str, Any]]:
    """Every current chat of the project, as a page needs to list them."""
    found: list[dict[str, Any]] = []
    for context_id in project_conversation_ids(space, share.project_id, share.include_subprojects):
        snapshot = build_public_project_chat_snapshot(space, context_id, share.token)
        if snapshot is None:
            continue
        found.append(
            {
                "id": context_id,
                "title": snapshot["title"],
                "message_count": snapshot["message_count"],
                "updated_at": snapshot.get("updated_at") or "",
                "project_id": snapshot.get("project_id"),
            }
        )
    return found


def _public_media(fd: int, name: str) -> Optional[str]:
    """What an uploaded file may be served as inside the portal.

    A raster image by its magic bytes, and audio or video a browser may play -
    nothing else. An ``.svg`` or an ``.html`` a guest uploaded stays an
    ``application/octet-stream`` attachment: a public project must not become a
    way to run a document of the owner's origin.
    """
    head = os.pread(fd, 512, 0)
    media_type = image_media_type(head[:12])
    if media_type is not None:
        return media_type
    return sniff_media_type(head)


def _hidden(name: str) -> bool:
    return name == HIDDEN_PREFIX or name.startswith(HIDDEN_PREFIX)


def _make_folders(root: Path, relative: str) -> dict[str, Any]:
    """Make *relative* under *root*, every missing segment of it, one at a time.

    Each step goes through :func:`web_chat.explorer_api.make_folder`, which
    walks the tree by descriptor and never follows a link - so a guest naming
    ``docs/notes`` creates two real folders and cannot reach anywhere
    else. A segment that is already there is not an error.
    """
    parts = split(relative)
    if not parts:
        raise ExplorerError("This is the project's own folder.")
    for depth in range(1, len(parts) + 1):
        try:
            make_folder(root, "/".join(parts[:depth]))
        except Conflict:
            continue
    return {"path": "/".join(parts)}

# -- the owner's routes ------------------------------------------------------


def _register_owner_routes(api: APIRouter, current_space: Callable[..., Any], shares: Optional[ProjectShareStore]) -> None:
    def store() -> ProjectShareStore:
        if shares is None:
            raise HTTPException(status_code=503, detail="Project sharing is not available on this server.")
        return shares

    def project_title(space: Any, project_id: str) -> str:
        try:
            found = space.project_store.get(project_id)
        except Exception:  # a damaged store names no title
            found = None
        return str(getattr(found, "title", "") or "")

    @api.get("/api/projects/{project_id}/share")
    async def share_state(project_id: str, space: Any = Depends(current_space)) -> JSONResponse:
        """The project's link as it is now: its address, mode, limits and guests."""
        store_ = store()
        state = await _off_loop(store_.state_for_project, space.user_id, project_id)
        return _no_store(state)

    @api.post("/api/projects/{project_id}/share")
    async def publish_share(
        project_id: str,
        body: Optional[dict] = None,
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        """Publish the project, or change the link it already has.

        Every setting left out of the body keeps the value the link has now, so
        an edit of one field never silently resets the rest. ``rotate`` gives
        the project a new address and stops the old one at once.
        """
        store_ = store()
        payload = body or {}

        # Вся работа с хранилищем (чтение JSON, запись ссылки) — в потоке:
        # обработчик остаётся async и не держит event loop.
        def publish() -> ProjectShare:
            if not space.project_exists(project_id):
                raise HTTPException(status_code=404, detail="Project not found")
            existing = store_.find(space.user_id, project_id)

            def setting(name: str, default: Any) -> Any:
                if name in payload and payload[name] is not None:
                    return payload[name]
                return getattr(existing, name, default) if existing is not None else default

            mode = str(setting("mode", VIEWER))
            if mode not in (VIEWER, CONTRIBUTOR):
                raise HTTPException(status_code=400, detail="mode must be 'viewer' or 'contributor'")
            max_file_mb = _bounded(setting("max_file_mb", DEFAULT_MAX_FILE_MB), MAX_SHARE_FILE_MB)
            quota_mb = _bounded(setting("quota_mb", DEFAULT_QUOTA_MB), MAX_SHARE_QUOTA_MB)
            invite = payload["invite_code"] if "invite_code" in payload else None
            try:
                share = store_.publish_or_update(
                    space.user_id,
                    project_id,
                    title=str(setting("title", project_title(space, project_id))),
                    description=str(setting("description", "")),
                    mode=mode,
                    allow_uploads=bool(setting("allow_uploads", False)),
                    allow_guest_chat=bool(setting("allow_guest_chat", False)),
                    include_subprojects=bool(setting("include_subprojects", False)),
                    max_file_mb=max_file_mb,
                    quota_mb=quota_mb,
                    invite_code=invite,
                    expires_at=payload.get("expires_at") if isinstance(payload.get("expires_at"), str) else None,
                )
                if payload.get("rotate"):
                    share = store_.rotate_token(space.user_id, project_id)
            except ProjectShareError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return share

        share = await _off_loop(publish)
        return _no_store(share.public())

    @api.delete("/api/projects/{project_id}/share")
    async def revoke_share(project_id: str, space: Any = Depends(current_space)) -> JSONResponse:
        """Stop sharing the project; the link answers ``404`` from this moment."""
        store_ = store()
        try:
            removed = await _off_loop(store_.revoke_project, space.user_id, project_id)
        except ProjectShareError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        return _no_store({"shared": False, "removed": removed})


def _bounded(value: Any, largest: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return largest
    return max(1, min(number, largest))


# -- the public portal -------------------------------------------------------


def _register_public_routes(
    app: Any,
    shares: Optional[ProjectShareStore],
    spaces: Any,
    policy: Callable[[], Any],
) -> None:
    base_policy = policy

    if shares is None:
        # No sharing on this server (no shares directory): no page and no
        # public route either, exactly as the chat share links behave.
        return

    def share_of(token: str) -> ProjectShare:
        found = shares.get(token) if shares is not None else None
        if found is None:
            raise HTTPException(status_code=404, detail="This project link is not available.")
        return found

    @asynccontextmanager
    async def open_space(share: ProjectShare) -> AsyncIterator[Any]:
        if spaces is None:
            raise HTTPException(status_code=503, detail="Projects are not available on this server.")
        async with spaces.use(share.user_id) as space:
            yield space

    # -- the page -----------------------------------------------------------
    @app.get("/p/{token}", response_class=HTMLResponse)
    async def project_portal(token: str) -> HTMLResponse:
        """The portal page; a stopped or unknown link gets the missing page."""
        found = await _off_loop(shares.get, token) if shares is not None else None
        if found is None:
            return HTMLResponse(missing_page(), status_code=404, headers=dict(TABLE_HEADERS))
        return HTMLResponse(project_page(found), headers=dict(TABLE_HEADERS))

    # -- who the link is ----------------------------------------------------
    @app.get("/api/public/projects/{token}")
    async def project_metadata(token: str, request: Request) -> JSONResponse:
        """The project, its chats, and what this visitor may do with it."""
        share = await _off_loop(share_of, token)
        guest = await _off_loop(_guest_by, shares, share, _guest_tokens(request, share.token))
        async with open_space(share) as space:
            chats = await _off_loop(_chat_summaries, space, share)
        payload = {
            "shared": True,
            "token": share.token,
            "url": share.path,
            "project_id": share.project_id,
            "title": share.title or "Project",
            "description": share.description,
            "mode": share.mode,
            "allow_uploads": share.allow_uploads,
            "allow_guest_chat": share.allow_guest_chat,
            "include_subprojects": share.include_subprojects,
            "max_file_mb": share.max_file_mb,
            "quota_mb": share.quota_mb,
            "requires_invite": share.invite_required,
            "guest": guest.public() if guest is not None else None,
            "files_base": share.files_base,
            "uploads_base": f"/api/public/projects/{share.token}/uploads/sessions",
            "chats": chats,
            **_rights(share, guest),
        }
        return _no_store(payload)

    @app.post("/api/public/projects/{token}/join")
    async def join_project(token: str, body: JoinRequest, request: Request) -> JSONResponse:
        """A guest joins by name (and code); the answer carries the token."""
        share = await _off_loop(share_of, token)
        if shares is None:
            raise HTTPException(status_code=503, detail="Projects are not available on this server.")
        minted = await _off_loop(
            shares.verify_invite_and_mint_guest, token, body.invite_code, body.display_name
        )
        if minted is None:
            raise HTTPException(
                status_code=403,
                detail="This link does not host guests, or the invite code is wrong.",
            )
        current, guest, guest_token = minted
        response = _no_store(
            {
                "ok": True,
                "guest": guest.public(),
                "guest_token": guest_token,
                "requires_invite": current.invite_required,
                **_rights(current, guest),
                "chats": [],
            }
        )
        response.set_cookie(
            GUEST_COOKIE,
            f"{current.token}.{guest_token}",
            max_age=GUEST_COOKIE_AGE,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
            path="/",
        )
        return response

    # -- chats --------------------------------------------------------------
    async def require_guest(request: Request, share: ProjectShare) -> GuestMember:
        tokens = _guest_tokens(request, share.token)
        guest = await _off_loop(_guest_by, shares, share, tokens)
        if guest is None:
            raise HTTPException(status_code=403, detail="Join the project first.")
        return guest

    def require_chat(share: ProjectShare, guest: GuestMember) -> None:
        if not (share.mode == CONTRIBUTOR and share.allow_guest_chat):
            raise HTTPException(status_code=403, detail="This link does not host guest discussions.")

    @app.get("/api/public/projects/{token}/chats")
    async def project_chats(token: str) -> JSONResponse:
        """Every current chat of the project, newest first as the rail lists them."""
        share = await _off_loop(share_of, token)
        async with open_space(share) as space:
            chats = await _off_loop(_chat_summaries, space, share)
        return _no_store({"chats": chats, "count": len(chats)})

    @app.get("/api/public/projects/{token}/chats/{chat_id}")
    async def project_chat(token: str, chat_id: str) -> JSONResponse:
        """One chat of the project, sanitized: no tool output, no personal links."""
        share = await _off_loop(share_of, token)
        async with open_space(share) as space:
            snapshot = await _off_loop(_public_chat, space, share, chat_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return _no_store(snapshot)

    @app.post("/api/public/projects/{token}/chats")
    async def create_topic(
        token: str, body: TopicRequest, request: Request
    ) -> JSONResponse:
        """A guest opens a discussion in the project."""
        share = await _off_loop(share_of, token)
        guest = await require_guest(request, share)
        require_chat(share, guest)
        title = " ".join((body.title or "").split())[:200] or f"Discussion by {guest.display_name}"
        async with open_space(share) as space:
            context_id = await _off_loop(
                _create_guest_topic, space, share, guest, title, body.content
            )
        return _no_store({"ok": True, "id": context_id, "title": title}, status_code=201)

    @app.post("/api/public/projects/{token}/chats/{chat_id}/messages")
    async def guest_message(
        token: str, chat_id: str, body: MessageRequest, request: Request
    ) -> JSONResponse:
        """A guest writes into a chat of the project, attributed by name."""
        share = await _off_loop(share_of, token)
        guest = await require_guest(request, share)
        require_chat(share, guest)
        async with open_space(share) as space:
            appended = await _off_loop(
                _append_guest_message, space, share, chat_id, guest, body.content
            )
        if not appended:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return _no_store(
            {
                "ok": True,
                "context_id": chat_id,
                "author": guest.display_name,
                "guest": True,
                "content": body.content,
            },
            status_code=201,
        )

    # -- files --------------------------------------------------------------
    def require_upload(share: ProjectShare, guest: GuestMember) -> None:
        if not share.writable:
            raise HTTPException(status_code=403, detail="This link does not accept uploads.")

    @app.get("/api/public/projects/{token}/files")
    async def project_files(token: str, path: str = "") -> JSONResponse:
        """The project's folder *path*: its files and folders, service dirs hidden."""
        share = await _off_loop(share_of, token)
        async with open_space(share) as space:
            try:
                listing = await _off_loop(_project_listing, space, share, path)
            except ExplorerError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        entries = []
        for entry in listing["entries"]:
            if _hidden(entry["name"]):
                continue
            item = dict(entry)
            if item["kind"] == "file":
                item["url"] = f"{share.files_base}/{quote(item['path'])}"
            entries.append(item)
        return _no_store({"path": listing["path"], "entries": entries, "files_base": share.files_base})

    @app.post("/api/public/projects/{token}/files/mkdir")
    async def make_project_folder(token: str, body: FolderRequest, request: Request) -> JSONResponse:
        """A guest makes a folder (``docs/notes``) in the project."""
        share = await _off_loop(share_of, token)
        guest = await require_guest(request, share)
        require_upload(share, guest)
        async with open_space(share) as space:
            try:
                made = await _off_loop(_project_mkdir, space, share, body.path)
            except ExplorerError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        return _no_store(made, status_code=201)

    @app.api_route(
        "/api/public/projects/{token}/files/{path:path}", methods=["GET", "HEAD"]
    )
    async def project_file(token: str, path: str, request: Request) -> Response:
        """A project's file: bytes, a byte range of them, or its headers.

        The descriptor is opened while the owner's space is lent to this
        request and the lease is released before the body starts: a player
        streaming a large file holds no space of the server for minutes.
        """
        share = await _off_loop(share_of, token)
        box: dict[str, Any] = {}
        async with open_space(share) as space:
            try:
                # Открытие, sniff (pread) и заголовки ответа — в одном потоке:
                # дескриптор живёт уже без аренды пространства.
                return await _off_loop(
                    _public_file_response, space, share, path, request, box
                )
            except UploadError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from None
            except BaseException:
                response = box.get("response")
                if response is not None:
                    await _run_cleanup(_close_response, response)
                raise

    @app.get("/api/public/projects/{token}/media-probe/{path:path}")
    async def project_media_probe(token: str, path: str) -> JSONResponse:
        """What an MP4/MOV of the project is: codecs, size, exact frame rate, keyframes."""
        share = await _off_loop(share_of, token)
        async with open_space(share) as space:
            try:
                probed, name = await _off_loop(
                    _probe_project_media, space, share, path
                )
            except UploadError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from None
        if probed is None:
            raise HTTPException(status_code=415, detail=f"{name} is not an MP4 or MOV file.")
        return _no_store(probed)

    # -- resumable uploads --------------------------------------------------
    def public_policy() -> Any:
        """The link's own limits, under the server's switch and chunk settings."""
        base = base_policy()
        share = _CURRENT_SHARE.get()
        if share is None:
            return base
        return SimpleNamespace(
            enabled=bool(getattr(base, "enabled", True)),
            max_file_mb=share.max_file_mb,
            quota_mb=share.quota_mb,
            chunk_size_mb=int(getattr(base, "chunk_size_mb", 8) or 8),
            session_ttl_hours=int(getattr(base, "session_ttl_hours", 48) or 48),
        )

    def resolve_upload(seat: Any, context: Optional[str], directory: Optional[str]) -> Any:
        """The project's folder for *directory*; the link travels with the store."""
        _CURRENT_SHARE.set(seat.share)
        target = target_for_root(seat.root, directory)
        if target.parts and not target.mkdir:
            # A guest names a folder ("docs/notes") and it is made:
            # the store lands a file in an existing folder only, and this one is
            # made through the same no-follow walk the explorer's mkdir uses.
            try:
                _make_folders(seat.root, target.prefix)
            except ExplorerError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
        return target

    async def upload_space(request: Request) -> AsyncIterator[_PublicSeat]:
        """The owner's space, only for a joined guest of a writable link."""
        share = await _off_loop(share_of, request.path_params.get("token", ""))
        if not share.writable:
            raise HTTPException(status_code=403, detail="This link does not accept uploads.")
        tokens = _guest_tokens(request, share.token)
        guest = await _off_loop(_guest_by, shares, share, tokens)
        if guest is None:
            raise HTTPException(status_code=403, detail="Join the project before uploading.")
        if spaces is None:
            raise HTTPException(status_code=503, detail="Projects are not available on this server.")
        async with spaces.use(share.user_id) as space:
            root = await _off_loop(_project_root, space, share)
            yield _PublicSeat(space=space, share=share, root=root, guest=guest)

    if shares is not None:
        store = UploadSessionStore(public_policy)
        app.include_router(
            create_chunked_uploads_router(
                store,
                public_policy,
                current_space=upload_space,
                resolve=resolve_upload,
                prefix="/api/public/projects/{token}/uploads/sessions",
            )
        )


def register_project_share_routes(
    app: Any,
    api: APIRouter,
    current_space: Callable[..., Any],
    shares: Optional[ProjectShareStore],
    spaces: Any,
    policy: Optional[Callable[[], Any]] = None,
) -> None:
    """Mount the owner's link routes on *api* and the public portal on *app*.

    ``current_space`` is the owner's space dependency (its ``user_id`` is the
    share's owner); ``spaces`` is the pool the public routes borrow that
    owner's space from; ``policy`` is the server's upload policy, whose switch
    and chunk settings the public uploader inherits.
    """
    _register_owner_routes(api, current_space, shares)
    _register_public_routes(app, shares, spaces, policy or (lambda: SimpleNamespace(enabled=True)))
