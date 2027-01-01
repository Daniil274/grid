"""A workspace file as an HTTP response: ranges, an ETag, and its own type.

A video a chat shows plays from this server, and a browser plays it by asking
for byte ranges: the start of the file to read its header, then whatever part
the user seeks to. So *every* download here answers the same way a static file
server does - ``Accept-Ranges: bytes``, ``206 Partial Content`` with a
``Content-Range``, ``416`` for a range no byte of the file satisfies, ``HEAD``
that promises the same bytes without sending them - and carries an ETag taken
from the inode, so a client resuming a range can say which version it has
(``If-Range``) and be answered with the bytes it asked for, or with the whole
new file.

The descriptor comes from :func:`web_chat.uploads.open_in_workspace`, which
walks the workspace with ``O_NOFOLLOW``: this module never opens a path of its
own, so a link planted in the workspace cannot be followed here either. Bytes
are read with ``os.pread`` in ``1 MiB`` blocks from a worker thread - a
multi-gigabyte file never sits in memory, and the descriptor's own offset is
never moved - and the descriptor is closed when the body ends, the client goes
away, or the response is never sent at all.

The media type is the file's own first bytes, never its name: a workspace is
also the agents' to write into, and a ``.mp4`` full of HTML must not become a
page of this origin. Only video and audio a browser may play are served
``inline``; everything else stays an attachment.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from typing import Any, AsyncIterator, Mapping, Optional
from urllib.parse import quote

from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

#: Bytes read from the file at a time: one block the client can show at once.
CHUNK = 1 << 20

#: A workspace file is the agents' to rewrite at any moment, so a cached copy
#: would show yesterday's report. The ETag is still what a player resumes a
#: range with inside one session.
CACHE_NO_STORE = "no-store"
#: For an answer that carries an ETag and may be revalidated instead of refetched.
CACHE_REVALIDATE = "private, max-age=0, must-revalidate"

#: Served with inline media: nothing in the file may run, or load anything, and
#: only this origin's own bytes may be played.
MEDIA_CSP = "default-src 'none'; media-src 'self'"

#: A ``Range`` header; the spec itself is validated after the split.
_RANGE_UNIT = re.compile(r"^\s*bytes\s*=", re.IGNORECASE)


@dataclass(frozen=True)
class ByteRange:
    """One satisfiable range of a file: *length* bytes from *start*."""

    start: int
    length: int

    @property
    def last(self) -> int:
        return self.start + self.length - 1

    def content_range(self, size: int) -> str:
        return f"bytes {self.start}-{self.last}/{size}"


class RangeNotSatisfiable(ValueError):
    """A ``Range`` that names no byte of the file: answered with ``416``."""


def parse_range(header: Optional[str], size: int) -> Optional[ByteRange]:
    """The range *header* asks for, of a file *size* bytes long.

    ``bytes=0-99``, ``bytes=100-`` and ``bytes=-500`` (the last 500 bytes) are
    answered as ranges. Anything else - another unit, several ranges at once (we
    would have to build a multipart body), a spec that is not a range - returns
    ``None``: the whole file is served instead, which the spec allows and a
    browser handles. A range lying wholly outside the file raises
    :class:`RangeNotSatisfiable`.
    """
    if not header or size < 0:
        return None
    if not _RANGE_UNIT.match(header):
        return None
    specs = [part.strip() for part in header.split("=", 1)[1].split(",") if part.strip()]
    if len(specs) != 1:
        return None
    first, dash, last = specs[0].partition("-")
    if not dash:
        return None
    first, last = first.strip(), last.strip()
    if not first:
        if not last.isdigit():
            return None
        suffix = int(last)
        if suffix <= 0 or size <= 0:
            raise RangeNotSatisfiable(header)
        start = max(0, size - suffix)
        return ByteRange(start, size - start)
    if not first.isdigit():
        return None
    start = int(first)
    if start >= size:
        raise RangeNotSatisfiable(header)
    if last:
        if not last.isdigit():
            return None
        end = min(int(last), size - 1)
        if end < start:
            return None
        return ByteRange(start, end - start + 1)
    return ByteRange(start, size - start)


def etag_for(info: os.stat_result) -> str:
    """The ETag of a file opened as *info*: its identity, not a hash of its bytes.

    Device, inode, size and modification time (in nanoseconds, so two writes in
    the same second are still two files). A replaced file has a new inode, and a
    rewritten one a new size or time: the tag changes exactly when the bytes do.
    """
    return f'"{info.st_dev:x}-{info.st_ino:x}-{info.st_size:x}-{info.st_mtime_ns:x}"'


def content_disposition(name: str, inline: bool) -> str:
    """``inline`` for a picture or a video, ``attachment`` for everything else."""
    return f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name)}"


def sniff_media_type(head: bytes) -> Optional[str]:
    """The type of a video or audio file by its first bytes, or ``None``.

    Nothing here is served as a document: a file the browser is told is a video
    is played by a media element and never parsed as a page, which is why only
    formats a media element takes are named at all.
    """
    if len(head) >= 12 and head[:4] == b"RIFF":
        if head[8:12] == b"WAVE":
            return "audio/wav"
        if head[8:12] == b"AVI ":
            return "video/x-msvideo"
        return None
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"M4A ", b"M4B ", b"M4P "):
            return "audio/mp4"
        if brand == b"qt  ":
            return "video/quicktime"
        if brand in (b"heic", b"heix", b"mif1", b"msf1", b"avif"):
            return None  # a picture, and not one a browser shows from here
        return "video/mp4"
    if head[:4] == b"OggS":
        return "audio/ogg"
    if head.startswith(b"fLaC"):
        return "audio/flac"
    if head.startswith(b"ID3"):
        return "audio/mpeg"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm" if b"webm" in head else "video/x-matroska"
    if head[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return "video/mpeg"
    if len(head) >= 2 and head[0] == 0xFF and head[1] & 0xF6 == 0xF0:
        return "audio/aac"  # ADTS
    if _mpeg_audio_frame(head):
        return "audio/mpeg"
    return None


def _mpeg_audio_frame(head: bytes) -> bool:
    """An MP3 without an ID3 tag: a frame header with a valid layer, rate and
    bitrate (and not the ``FF FE`` that opens UTF-16 text)."""
    if len(head) < 3 or head[0] != 0xFF or head[1] & 0xE0 != 0xE0 or head[1] == 0xFE:
        return False
    layer, bitrate, rate = (head[1] >> 1) & 3, head[2] >> 4, (head[2] >> 2) & 3
    return layer != 0 and bitrate not in (0, 15) and rate != 3


class MediaFileResponse(Response):
    """*length* bytes of *fd* from *start*, in :data:`CHUNK` blocks.

    The response owns the descriptor and closes it when it is done - after the
    last block, when the client disconnects, or when the send raises. Each block
    is read with ``os.pread`` in a worker thread, so the event loop is never held
    up by a disk and a dozen streams at once cost a dozen threads at most.
    """

    media_type = "application/octet-stream"
    chunk_size = CHUNK

    def __init__(
        self,
        fd: int,
        *,
        start: int = 0,
        length: Optional[int] = None,
        status_code: int = 200,
        headers: Optional[Mapping[str, str]] = None,
        media_type: Optional[str] = None,
        background: Optional[BackgroundTask] = None,
    ) -> None:
        self._fd: Optional[int] = fd
        self._start = max(0, start)
        self._remaining = length
        self.status_code = status_code
        self.media_type = self.media_type if media_type is None else media_type
        self.background = background
        self.init_headers(headers)

    def close(self) -> None:
        """Close the descriptor; called more than once, closes it once."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        _close(fd)

    async def aclose(self) -> None:
        """Закрыть дескриптор вне event loop; дождаться закрытия при отмене."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        task = asyncio.create_task(run_in_threadpool(_close, fd))
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if task.done() and not task.cancelled():
            task.result()

    async def blocks(self) -> AsyncIterator[bytes]:
        """The body: *length* bytes from *start*, read where they lie."""
        fd = self._fd
        offset = self._start
        remaining = self._remaining
        while fd is not None and (remaining is None or remaining > 0):
            count = self.chunk_size if remaining is None else min(self.chunk_size, remaining)
            try:
                block = await run_in_threadpool(os.pread, fd, count, offset)
            except OSError:  # the file went away under the descriptor
                return
            if not block:
                return
            offset += len(block)
            if remaining is not None:
                remaining -= len(block)
            yield block

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await send(
                {"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers}
            )
            async for block in self.blocks():
                await send({"type": "http.response.body", "body": block, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            try:
                await self.aclose()
            finally:
                if self.background is not None:
                    await self.background()


def _close(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def _unsatisfiable(fd: int, etag: str, size: int, cache_control: str) -> Response:
    """``416``: the range names no byte, and the client is told how long the file is."""
    _close(fd)
    return Response(
        status_code=416,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes */{size}",
            "ETag": etag,
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
        },
    )


def file_response(
    fd: int,
    name: str,
    *,
    size: Optional[int] = None,
    request: Any = None,
    inline: bool = False,
    media_type: Optional[str] = None,
    extra_headers: Optional[Mapping[str, str]] = None,
    cache_control: str = CACHE_NO_STORE,
) -> Response:
    """The response that serves *fd* - a file already opened inside the workspace.

    *size* is the length the file had when it was opened, and the body is bounded
    by it: an agent may rewrite the file while the user downloads it, and a
    ``Content-Length`` describing the old bytes while the body is the new ones
    breaks the download. When the file no longer matches, its length is simply
    not promised (and no ETag is given), as a live stream should.

    *media_type* is what the file turned out to be (see :func:`sniff_media_type`);
    a file nothing was sniffed from is an ``application/octet-stream``
    attachment. *request* carries ``Range``, ``If-Range`` and the method: without
    one, the whole file is served from the start.
    """
    try:
        info = os.fstat(fd)
        etag = etag_for(info)
        snapshot = info.st_size if size is None else size
        stale = info.st_size != snapshot
        declared = media_type
        serve_inline = inline and declared is not None
        media_type = declared or "application/octet-stream"

        headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            "Content-Disposition": content_disposition(name, serve_inline),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": cache_control,
        }
        if serve_inline and media_type.split("/", 1)[0] in ("video", "audio"):
            headers["Content-Security-Policy"] = MEDIA_CSP
        headers.update(extra_headers or {})

        status_code = 200
        start, length = 0, max(0, snapshot)
        ranged = False
        method = getattr(request, "method", "GET") if request is not None else "GET"
        if not stale:
            headers["ETag"] = etag
            if request is not None and method in ("GET", "HEAD"):
                # If-Range: the client asks for bytes of the version it has.
                # When the tag is not ours, the whole new file is the answer.
                validator = request.headers.get("if-range")
                if validator is None or validator.strip() == etag:
                    try:
                        wanted = parse_range(request.headers.get("range"), snapshot)
                    except RangeNotSatisfiable:
                        return _unsatisfiable(fd, etag, snapshot, cache_control)
                    if wanted is not None:
                        status_code, ranged = 206, True
                        start, length = wanted.start, wanted.length
                        headers["Content-Range"] = wanted.content_range(snapshot)
            headers["Content-Length"] = str(length)

        if method == "HEAD":
            _close(fd)
            return Response(status_code=status_code, headers=headers, media_type=media_type)
        return MediaFileResponse(
            fd,
            start=start,
            length=length,
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )
    except BaseException:
        _close(fd)
        raise
