"""Resumable chunked uploads of very large files into a space.

A browser cannot hand a very large file to one ``POST /api/workspace/uploads``: the
multipart body would have to arrive whole, a connection survives minutes at
best, and a drop at 97% means starting over. So a large file is sent in chunks,
each one its own short request, and the server assembles it in place:

    POST   /api/workspace/uploads/sessions                      create, or resume by fingerprint
    GET    /api/workspace/uploads/sessions/{id}                 which chunks are already here
    HEAD   /api/workspace/uploads/sessions/{id}                 the same, without a body
    PUT    /api/workspace/uploads/sessions/{id}/chunks/{index}  one chunk, at its own offset
    POST   /api/workspace/uploads/sessions/{id}/complete        publish the file
    DELETE /api/workspace/uploads/sessions/{id}                 give up and drop the bytes

An unfinished upload lives in ``<space>/.grid-upload-sessions/``: a ``.part``
file of the whole final size, written at its offsets, and a small ``.json``
record beside it - the name it will take, its size, the chunk size it was
started with, and a bitmap of the chunks that arrived (compact ``[start, end]``
ranges). The part file is preallocated the moment the session opens
(``posix_fallocate``, or ``ftruncate`` where the system cannot), so the disk
room is claimed before a byte of the file is sent: an upload that cannot
finish is refused at the start, not at the last chunk.

Every chunk is written with ``pwrite`` at ``index * chunk_size``, in a worker
thread (``asyncio.to_thread``), so re-sending a chunk whose answer was lost
writes the same bytes to the same place: idempotent, and no reassembly pass at
the end - finishing is a ``fsync`` and a link into the target folder, not a
copy. The client may send ``X-Chunk-Sha256`` with a chunk; a chunk whose digest
does not match is refused and not marked as received.

A session is found again by what identifies the file - the target folder, the
name, the size and the client's ``fingerprint`` (a hash of the name, the size
and a hash of the file's sample blocks) - never by the client's address: a new
network address, a reloaded page or a second tab picks the same session up
where it stopped. Quota is counted against the folder the file lands in, and against the
whole size of the uploads still in flight (``used_bytes + reserved_bytes``), so
ten half-finished uploads cannot overrun it between them. Sessions nobody has
touched for ``session_ttl_hours`` are swept away by the next request to that
space.

The store is written to be held twice: the workspace routes register it as they
are (:func:`register_chunked_upload_routes`, for a chat's own space, its
project's and its user's), and a space without an account of its own - a public
project page - mounts :func:`create_chunked_uploads_router` with its own
``resolve``, so the same resumable upload serves both. Nothing here trusts a
path from the client: the sessions directory and the target folder are reached
one component at a time without following a link (utils.confined_fs), exactly
as web_chat.uploads does for a plain upload.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from utils.confined_fs import SUPPORTED as BY_DESCRIPTOR
from utils.confined_fs import LinkRefused, _walk
from web_chat.files.uploads import (
    O_BINARY,
    UPLOADS_DIR,
    UploadError,
    Uploads,
    download_url,
    keep_ownership,
    locate,
    safe_name,
)

MB = 1024 * 1024

#: Where the unfinished uploads of a space wait; a service directory of its own
#: so a swept session never touches the user's files.
SESSIONS_DIR = ".grid-upload-sessions"
META_SUFFIX = ".json"
PART_SUFFIX = ".part"
TMP_PREFIX = "."
#: Зашифрованные chunk'и opt-in защищённой сессии: ``<session_id>.<index>.chunk``.
CHUNK_SUFFIX = ".chunk"

#: The state a record may be in; ``complete`` removes the record, so only an
#: open one is ever read back.
STATE_OPEN = "open"

#: What a policy that predates the chunked settings falls back to. Eight
#: megabytes keeps a chunk short enough that a phone's uplink shows movement
#: (and a retry costs seconds), yet long enough that a fast wired connection
#: does not spend its time in request overhead.
DEFAULT_CHUNK_MB = 8
DEFAULT_TTL_HOURS = 48
MAX_CHUNK_MB = 64

#: A session identifier is a digest: nothing a client writes ever becomes a path.
SESSION_ID = re.compile(r"[0-9a-f]{32}")

#: Errors an ``os.link`` may answer with where the link cannot be made in place
#: (a mounted folder, a filesystem without hard links); the bytes are copied then.
_LINK_FALLBACK = {
    value
    for value in (
        errno.EXDEV,
        errno.EPERM,
        errno.EACCES,
        errno.EMLINK,
        errno.EINVAL,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOSYS", None),
    )
    if value is not None
}

#: The same, for ``posix_fallocate``: the system has it but cannot use it here,
#: so the file is sized by ``ftruncate`` instead. Running out of room is not one
#: of these - that is the answer the client must get.
_FALLOCATE_FALLBACK = {
    value
    for value in (
        errno.EOPNOTSUPP,
        errno.ENOSYS,
        errno.EINVAL,
        errno.ENODEV,
        errno.EXDEV,
        getattr(errno, "ENOTSUP", None),
    )
    if value is not None
}


class ChunkedUploadError(ValueError):
    """A chunked upload that cannot go on as asked; the message is for the user."""

    code = "invalid"
    status_code = status.HTTP_400_BAD_REQUEST


class UploadsDisabled(ChunkedUploadError):
    code = "disabled"
    status_code = status.HTTP_403_FORBIDDEN


class QuotaExceeded(ChunkedUploadError):
    code = "quota"
    status_code = 413


class SessionNotFound(ChunkedUploadError, KeyError):
    code = "not_found"
    status_code = status.HTTP_404_NOT_FOUND

    def __str__(self) -> str:  # KeyError.__str__ would wrap the message in quotes
        return str(self.args[0]) if self.args else "No such upload session"


class ChunkMismatch(ChunkedUploadError):
    code = "chunk_mismatch"


class IncompleteUpload(ChunkedUploadError):
    code = "incomplete"


# -- where a file lands ------------------------------------------------------


@dataclass(frozen=True)
class UploadTarget:
    """The folder of a space a finished file lands in.

    *root* is the space root: the unfinished uploads live beside it in
    :data:`SESSIONS_DIR`, and its owner is the owner of what the server makes.
    *parts* are the names from *root* down to the folder; *prefix* is what a
    client calls the folder (``uploads``, ``docs``, ``""`` for the root), and
    *mkdir* says the folder is the default ``uploads/``, made when missing.
    """

    root: Path
    parts: tuple[str, ...] = ()
    prefix: str = ""
    mkdir: bool = False

    @property
    def directory(self) -> Path:
        return self.root.joinpath(*self.parts)

    def folder(self) -> Optional[str]:
        """The folder as :class:`web_chat.uploads.Uploads` takes it: ``None``
        for the default ``uploads/``, ``""`` for the root itself."""
        return None if self.mkdir else "/".join(self.parts)


def _folder_parts(folder: str) -> list[str]:
    """The names of workspace folder *folder*; refused when it climbs out."""
    parts = [part for part in str(folder or "").replace("\\", "/").split("/") if part not in ("", ".")]
    if any(part == ".." or "\0" in part for part in parts):
        raise ChunkedUploadError("No such folder.")
    return parts


def target_for_root(root: Path, folder: Optional[str] = None) -> UploadTarget:
    """The target *folder* names below space *root*; ``None`` is ``uploads/``,
    made when missing, exactly as a plain upload does it."""
    root = Path(root).resolve()
    if folder is None:
        return UploadTarget(root=root, parts=(UPLOADS_DIR,), prefix=UPLOADS_DIR, mkdir=True)
    parts = tuple(_folder_parts(folder))
    return UploadTarget(root=root, parts=parts, prefix="/".join(parts), mkdir=False)


def workspace_target(space: Any, context: Optional[str], directory: Optional[str] = None) -> UploadTarget:
    """The target of chat *context* a client's ``dir`` names, in the space that
    path belongs to (:func:`web_chat.uploads.locate`): ``project/...`` and
    ``user/...`` reach the other spaces of a chat, any other path its own."""
    workspace, folder = locate(space, context, directory)
    return target_for_root(Path(workspace), None if directory is None else folder)


def target_from_meta(root: Path, meta: dict[str, Any]) -> UploadTarget:
    """The target a session's own record names - where its file lands even when
    the finishing request forgot the ``dir`` it was started with."""
    parts = tuple(str(part) for part in meta.get("parts") or ())
    return UploadTarget(
        root=Path(root),
        parts=parts,
        prefix=str(meta.get("dir") or ""),
        mkdir=bool(meta.get("mkdir")),
    )


# -- small file helpers ------------------------------------------------------


def _plain_dir(path: Path) -> bool:
    """A real directory, not a link and not a Windows junction."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not getattr(info, "st_reparse_tag", 0)
    )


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


def _dumps(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise ChunkedUploadError("The disk stopped taking the data.")
        view = view[written:]


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    """Write *data* at *offset*, whatever the system splits it into."""
    view = memoryview(data)
    position = offset
    while view:
        written = os.pwrite(fd, view, position)
        if written <= 0:
            raise ChunkedUploadError("The disk stopped taking the chunk.")
        view = view[written:]
        position += written


def _preallocate(fd: int, size: int) -> None:
    """Claim *size* bytes for *fd* before any of them is sent.

    ``posix_fallocate`` marks the blocks as taken, so a full disk answers now
    rather than at the last chunk. Where the filesystem cannot do that, the
    file is merely stretched: the same file, without the reservation.
    """
    if size <= 0:
        return
    fallocate = getattr(os, "posix_fallocate", None)
    if fallocate is not None:
        try:
            fallocate(fd, 0, size)
            return
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)) or exc.errno is None:
                raise ChunkedUploadError(
                    "Not enough room on the disk for this file."
                ) from None
            if exc.errno not in _FALLOCATE_FALLBACK:
                raise ChunkedUploadError(f"The file cannot be reserved: {exc.strerror or exc}.") from None
    os.ftruncate(fd, size)


# -- the bitmap of received chunks ------------------------------------------
#
# A record keeps ``ranges`` - inclusive ``[start, end]`` pairs, merged as chunks
# arrive. Contiguous uploads (what a browser does) stay one pair however many
# chunks they carry, so the record stays small at any size; the API still answers
# a plain list of indices, which is what a client resumes from.


def _normalise_ranges(raw: Any) -> list[list[int]]:
    ranges: list[list[int]] = []
    for item in raw or ():
        try:
            start, end = int(item[0]), int(item[1])
        except (TypeError, IndexError, ValueError):
            continue
        if start >= 0 and end >= start:
            ranges.append([start, end])
    ranges.sort()
    return ranges


def _add_chunk(ranges: list[list[int]], index: int) -> list[list[int]]:
    """Mark chunk *index* received, merging the range it touches."""
    low, high = index, index
    rest: list[list[int]] = []
    for start, end in ranges:
        if end + 1 < low or start > high + 1:
            rest.append([start, end])
        else:
            low, high = min(low, start), max(high, end)
    rest.append([low, high])
    rest.sort()
    return rest


def _received_count(ranges: Sequence[Sequence[int]]) -> int:
    return sum(int(end) - int(start) + 1 for start, end in ranges)


def _expand_ranges(ranges: Sequence[Sequence[int]]) -> list[int]:
    return [index for start, end in ranges for index in range(int(start), int(end) + 1)]


# -- directories -------------------------------------------------------------


class _Dir:
    """A directory held by a descriptor where the system opens relative to one
    (Linux), and by a checked path elsewhere; never reached through a link."""

    def __init__(self, fd: Optional[int], path: Path) -> None:
        self._fd = fd
        self.path = Path(path)

    @property
    def here(self) -> Any:
        return self._fd if self._fd is not None else self.path

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> "_Dir":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def open(self, name: str, flags: int, mode: int = 0o644) -> int:
        if self._fd is not None:
            return os.open(name, flags | os.O_NOFOLLOW, mode, dir_fd=self._fd)
        return os.open(self.path / name, flags | os.O_NOFOLLOW, mode)

    def create(self, name: str) -> int:
        """A descriptor of the new file *name*; an existing name, link or not, is refused."""
        return self.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY)

    def read(self, name: str) -> bytes:
        fd = self.open(name, os.O_RDONLY | O_BINARY)
        try:
            blocks = []
            while block := os.read(fd, 256 * 1024):
                blocks.append(block)
            return b"".join(blocks)
        finally:
            os.close(fd)

    def write_atomic(self, name: str, data: bytes) -> None:
        """*data* becomes the whole file *name*: a reader sees the old record or
        the new one, never half of either."""
        temporary = f"{TMP_PREFIX}{name}.tmp"
        fd = self.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_BINARY)
        try:
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        self.replace(temporary, name)

    def replace(self, source: str, target: str) -> None:
        if self._fd is not None:
            os.replace(source, target, src_dir_fd=self._fd, dst_dir_fd=self._fd)
        else:
            os.replace(self.path / source, self.path / target)

    def unlink(self, name: str) -> None:
        if self._fd is not None:
            os.unlink(name, dir_fd=self._fd)
        else:
            os.unlink(self.path / name)

    def unlink_quiet(self, name: str) -> None:
        try:
            self.unlink(name)
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def exists(self, name: str) -> bool:
        try:
            self.stat(name)
        except OSError:
            return False
        return True

    def stat(self, name: str) -> os.stat_result:
        if self._fd is not None:
            return os.stat(name, dir_fd=self._fd, follow_symlinks=False)
        return os.lstat(self.path / name)

    def mtime(self, name: str) -> float:
        try:
            return float(self.stat(name).st_mtime)
        except OSError:
            return 0.0

    def names(self) -> list[str]:
        return sorted(os.listdir(self.here))

    def link_into(self, other: "_Dir", name: str, destination: str) -> None:
        """Give the inode *name* of this directory the second name *destination*
        in *other*: no bytes move, and an existing name is never replaced."""
        if self._fd is not None and other._fd is not None:
            os.link(name, destination, src_dir_fd=self._fd, dst_dir_fd=other._fd, follow_symlinks=False)
            return
        os.link(self.path / name, other.path / destination, follow_symlinks=False)


def _open_sessions(root: Path) -> _Dir:
    """``<space>/.grid-upload-sessions``, made when missing, never through a link."""
    root = Path(root)
    path = root / SESSIONS_DIR
    if BY_DESCRIPTOR:
        try:
            fd = _walk(root, [SESSIONS_DIR], create=True)
        except LinkRefused:
            raise ChunkedUploadError(
                f"{SESSIONS_DIR} is a link; move it away to upload large files."
            ) from None
        except FileNotFoundError:
            raise ChunkedUploadError("No such folder.") from None
        except OSError:
            raise ChunkedUploadError(f"{SESSIONS_DIR} cannot be opened.") from None
        return _Dir(fd, path)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    if not _plain_dir(path):
        raise ChunkedUploadError(f"{SESSIONS_DIR} is not a plain directory; move it away to upload large files.")
    return _Dir(None, path)


def _open_target(target: UploadTarget) -> _Dir:
    """The folder a finished file lands in, made when it is the default
    ``uploads/`` and reached without following a link either way."""
    root = Path(target.root)
    parts = list(target.parts)
    if BY_DESCRIPTOR:
        try:
            fd = _walk(root, parts, create=target.mkdir)
        except (FileNotFoundError, NotADirectoryError, LinkRefused):
            raise ChunkedUploadError("No such folder.") from None
        except OSError:
            raise ChunkedUploadError("No such folder.") from None
        return _Dir(fd, target.directory)
    if target.mkdir:
        try:
            os.makedirs(target.directory, exist_ok=True)
        except OSError:
            raise ChunkedUploadError("No such folder.") from None
    if not _plain_dir(target.directory):
        raise ChunkedUploadError("No such folder.")
    return _Dir(None, target.directory)


def _uploads_of(target: UploadTarget) -> Uploads:
    """The target as the plain upload route sees it: the same folder, the same
    quota, the same names - so both ways of uploading share one accounting."""
    try:
        return Uploads(target.root, target.folder())
    except UploadError as exc:
        raise ChunkedUploadError(str(exc)) from None


def _setting(policy: Any, name: str, default: int) -> int:
    value = getattr(policy, name, default)
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


# -- the store ---------------------------------------------------------------


class UploadSessionStore:
    """The unfinished uploads of the spaces one server serves.

    Every record and every byte lives under the space's own root, so a user's
    sessions are the files of that user's space and nothing else: two users, two
    chats with spaces of their own, are isolated by the filesystem itself.
    """

    def __init__(
        self,
        policy: Callable[[], Any],
        *,
        clock: Callable[[], float] = time.time,
        blob_codec: Any = None,
    ) -> None:
        self._policy = policy
        self._clock = clock
        # Opt-in: если задан ChunkedBlobCodec, chunk'и сессии хранятся на диске
        # только зашифрованными (GRC2 chunked AEAD), а complete() расшифровывает
        # их атомарно в живой workspace. По умолчанию поведение прежнее.
        self._blob_codec = blob_codec
        self._guard = threading.Lock()
        self._locks: dict[Path, threading.RLock] = {}
        self._roots: set[Path] = set()

    # -- settings ------------------------------------------------------------
    def _lock_for(self, root: Path) -> threading.RLock:
        root = Path(root)
        with self._guard:
            lock = self._locks.get(root)
            if lock is None:
                lock = self._locks[root] = threading.RLock()
            self._roots.add(root)
            return lock

    def _ttl_seconds(self) -> float:
        return float(_setting(self._policy(), "session_ttl_hours", DEFAULT_TTL_HOURS)) * 3600.0

    def _chunk_bytes(self, requested: Optional[int]) -> int:
        policy = self._policy()
        largest = max(1, min(_setting(policy, "chunk_size_mb", DEFAULT_CHUNK_MB), MAX_CHUNK_MB))
        if requested is None:
            return largest * MB
        return max(1, min(int(requested), largest)) * MB

    def _quota_bytes(self) -> int:
        return _setting(self._policy(), "quota_mb", 1048576) * MB

    def _max_bytes(self) -> int:
        return _setting(self._policy(), "max_file_mb", 32768) * MB

    def _require_enabled(self) -> Any:
        policy = self._policy()
        if not getattr(policy, "enabled", True):
            raise UploadsDisabled("File uploads are off on this server.")
        return policy

    # -- records -------------------------------------------------------------
    def _load(self, sessions: _Dir, session_id: str) -> Optional[dict[str, Any]]:
        try:
            raw = sessions.read(session_id + META_SUFFIX)
        except OSError:
            return None
        try:
            meta = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return meta if isinstance(meta, dict) else None

    def _save(self, sessions: _Dir, session_id: str, meta: dict[str, Any]) -> None:
        sessions.write_atomic(session_id + META_SUFFIX, _dumps(meta))

    def _discard(self, sessions: _Dir, session_id: str) -> None:
        sessions.unlink_quiet(session_id + PART_SUFFIX)
        sessions.unlink_quiet(session_id + META_SUFFIX)
        for name in self._chunk_names(sessions, session_id):
            sessions.unlink_quiet(name)

    @staticmethod
    def _chunk_names(sessions: _Dir, session_id: str) -> list[str]:
        """Файлы зашифрованных chunk'ов одной сессии."""
        prefix = session_id + "."
        found: list[str] = []
        for name in sessions.names():
            if not (name.startswith(prefix) and name.endswith(CHUNK_SUFFIX)):
                continue
            middle = name[len(prefix): -len(CHUNK_SUFFIX)]
            if middle.isdigit():
                found.append(name)
        return found

    @staticmethod
    def _session_blob_id(root: Path, session_id: str) -> str:
        """AAD-привязка chunk'ов к конкретному пространству и сессии."""
        root_hash = hashlib.sha256(str(Path(root).resolve()).encode("utf-8")).hexdigest()[:16]
        return f"chunked-upload/{root_hash}/{session_id}"

    # -- the view a client gets ---------------------------------------------
    def _status_view(self, meta: dict[str, Any], session_id: str) -> dict[str, Any]:
        ranges = _normalise_ranges(meta.get("ranges"))
        chunk_size = int(meta.get("chunk_size") or 0)
        size = int(meta.get("size") or 0)
        received = 0
        for start, end in ranges:
            received += min(size, (int(end) + 1) * chunk_size) - int(start) * chunk_size
        updated = float(meta.get("updated_at") or 0)
        return {
            "session_id": session_id,
            "filename": str(meta.get("filename") or ""),
            "size": size,
            "chunk_size": chunk_size,
            "total_chunks": int(meta.get("total_chunks") or 0),
            "received_chunks": _expand_ranges(ranges),
            "received_ranges": ranges,
            "received_bytes": max(0, received),
            "dir": str(meta.get("dir") or ""),
            "content_type": str(meta.get("content_type") or "application/octet-stream"),
            "created_at": float(meta.get("created_at") or 0),
            "updated_at": updated,
            "expires_at": updated + self._ttl_seconds() if updated else 0.0,
        }

    # -- quota ---------------------------------------------------------------
    def reserved_bytes(self, target: UploadTarget, *, exclude: Optional[str] = None) -> int:
        """What the unfinished uploads into this very folder still claim."""
        reserved = 0
        sessions = _open_sessions(target.root)
        try:
            for entry in sessions.names():
                if not entry.endswith(META_SUFFIX):
                    continue
                session_id = entry[: -len(META_SUFFIX)]
                if session_id == exclude:
                    continue
                meta = self._load(sessions, session_id)
                if not meta or meta.get("state") != STATE_OPEN:
                    continue
                if list(meta.get("parts") or ()) != list(target.parts):
                    continue
                try:
                    reserved += int(meta.get("size") or 0)
                except (TypeError, ValueError):
                    continue
        finally:
            sessions.close()
        return reserved

    def used_bytes(self, target: UploadTarget) -> int:
        """What the folder holds now - the same figure a plain upload is refused by."""
        with _uploads_of(target) as uploads:
            return uploads.used_bytes()

    # -- create or resume ----------------------------------------------------
    def open_session(
        self,
        target: UploadTarget,
        *,
        filename: str,
        size: int,
        fingerprint: str = "",
        chunk_size_mb: Optional[int] = None,
        content_type: Optional[str] = None,
    ) -> tuple[dict[str, Any], bool]:
        """The session this file already has, or a new one; and whether it was made.

        The identity of a file is (folder, name, size, fingerprint), hashed into
        the session id itself: a reloaded page, a second tab or a new address
        after a dropped connection names the same session and gets its chunks
        back.
        """
        policy = self._require_enabled()
        size = int(size)
        if size < 0:
            raise ChunkedUploadError("A file cannot be smaller than zero bytes.")
        largest = self._max_bytes()
        if size > largest:
            raise ChunkedUploadError(f"The file is larger than {largest // MB} MB, the most this server takes.")
        name = safe_name(filename or "file")
        digest = hashlib.sha256(str(fingerprint or "").encode("utf-8")).hexdigest()
        material = "\0".join(("/".join(target.parts), name, str(size), digest))
        session_id = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
        chunk_size = self._chunk_bytes(chunk_size_mb)
        now = self._clock()
        root = Path(target.root)

        with self._lock_for(root):
            sessions = _open_sessions(root)
            try:
                existing = self._load(sessions, session_id)
                if existing is not None:
                    same = (
                        existing.get("state") == STATE_OPEN
                        and str(existing.get("filename") or "") == name
                        and int(existing.get("size") or -1) == size
                        and str(existing.get("fingerprint") or "") == digest
                        and list(existing.get("parts") or ()) == list(target.parts)
                        and bool(existing.get("protected", False)) == bool(self._blob_codec)
                        and sessions.exists(session_id + PART_SUFFIX)
                    )
                    if same:
                        existing["updated_at"] = now
                        self._save(sessions, session_id, existing)
                        self._gc_locked(sessions, self._ttl_seconds(), now)
                        return self._status_view(existing, session_id), False
                    # A record of something else, or of bytes that are gone.
                    self._discard(sessions, session_id)

                used = self.used_bytes(target)
                reserved = self.reserved_bytes(target, exclude=session_id)
                quota = self._quota_bytes()
                if used + reserved + size > quota:
                    raise QuotaExceeded(
                        f"This folder holds {quota // MB} MB at most; "
                        f"{used // MB} MB are used and {reserved // MB} MB are still uploading."
                    )

                fd = sessions.create(session_id + PART_SUFFIX)
                try:
                    keep_ownership(root, fd)
                    if self._blob_codec is None:
                        _preallocate(fd, size)
                except BaseException:
                    os.close(fd)
                    self._discard(sessions, session_id)
                    raise
                os.close(fd)

                meta = {
                    "state": STATE_OPEN,
                    "protected": bool(self._blob_codec),
                    "filename": name,
                    "size": size,
                    "parts": list(target.parts),
                    "dir": target.prefix,
                    "mkdir": bool(target.mkdir),
                    "chunk_size": chunk_size,
                    "total_chunks": math.ceil(size / chunk_size) if chunk_size else 0,
                    "fingerprint": digest,
                    "content_type": str(content_type or "application/octet-stream")[:255],
                    "ranges": [],
                    "created_at": now,
                    "updated_at": now,
                }
                self._save(sessions, session_id, meta)
                self._gc_locked(sessions, self._ttl_seconds(), now)
                return self._status_view(meta, session_id), True
            finally:
                sessions.close()

    # -- one chunk -----------------------------------------------------------
    def write_chunk(
        self,
        target: UploadTarget,
        session_id: str,
        index: int,
        data: bytes,
        *,
        sha256: Optional[str] = None,
    ) -> dict[str, Any]:
        """Write chunk *index* at its own offset; the same chunk twice is the
        same bytes in the same place, which is what makes a retry safe."""
        session_id = _check_id(session_id)
        payload = bytes(data)
        root = Path(target.root)
        lock = self._lock_for(root)
        sessions: Optional[_Dir] = None
        fd: Optional[int] = None
        try:
            with lock:
                sessions = _open_sessions(root)
                meta = self._load(sessions, session_id)
                if meta is None or meta.get("state") != STATE_OPEN:
                    raise SessionNotFound("No such upload session.")
                expected = _expected_length(meta, index)
                if expected is None:
                    raise ChunkedUploadError(
                        f"No such chunk: this file has {int(meta.get('total_chunks') or 0)}."
                    )
                if len(payload) != expected:
                    raise ChunkedUploadError(f"Chunk {index} must be {expected} bytes, got {len(payload)}.")
                if sha256 is not None and not _same_digest(payload, sha256):
                    raise ChunkMismatch(f"Chunk {index} does not match its X-Chunk-Sha256.")
                if self._blob_codec is not None:
                    # Opt-in: chunk на диске только в зашифрованном виде.
                    blob_id = self._session_blob_id(root, session_id)
                    try:
                        sealed = self._blob_codec.seal_chunk(blob_id, index, payload)
                    except Exception as exc:
                        raise ChunkedUploadError(
                            "The protected upload failed encryption."
                        ) from exc
                    sessions.write_atomic(f"{session_id}.{index}{CHUNK_SUFFIX}", sealed)
                    ranges = _add_chunk(_normalise_ranges(meta.get("ranges")), index)
                    meta["ranges"] = ranges
                    meta["updated_at"] = self._clock()
                    self._save(sessions, session_id, meta)
                    return self._status_view(meta, session_id)
                fd = sessions.open(session_id + PART_SUFFIX, os.O_RDWR | O_BINARY)
                offset = index * int(meta["chunk_size"])

            # The bytes go in outside the lock: they are the slow part, and two
            # chunks of one file never touch the same offset.
            _pwrite_all(fd, payload, offset)
            os.close(fd)
            fd = None

            with lock:
                meta = self._load(sessions, session_id)
                if meta is None or meta.get("state") != STATE_OPEN:
                    raise SessionNotFound("The upload session ended while its chunk was being written.")
                ranges = _add_chunk(_normalise_ranges(meta.get("ranges")), index)
                meta["ranges"] = ranges
                meta["updated_at"] = self._clock()
                self._save(sessions, session_id, meta)
                return self._status_view(meta, session_id)
        finally:
            if fd is not None:
                os.close(fd)
            if sessions is not None:
                sessions.close()

    # -- read a session ------------------------------------------------------
    def status(self, target: UploadTarget, session_id: str) -> dict[str, Any]:
        session_id = _check_id(session_id)
        sessions = _open_sessions(target.root)
        try:
            meta = self._load(sessions, session_id)
            if meta is None or meta.get("state") != STATE_OPEN:
                raise SessionNotFound("No such upload session.")
            return self._status_view(meta, session_id)
        finally:
            sessions.close()

    # -- publish -------------------------------------------------------------
    def complete(self, target: UploadTarget, session_id: str) -> dict[str, Any]:
        """Publish the file: durable first, then a second name in the target
        folder - the bytes are never copied, and no existing file is replaced."""
        session_id = _check_id(session_id)
        root = Path(target.root)
        lock = self._lock_for(root)
        with lock:
            sessions = _open_sessions(root)
            try:
                meta = self._load(sessions, session_id)
                if meta is None or meta.get("state") != STATE_OPEN:
                    raise SessionNotFound("No such upload session.")
                ranges = _normalise_ranges(meta.get("ranges"))
                total = int(meta.get("total_chunks") or 0)
                received = _received_count(ranges)
                if received != total:
                    raise IncompleteUpload(f"{total - received} of {total} chunks are still missing.")

                final = target_from_meta(root, meta)
                destination = _open_target(final)
                try:
                    with _uploads_of(final) as uploads:
                        name = _free_name(set(uploads.names()), str(meta.get("filename") or "file"))
                    if self._blob_codec is None:
                        part = session_id + PART_SUFFIX
                        _sync_file(sessions, part)
                        try:
                            sessions.link_into(destination, part, name)
                        except OSError as exc:
                            if exc.errno not in _LINK_FALLBACK:
                                raise ChunkedUploadError(
                                    f"The file cannot be put away: {exc.strerror or exc}."
                                ) from None
                            _copy_into(sessions, part, destination, name, root)
                        sessions.unlink_quiet(part)
                        sessions.unlink_quiet(session_id + META_SUFFIX)
                    else:
                        self._complete_protected(
                            sessions, destination, root, session_id, meta, total, name
                        )
                        self._discard(sessions, session_id)
                finally:
                    destination.close()

                prefix = str(meta.get("dir") or "")
                path = f"{prefix}/{name}" if prefix else name
                return {
                    "path": path,
                    "name": name,
                    "bytes": int(meta.get("size") or 0),
                    "type": str(meta.get("content_type") or "application/octet-stream"),
                    "url": download_url(path),
                    "session_id": session_id,
                }
            finally:
                sessions.close()

    def _complete_protected(
        self,
        sessions: _Dir,
        destination: _Dir,
        root: Path,
        session_id: str,
        meta: dict[str, Any],
        total: int,
        name: str,
    ) -> None:
        """Расшифровать chunk'и в временный файл и опубликовать атомарно.

        Временный файл живёт в каталоге сессий (``.tmp``), расшифровывается
        последовательно по индексам, fsync'ится и публикуется через
        ``link_into`` (или копию на ФС без hardlink). При любом сбое временный
        файл удаляется, цель не появляется.
        """
        blob_id = self._session_blob_id(root, session_id)
        temp_name = f"{TMP_PREFIX}{session_id}.{uuid.uuid4().hex}.dec.tmp"
        fd = sessions.create(temp_name)
        try:
            try:
                handle = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with handle:
                keep_ownership(root, handle.fileno())
                written = 0
                for index in range(total):
                    chunk_name = f"{session_id}.{index}{CHUNK_SUFFIX}"
                    try:
                        blob = sessions.read(chunk_name)
                    except OSError:
                        raise IncompleteUpload(f"Chunk {index} is missing.") from None
                    try:
                        plain = self._blob_codec.open_chunk(blob_id, index, blob)
                    except Exception as exc:
                        raise ChunkedUploadError(
                            f"Chunk {index} failed its integrity check."
                        ) from exc
                    expected = _expected_length(meta, index)
                    if expected is None or len(plain) != expected:
                        raise ChunkedUploadError(f"Chunk {index} has the wrong length.")
                    handle.write(plain)
                    written += len(plain)
                if written != int(meta.get("size") or 0):
                    raise ChunkedUploadError("The protected upload is incomplete.")
                handle.flush()
                os.fsync(handle.fileno())
            _sync_file(sessions, temp_name)
            try:
                sessions.link_into(destination, temp_name, name)
            except OSError as exc:
                if exc.errno not in _LINK_FALLBACK:
                    raise ChunkedUploadError(
                        f"The file cannot be put away: {exc.strerror or exc}."
                    ) from None
                _copy_into(sessions, temp_name, destination, name, root)
        finally:
            sessions.unlink_quiet(temp_name)

    # -- give up -------------------------------------------------------------
    def delete(self, target: UploadTarget, session_id: str) -> None:
        """Drop the session and its bytes; a session already gone is not an error."""
        session_id = _check_id(session_id)
        root = Path(target.root)
        with self._lock_for(root):
            sessions = _open_sessions(root)
            try:
                self._discard(sessions, session_id)
            finally:
                sessions.close()

    # -- housekeeping --------------------------------------------------------
    def gc(self, now: Optional[float] = None) -> int:
        """Sweep every space this store has served of sessions nobody touched
        for ``session_ttl_hours``; the number of sessions removed."""
        now = self._clock() if now is None else float(now)
        with self._guard:
            roots = list(self._roots)
        removed = 0
        for root in roots:
            with self._lock_for(root):
                sessions = _open_sessions(root)
                try:
                    removed += self._gc_locked(sessions, self._ttl_seconds(), now)
                finally:
                    sessions.close()
        return removed

    def _gc_locked(self, sessions: _Dir, ttl: float, now: float) -> int:
        """Sweep the sessions of one space; called with the space's lock held."""
        removed = 0
        for entry in sessions.names():
            if entry.endswith(META_SUFFIX) and not entry.startswith(TMP_PREFIX):
                session_id = entry[: -len(META_SUFFIX)]
                meta = self._load(sessions, session_id)
                if meta is None:
                    age = now - sessions.mtime(entry)
                else:
                    age = now - float(meta.get("updated_at") or 0)
                if age > ttl:
                    self._discard(sessions, session_id)
                    removed += 1
            elif entry.endswith(PART_SUFFIX) and not entry.startswith(TMP_PREFIX):
                session_id = entry[: -len(PART_SUFFIX)]
                if not sessions.exists(session_id + META_SUFFIX) and now - sessions.mtime(entry) > ttl:
                    sessions.unlink_quiet(entry)
            elif entry.endswith(CHUNK_SUFFIX) and not entry.startswith(TMP_PREFIX):
                # Осиротевшие/просроченные зашифрованные chunk'и сессий.
                session_id = entry.split(".", 1)[0]
                meta = self._load(sessions, session_id) if SESSION_ID.fullmatch(session_id) else None
                if (meta is None or meta.get("state") != STATE_OPEN) and now - sessions.mtime(entry) > ttl:
                    sessions.unlink_quiet(entry)
                    removed += 1
            elif entry.startswith(TMP_PREFIX) and entry.endswith(".tmp"):
                if now - sessions.mtime(entry) > ttl:
                    sessions.unlink_quiet(entry)
        return removed


# -- helpers of one session --------------------------------------------------


def _check_id(session_id: str) -> str:
    value = str(session_id or "")
    if not SESSION_ID.fullmatch(value):
        raise SessionNotFound("No such upload session.")
    return value


def _expected_length(meta: dict[str, Any], index: int) -> Optional[int]:
    try:
        chunk_size = int(meta.get("chunk_size") or 0)
        size = int(meta.get("size") or 0)
        total = int(meta.get("total_chunks") or 0)
    except (TypeError, ValueError):
        return None
    if chunk_size <= 0 or index < 0 or index >= total:
        return None
    return min(chunk_size, size - index * chunk_size)


def _same_digest(data: bytes, claimed: str) -> bool:
    expected = str(claimed or "").strip().lower()
    if not expected:
        return True
    return hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected)


def _sync_file(directory: _Dir, name: str) -> None:
    """Make the bytes of *name* durable before anything names them again."""
    fd = directory.open(name, os.O_RDONLY | O_BINARY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_into(source: _Dir, name: str, destination: _Dir, target: str, root: Path) -> None:
    """The fallback when a second name cannot be given in place: copy the bytes,
    flushing them before the copy is published."""
    src = source.open(name, os.O_RDONLY | O_BINARY)
    try:
        dst = destination.create(target)
        try:
            keep_ownership(root, dst)
            while block := os.read(src, MB):
                _write_all(dst, block)
            os.fsync(dst)
        finally:
            os.close(dst)
    finally:
        os.close(src)


# -- the HTTP API ------------------------------------------------------------


class OpenSessionRequest(BaseModel):
    """A file a client starts, or continues, sending in chunks."""

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=255, description="The name the file takes")
    size: int = Field(ge=0, description="Its size in bytes, known before the first chunk is sent")
    fingerprint: str = Field(
        default="",
        max_length=512,
        description="What makes this file this file: its name, its size and a hash of its sample blocks",
    )
    dir: Optional[str] = Field(default=None, description="The folder to land in; omitted is uploads/")
    chunk_size_mb: Optional[int] = Field(default=None, ge=1, le=MAX_CHUNK_MB)
    content_type: Optional[str] = Field(default=None, max_length=255)


def _http(exc: ChunkedUploadError) -> HTTPException:
    code = getattr(exc, "status_code", status.HTTP_400_BAD_REQUEST)
    if isinstance(exc, SessionNotFound):
        code = status.HTTP_404_NOT_FOUND
    return HTTPException(status_code=code, detail=str(exc))


async def _read_body(request: Request, limit: int) -> bytes:
    """The whole body, refused before it is buffered when it cannot be a chunk."""
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdigit():
            raise HTTPException(status_code=411, detail="Content-Length is required.")
        if int(declared) > limit:
            raise HTTPException(status_code=413, detail=f"A chunk is at most {limit // MB} MB.")
    body = await request.body()
    if len(body) > limit:
        raise HTTPException(status_code=413, detail=f"A chunk is at most {limit // MB} MB.")
    return body


def _no_space() -> Any:
    """The space of a router mounted for a page that has none of its own."""
    return None


async def _off_loop(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Выполнить *func* в потоке и дождаться конца потока даже при отмене.

    При отмене обработчика ``asyncio.to_thread``/anyio возвращает управление
    раньше завершения рабочего потока. Здесь поток не отменяется: отдельная
    задача под ``shield`` доводит операцию до конца (включая закрытие fd и
    освобождение аренды пространства), и только затем пробрасывается отмена.
    """
    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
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


def create_chunked_uploads_router(
    store: UploadSessionStore,
    policy: Callable[[], Any],
    *,
    current_space: Optional[Callable[..., Any]] = None,
    resolve: Optional[Callable[[Any, Optional[str], Optional[str]], UploadTarget]] = None,
    prefix: str = "/api/workspace/uploads/sessions",
    dependencies: Sequence[Any] = (),
) -> APIRouter:
    """The resumable-upload routes, for any space that can say where its files go.

    *resolve* turns (space, context, ``dir``) into an :class:`UploadTarget`; the
    default is a chat's own workspace with its project's and its user's spaces
    reachable by name (web_chat.uploads.locate). A public project page passes a
    resolver of its own and the space dependency of that page - the routes, the
    store and the guarantees are the same.
    """
    space_dependency = current_space or _no_space
    resolver = resolve or workspace_target
    api = APIRouter(dependencies=list(dependencies))

    def target(space: Any, context: Optional[str], directory: Optional[str], body_dir: Optional[str] = None) -> UploadTarget:
        chosen = directory if directory is not None else body_dir
        return resolver(space, context, chosen)

    def call(
        operation: Callable[..., Any],
        space: Any,
        context: Optional[str],
        directory: Optional[str],
        body_dir: Optional[str],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Резолв цели и операция хранилища — в одном рабочем потоке.

        Так ``resolve`` (``Path.resolve``/создание папок) не идёт по event loop, а
        contextvar публичной ссылки, выставленный резолвером, виден операции.
        """
        where = target(space, context, directory, body_dir)
        return operation(where, *args, **kwargs)

    @api.post(prefix)
    async def open_session(
        body: OpenSessionRequest,
        context: Optional[str] = None,
        dir: Optional[str] = None,
        space: Any = Depends(space_dependency),
    ) -> JSONResponse:
        try:
            session, created = await _off_loop(
                call,
                store.open_session,
                space,
                context,
                dir,
                body.dir,
                filename=body.filename,
                size=body.size,
                fingerprint=body.fingerprint,
                chunk_size_mb=body.chunk_size_mb,
                content_type=body.content_type,
            )
        except ChunkedUploadError as exc:
            raise _http(exc) from None
        return JSONResponse({**session, "created": created}, status_code=201 if created else 200)

    @api.head(prefix + "/{session_id}")
    async def session_ping(
        session_id: str,
        context: Optional[str] = None,
        dir: Optional[str] = None,
        space: Any = Depends(space_dependency),
    ) -> Response:
        """A cheap answer while a client works out whether the network is back:
        the counters travel as headers, so nothing is parsed to read them."""
        try:
            session = await _off_loop(
                call, store.status, space, context, dir, None, session_id
            )
        except ChunkedUploadError as exc:
            raise _http(exc) from None
        return Response(
            status_code=status.HTTP_200_OK,
            headers={
                "Cache-Control": "no-store",
                "X-Upload-Size": str(session["size"]),
                "X-Upload-Chunk-Size": str(session["chunk_size"]),
                "X-Upload-Total-Chunks": str(session["total_chunks"]),
                "X-Upload-Received-Chunks": ",".join(str(index) for index in session["received_chunks"])
                if len(session["received_chunks"]) <= 512
                else f"{len(session['received_chunks'])};{session['total_chunks']}",
            },
        )

    @api.get(prefix + "/{session_id}")
    async def session_status(
        session_id: str,
        context: Optional[str] = None,
        dir: Optional[str] = None,
        space: Any = Depends(space_dependency),
    ) -> JSONResponse:
        try:
            session = await _off_loop(
                call, store.status, space, context, dir, None, session_id
            )
        except ChunkedUploadError as exc:
            raise _http(exc) from None
        return JSONResponse(session, headers={"Cache-Control": "no-store"})

    @api.put(prefix + "/{session_id}/chunks/{index}")
    async def put_chunk(
        request: Request,
        session_id: str,
        index: int,
        context: Optional[str] = None,
        dir: Optional[str] = None,
        space: Any = Depends(space_dependency),
    ) -> JSONResponse:
        data = await _read_body(request, MAX_CHUNK_MB * MB)
        try:
            session = await _off_loop(
                call,
                store.write_chunk,
                space,
                context,
                dir,
                None,
                session_id,
                index,
                data,
                sha256=request.headers.get("x-chunk-sha256"),
            )
        except ChunkedUploadError as exc:
            raise _http(exc) from None
        return JSONResponse(session, headers={"Cache-Control": "no-store"})

    @api.post(prefix + "/{session_id}/complete")
    async def complete_session(
        session_id: str,
        context: Optional[str] = None,
        dir: Optional[str] = None,
        space: Any = Depends(space_dependency),
    ) -> JSONResponse:
        try:
            saved = await _off_loop(
                call, store.complete, space, context, dir, None, session_id
            )
        except ChunkedUploadError as exc:
            raise _http(exc) from None
        return JSONResponse(saved)

    @api.delete(prefix + "/{session_id}")
    async def delete_session(
        session_id: str,
        context: Optional[str] = None,
        dir: Optional[str] = None,
        space: Any = Depends(space_dependency),
    ) -> Response:
        try:
            await _off_loop(
                call, store.delete, space, context, dir, None, session_id
            )
        except ChunkedUploadError as exc:
            raise _http(exc) from None
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return api


def register_chunked_upload_routes(
    api: APIRouter,
    current_space: Callable[..., Any],
    policy: Callable[[], Any],
    *,
    blob_codec: Any = None,
) -> UploadSessionStore:
    """Mount the resumable uploads of the authenticated workspace on *api*."""
    store = UploadSessionStore(policy, blob_codec=blob_codec)
    api.include_router(create_chunked_uploads_router(store, policy, current_space=current_space))
    return store
