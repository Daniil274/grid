"""Files a user hands to the agents, and files the agents hand back.

Images travel inside the message, for the model to see (web_chat.attachments),
and are also written into ``uploads/`` of the chat's workspace when their turn
starts; the message names each one by a link, so the agent knows its path and
the picture outlives a model that cannot see it. Every other file is uploaded
into the user's workspace, under ``uploads/``, where the agents' file tools and
commands reach it; the chat then mentions it in the message as a link, so the
agent knows its path and the user can download it again. Any file of the
workspace can be downloaded the same way - a document an agent wrote, for
instance.

    POST /api/workspace/uploads         multipart ``files`` -> [{path, name, bytes, type, url}]
                                        (``?dir=<folder>``: into that existing folder
                                        instead - the explorer's uploads)
    GET  /api/workspace/files/{path}    one file of the workspace, as an attachment
                                        (``?inline=1``: an image, video or audio file,
                                        inline); byte ranges, ``206`` and an ETag, so a
                                        video can be played and seeked (web_chat.media_response)
    HEAD /api/workspace/files/{path}    the same answer without the bytes
    GET  /api/workspace/media-probe/{path}
                                        what an MP4/MOV file is - codecs, size, fps,
                                        duration, keyframes - read from its headers only
                                        (web_chat.media_probe)

A chat with a space of its own (web_chat.space, chat spaces) names the other
spaces it reaches by a path's first name: ``project/docs/a.md`` is a file of
its project's space, ``user/notes.md`` one of its user's, any other path one of
its own (:func:`locate`). The agents link files the same way.

The workspace is also the agents' - in a container, their commands can put a
link anywhere in it. The server runs outside that container, often as root,
so it never follows a link: ``uploads`` must be a real directory, a file is
created with ``O_NOFOLLOW`` in that directory's descriptor, and a download is
served only when its real path is inside the workspace.

Without ``dir_fd`` (Windows) the same rules are checked by path: any link on
the way - a symbolic link, a junction - is refused, and a file is created
exclusively, so no existing link is ever opened. A Linux container's links do
not act on a Windows host's paths (utils.confined_fs).
"""

from __future__ import annotations

import asyncio
import os
import re
import stat
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from utils.confined_fs import SUPPORTED as BY_DESCRIPTOR
from web_chat.media_probe import probe_mp4_fd
from web_chat.media_response import file_response, sniff_media_type

UPLOADS_DIR = "uploads"
CHUNK = 1024 * 1024
#: Multipart framing around the files, allowed on top of their bytes.
OVERHEAD_BYTES = 64 * 1024


#: Raster image magic bytes we are willing to serve inline, and their types.
#: SVG is deliberately absent: it is a scriptable document, not a picture. It
#: is served inline only through :func:`is_safe_svg` and a sandboxing CSP.
IMAGE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def image_media_type(head: bytes) -> str | None:
    """The media type of a raster image by its magic bytes, or ``None``."""
    for signature, media_type in IMAGE_SIGNATURES:
        if head.startswith(signature):
            return media_type
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


#: How much of a file :func:`is_safe_svg` looks at.
SVG_SNIFF_BYTES = 1024

#: Served with every inline SVG: as an ``<img>`` it is drawn, but opened
#: directly nothing in it can run, load anything, or reach this origin.
SVG_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox"


def is_safe_svg(head: bytes) -> bool:
    """Whether *head* (the first bytes of a file) opens like a plain UTF-8 SVG
    document: an XML declaration, a comment, a doctype or the ``<svg`` tag
    first, and an ``<svg`` tag within the first kilobyte.

    Only a sniff of the shape - the served response's CSP sandbox is what
    keeps the document harmless.
    """
    import codecs

    head = head[:SVG_SNIFF_BYTES]
    if head.startswith(codecs.BOM_UTF8):
        head = head[len(codecs.BOM_UTF8):]
    if b"\0" in head:
        return False
    try:
        # Not final: the kilobyte may end inside a multi-byte character.
        text = codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
    except UnicodeDecodeError:
        return False
    text = text.lstrip().lower()
    if not text.startswith(("<?xml", "<svg", "<!--", "<!doctype svg")):
        return False
    return "<svg" in text


def inline_media(fd: int, name: str) -> tuple[Optional[str], dict[str, str]]:
    """What a file of the workspace is served as when the client asks for it inline.

    ``?inline=1`` shows it inside the chat's own page, so only three things
    qualify: a real raster image (by its magic bytes, never by its name), an
    ``.svg`` that opens like a plain SVG document - served under a sandboxing
    CSP, which is what keeps the document harmless even when its URL is opened
    directly - and audio or video a browser may play. Anything else keeps the
    octet-stream attachment :func:`web_chat.media_response.file_response` gives
    it: a workspace file is never rendered as a page of this site.
    """
    head = os.pread(fd, SVG_SNIFF_BYTES, 0)
    media_type = image_media_type(head[:12])
    if media_type is not None:
        return media_type, {}
    if name.lower().endswith(".svg") and is_safe_svg(head):
        return "image/svg+xml", {"Content-Security-Policy": SVG_CSP}
    return sniff_media_type(head), {}


class UploadError(ValueError):
    """A refused upload; the message is for the user."""


class BodyTooLarge(MultiPartException):
    """Stops multipart parsing and closes its temporary files."""


def safe_name(name: str) -> str:
    """A file name that stays one plain name inside ``uploads/``."""
    name = unicodedata.normalize(
        "NFC", Path(str(name or "")).name.replace("\\", "/").split("/")[-1]
    )
    name = (
        "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
        .strip()
        .strip(".")
    )
    name = re.sub(r"\s+", " ", name)[:120]
    return name or "file"


#: Binary files on Windows; 0 where the flag does not exist.
O_BINARY = getattr(os, "O_BINARY", 0)


def _server_is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _plain(info: os.stat_result, is_kind: Callable[[int], bool]) -> bool:
    """Of the kind *is_kind* tells, and no link: not a symbolic link, not a
    junction or another Windows reparse point."""
    return (
        not stat.S_ISLNK(info.st_mode)
        and not getattr(info, "st_reparse_tag", 0)
        and is_kind(info.st_mode)
    )


def _owner(workspace: Path) -> tuple[int, int]:
    info = os.stat(workspace)
    return info.st_uid, info.st_gid


def keep_ownership(workspace: Path, fd: int) -> None:
    """Give the new file *fd* the owner of *workspace* when the server is root.

    The files of a workspace belong to its user: a root server (a container,
    say) must not leave the user's own uploads owned by root.
    """
    if _server_is_root():
        uid, gid = _owner(workspace)
        os.fchown(fd, uid, gid)


def _uploads_fd(workspace: Path) -> int:
    """A descriptor of ``<workspace>/uploads``, made when missing, never through a link."""
    workspace_fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            os.mkdir(UPLOADS_DIR, 0o755, dir_fd=workspace_fd)
            if _server_is_root():
                uid, gid = _owner(workspace)
                os.chown(
                    UPLOADS_DIR, uid, gid, dir_fd=workspace_fd, follow_symlinks=False
                )
        except FileExistsError:
            pass
        try:
            return os.open(
                UPLOADS_DIR,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=workspace_fd,
            )
        except OSError:
            raise UploadError(
                "The workspace's uploads/ is not a plain directory; move it away to upload files."
            ) from None
    finally:
        os.close(workspace_fd)


def folder_parts(folder: str) -> list[str]:
    """The names of workspace folder *folder*; refused when it climbs out."""
    parts = [part for part in str(folder or "").replace("\\", "/").split("/") if part not in ("", ".")]
    if any(part == ".." or "\0" in part for part in parts):
        raise UploadError("No such folder.")
    return parts


def _folder_fd(workspace: Path, parts: list[str]) -> int:
    """A descriptor of the existing workspace folder *parts*, never through a link."""
    from utils.confined_fs import LinkRefused, _walk

    try:
        return _walk(workspace, parts, create=False)
    except (FileNotFoundError, NotADirectoryError, LinkRefused):
        raise UploadError("No such folder.") from None


class Uploads:
    """``<workspace>/uploads``, made when missing and never reached through a link;
    or, given *folder*, that existing folder of the workspace.

    Held by a descriptor where the system opens relative to one (Linux); by
    path elsewhere, checked to be a real directory.
    """

    def __init__(self, workspace: Path, folder: Optional[str] = None) -> None:
        self._fd: int | None = None
        parts = folder_parts(folder) if folder is not None else None
        self.prefix = "/".join(parts) if parts is not None else UPLOADS_DIR
        self._path = workspace.joinpath(*parts) if parts is not None else workspace / UPLOADS_DIR
        if parts is not None:
            if BY_DESCRIPTOR:
                self._fd = _folder_fd(workspace, parts)
                return
            path = workspace
            for part in parts:
                path = path / part
                try:
                    plain = _plain(os.lstat(path), stat.S_ISDIR)
                except OSError:
                    plain = False
                if not plain:
                    raise UploadError("No such folder.")
            return
        if BY_DESCRIPTOR:
            self._fd = _uploads_fd(workspace)
            return
        try:
            os.mkdir(self._path, 0o755)
        except FileExistsError:
            pass
        if not _plain(os.lstat(self._path), stat.S_ISDIR):
            raise UploadError(
                "The workspace's uploads/ is not a plain directory; move it away to upload files."
            )

    def __enter__(self) -> "Uploads":
        return self

    def __exit__(self, *_: Any) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    @property
    def _here(self) -> int | Path:
        return self._fd if self._fd is not None else self._path

    def names(self) -> set[str]:
        return set(os.listdir(self._here))

    def used_bytes(self) -> int:
        total = 0
        for entry in os.scandir(self._here):
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
        return total

    def create(self, name: str) -> int:
        """A descriptor of the new file *name*; an existing name, link or not, is refused."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY
        if self._fd is not None:
            return os.open(name, flags | os.O_NOFOLLOW, 0o644, dir_fd=self._fd)
        return os.open(self._path / name, flags, 0o644)

    def unlink(self, name: str) -> None:
        if self._fd is not None:
            os.unlink(name, dir_fd=self._fd)
        else:
            os.unlink(self._path / name)


def _free_name(existing: set[str], name: str) -> str:
    """*name*, or *name (2)*, … - the first that does not exist yet."""
    stem, dot, suffix = name.rpartition(".")
    if not dot or not stem:
        stem, suffix = name, ""
    candidate, number = name, 1
    while candidate in existing:
        number += 1
        candidate = f"{stem} ({number}).{suffix}" if suffix else f"{stem} ({number})"
    return candidate


async def save_upload(
    workspace: Path, upload: UploadFile, uploads: Uploads, *, max_bytes: int, quota_bytes: int
) -> dict[str, Any]:
    """Write one uploaded file into ``uploads/``; what it became.

    *uploads* is the batch's already-open directory handle: opening a second
    one per file would redo the Windows plain-directory safety check (and its
    TOCTOU window) once per file instead of once for the whole batch.
    """
    room = quota_bytes - uploads.used_bytes()
    name = _free_name(uploads.names(), safe_name(upload.filename or "file"))
    fd = uploads.create(name)
    written = 0
    try:
        with os.fdopen(fd, "wb") as handle:
            while chunk := await upload.read(CHUNK):
                written += len(chunk)
                if written > max_bytes:
                    raise UploadError(
                        f"{name} is larger than {max_bytes // (1024 * 1024)} MB."
                    )
                if written > room:
                    raise UploadError(
                        f"Your uploads are full: delete some files of {uploads.prefix or 'the folder'}/ first."
                    )
                handle.write(chunk)
            keep_ownership(workspace, handle.fileno())
    except BaseException:
        try:
            uploads.unlink(name)
        except OSError:
            pass
        raise
    path = f"{uploads.prefix}/{name}" if uploads.prefix else name
    return {
        "path": path,
        "name": name,
        "bytes": written,
        "type": upload.content_type or "application/octet-stream",
        "url": download_url(path),
    }


def download_url(path: str) -> str:
    from urllib.parse import quote

    return f"/api/workspace/files/{quote(path)}"


def open_in_workspace(workspace: Path, relative: str) -> tuple[int, str, int]:
    """Open the workspace file *relative* names: (descriptor, name, size).

    Walked one component at a time from the workspace with ``O_NOFOLLOW``, so a
    link anywhere on the way - planted before or during the request - is
    refused, never followed. The caller owns the descriptor.
    """
    parts = [part for part in str(relative or "").split("/") if part not in ("", ".")]
    if not parts or any(part == ".." or "\0" in part for part in parts):
        raise UploadError("No such file.")
    opened = _open_by_descriptor if BY_DESCRIPTOR else _open_by_path
    file_fd = opened(Path(workspace).resolve(), parts)
    info = os.fstat(file_fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(file_fd)
        raise UploadError("No such file.")
    return file_fd, parts[-1], info.st_size


def _open_by_path(workspace: Path, parts: list[str]) -> int:
    """Without ``dir_fd``: every name on the way checked to be no link."""
    path = workspace
    for index, part in enumerate(parts):
        path = path / part
        last = index == len(parts) - 1
        try:
            plain = _plain(os.lstat(path), stat.S_ISREG if last else stat.S_ISDIR)
        except OSError:
            plain = False
        if not plain:
            raise UploadError("No such file.")
    try:
        return os.open(path, os.O_RDONLY | O_BINARY)
    except OSError:
        raise UploadError("No such file.") from None


def _open_by_descriptor(workspace: Path, parts: list[str]) -> int:
    fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                )
            except OSError:
                raise UploadError("No such file.") from None
            os.close(fd)
            fd = next_fd
        try:
            file_fd = os.open(
                parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
            )
        except OSError:
            raise UploadError("No such file.") from None
    finally:
        os.close(fd)
    return file_fd


def space_prefix(space: Any, context: Optional[str], root: Path) -> str:
    """The name chat *context* gives space *root*: "" for its own workspace."""
    of_spaces = getattr(space, "file_spaces", None)
    if of_spaces is None:
        return ""
    _primary, named = of_spaces(context)
    for name, directory in named.items():
        if Path(directory).resolve() == root:
            return name
    return ""


def workspace_of(space: Any, context: Optional[str]) -> Path:
    """The workspace of chat *context*: a chat may work in a directory of its own."""
    of_chat = getattr(space, "conversation_workspace", None)
    return Path(of_chat(context) if of_chat is not None else space.workspace_path)


def locate(space: Any, context: Optional[str], path: Optional[str]) -> tuple[Path, str]:
    """The space workspace path *path* of chat *context* lies in, and the path
    within that space. A chat with a space of its own reaches its project's and
    its user's by their names (``project/...``, ``user/...``); every other path,
    and every path of a chat without one, is in the chat's own workspace."""
    of_spaces = getattr(space, "file_spaces", None)
    if of_spaces is None:
        return workspace_of(space, context), str(path or "")
    primary, named = of_spaces(context)
    parts = [part for part in str(path or "").replace("\\", "/").split("/") if part not in ("", ".")]
    if parts and parts[0] in named:
        return Path(named[parts[0]]), "/".join(parts[1:])
    return Path(primary), str(path or "")


def register_upload_routes(
    api: APIRouter, current_space: Callable[..., Any], policy: Callable[[], Any]
) -> None:
    # Serialize quota checks and filename allocation in each user's workspace.
    locks: dict[Path, asyncio.Lock] = {}

    @api.post("/api/workspace/uploads")
    async def upload(
        request: Request,
        context: Optional[str] = None,
        dir: Optional[str] = None,
        space: Any = Depends(current_space),
    ) -> JSONResponse:
        limits = policy()
        if not limits.enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="File uploads are off on this server.",
            )
        max_bytes = limits.max_file_mb * 1024 * 1024
        max_body = limits.max_files * max_bytes + OVERHEAD_BYTES
        # The form is spooled to disk as it is parsed: refuse an oversized one before.
        declared = request.headers.get("content-length")
        if declared is None or not declared.isdigit():
            raise HTTPException(
                status_code=status.HTTP_411_LENGTH_REQUIRED,
                detail="Content-Length is required.",
            )
        if int(declared) > max_body:
            raise HTTPException(
                status_code=413,
                detail=f"Too large: at most {limits.max_file_mb} MB a file.",
            )
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "multipart/form-data"
        ):
            raise HTTPException(status_code=400, detail="Expected multipart files.")

        async def bounded_stream():
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > max_body:
                    raise BodyTooLarge("Upload request is too large.")
                yield chunk

        try:
            form = await MultiPartParser(
                request.headers,
                bounded_stream(),
                max_files=limits.max_files,
                max_fields=5,
            ).parse()
        except MultiPartException as exc:
            raise HTTPException(
                status_code=413 if isinstance(exc, BodyTooLarge) else 400,
                detail=str(exc),
            ) from None

        saved: list[dict[str, Any]] = []
        try:
            files = form.getlist("files")
            if not files or any(not isinstance(item, UploadFile) for item in files):
                raise HTTPException(status_code=400, detail="No files.")
            if any(key != "files" for key, _ in form.multi_items()):
                raise HTTPException(
                    status_code=400, detail="Use the files field for every upload."
                )
            if dir is None:
                workspace, folder = workspace_of(space, context), None
            else:
                workspace, folder = locate(space, context, dir)
            workspace = workspace.resolve()
            prefix = space_prefix(space, context, workspace)
            async with locks.setdefault(workspace, asyncio.Lock()):
                with Uploads(workspace, folder) as uploads:
                    try:
                        for item in files:
                            saved.append(
                                await save_upload(
                                    workspace,
                                    item,
                                    uploads,
                                    max_bytes=max_bytes,
                                    quota_bytes=limits.quota_mb * 1024 * 1024,
                                )
                            )
                    except BaseException:
                        # A batch is all-or-nothing: refused batches leave no files
                        # that the client never learned how to refer to.
                        for item in saved:
                            try:
                                uploads.unlink(item["name"])
                            except FileNotFoundError:
                                pass
                        raise
        except UploadError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        finally:
            await form.close()
        if prefix:
            # Named as the chat names that space: project/docs/x.csv.
            for item in saved:
                item["path"] = f"{prefix}/{item['path']}"
                item["url"] = download_url(item["path"])
        return JSONResponse({"files": saved})

    @api.api_route("/api/workspace/files/{path:path}", methods=["GET", "HEAD"])
    async def download(
        request: Request,
        path: str,
        inline: bool = False,
        context: Optional[str] = None,
        space: Any = Depends(current_space),
    ) -> Response:
        """One file of the workspace: its bytes, or a byte range of them.

        The file was opened with ``O_NOFOLLOW`` inside the workspace, and
        :func:`web_chat.media_response.file_response` takes the descriptor from
        here on: ranges, ``ETag``/``If-Range``, ``HEAD`` and ``416`` answer the
        same for a multi-gigabyte file and for a text file.
        """
        try:
            fd, name, size = open_in_workspace(*locate(space, context, path))
        except UploadError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        try:
            media_type, extra_headers = inline_media(fd, name) if inline else (None, {})
        except BaseException:
            os.close(fd)
            raise
        return file_response(
            fd,
            name,
            size=size,
            request=request,
            inline=inline,
            media_type=media_type,
            extra_headers=extra_headers,
        )

    @api.get("/api/workspace/media-probe/{path:path}")
    async def media_probe(
        path: str, context: Optional[str] = None, space: Any = Depends(current_space)
    ) -> JSONResponse:
        """What an MP4/MOV file of the workspace is, as JSON.

        Read from the atom tree alone (web_chat.media_probe): codecs, picture
        size, exact frame rate, duration, bitrate, whether ``moov`` is at the
        start, and the keyframes a player may seek to. A file that is no such
        container is a ``415``.
        """
        try:
            fd, name, size = open_in_workspace(*locate(space, context, path))
        except UploadError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        try:
            probed = await run_in_threadpool(probe_mp4_fd, fd, size)
        finally:
            os.close(fd)
        if probed is None:
            raise HTTPException(
                status_code=415, detail=f"{name} is not an MP4 or MOV file."
            )
        return JSONResponse(probed)
