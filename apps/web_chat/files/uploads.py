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
import hashlib
import io
import json
import os
import re
import secrets
import stat
import struct
import threading
import unicodedata
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from utils.confined_fs import SUPPORTED as BY_DESCRIPTOR
from web_chat.media.media_probe import probe_mp4_fd
from web_chat.media.media_response import file_response, sniff_media_type

UPLOADS_DIR = "uploads"
CHUNK = 1024 * 1024
#: Multipart framing around the files, allowed on top of their bytes.
OVERHEAD_BYTES = 64 * 1024

# ---------------------------------------------------------------------------
# Граница открытого текста
#
# Живой workspace (включая ``uploads/``) остаётся plaintext-by-design: его
# читают и пишут инструменты агентов, а маршрут скачивания отдаёт байты файла
# как есть. Шифровать его «прозрачно» нельзя, не сломав агентов.
#
# Холодные/архивные копии (вне живого workspace) создаются только явным
# opt-in вызовом через :class:`ChunkedBlobCodec` / :class:`ColdBlobStore`:
# chunked AEAD (GRC2 на каждый chunk) + самодостаточный зашифрованный
# manifest с AAD-привязкой к blob_id, store_type, индексу и ревизии chunk.
#
# Adapter API для внешних композиций (space._to_trash, web_chat.export и т.п.):
#   codec = EnvelopeCodec(keyring, user_id=..., scope="store")
#   cold = ColdBlobStore(cold_dir, codec, store_type=StoreType.UPLOADS)
#   cold.put_file("trash/<kind>/<name>", archive_path)   # только ciphertext
#   cold.get_file("trash/<kind>/<name>", restore_path)
#   cleanup_stale_parts(cold_dir, older_than=ttl)        # уборка .part/.tmp
# Для checkpoint-архивов — Checkpoints.export_archive/open_archive(codec=...).
# ---------------------------------------------------------------------------

#: Магия и версия контейнера chunked-blob.
BLOB_MAGIC = b"GRB1"
BLOB_VERSION = 1
#: Заголовок: magic (4) | version (1) | flags (1) | reserved (2).
BLOB_HEADER = struct.Struct(">4sBBH")
BLOB_HEADER_BYTES = BLOB_HEADER.size
#: Хвост: длина зашифрованного manifest (u32 BE).
BLOB_FOOTER_BYTES = 4
BLOB_DEFAULT_CHUNK = 1024 * 1024
BLOB_MAX_CHUNK = 64 * 1024 * 1024
BLOB_MAX_CHUNKS = 1_000_000
BLOB_FORMAT = "grid-chunked-blob"
BLOB_MANIFEST_RECORD = "manifest"
BLOB_MANIFEST_FIELD = "manifest"
BLOB_CHUNK_FIELD = "chunk"
BLOB_PART_SUFFIX = ".part"
BLOB_TMP_SUFFIX = ".tmp"


class BlobError(ValueError):
    """Повреждённый или недопустимый защищённый blob; без утечки plaintext."""


def _blob_temp_path(destination: Path) -> Path:
    """Скрытое имя ``.part`` рядом с *destination* для атомарной записи."""
    return destination.parent / f".{destination.name}.{uuid.uuid4().hex}{BLOB_PART_SUFFIX}"


def _fsync_directory(path: Path) -> None:
    """Сделать rename/создание имени в каталоге *path* durable (best effort)."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def cleanup_stale_parts(
    directory: Path, *, older_than: float = 0.0, now: Optional[float] = None
) -> int:
    """Убрать ``*.part``/``*.tmp``, оставшиеся от прерванных записей.

    *older_than*: 0 — удалить все подходящие файлы, иначе только старше
    указанного возраста в секундах. Симлинки и каталоги не трогаются.
    Возвращает число удалённых файлов.
    """
    import time as _time

    directory = Path(directory)
    current = _time.time() if now is None else float(now)
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for entry in entries:
        name = entry.name
        if not name.endswith((BLOB_PART_SUFFIX, BLOB_TMP_SUFFIX)):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            continue
        if older_than > 0 and current - info.st_mtime < older_than:
            continue
        try:
            os.unlink(entry.path)
            removed += 1
        except OSError:
            pass
    return removed


class ChunkedBlobCodec:
    """Chunked AEAD-кодек холодных блобов поверх :class:`EnvelopeCodec`.

    Формат самодостаточен и не требует внешнего ledger:

        [8B header][chunk_0 GRC2]...[chunk_{n-1} GRC2][manifest GRC2][u32 len]

    * каждый chunk — отдельный GRC2-конверт с ``scope_id=blob_id``,
      ``record_id=f"chunk:{index}"``, ``field="chunk"`` и уникальной ``rev``
      контейнера (случайная база | index, не переиспользуется при повторной
      записи того же blob_id); привязку индекса держит ``record_id``;
      перестановка/дублирование/подмена chunk ломают AAD-привязку;
    * manifest зашифрован тем же кодеком (``record_id="manifest"``,
      ``field="manifest"``, уникальная ``rev``) и содержит размер chunk, число chunk, полный
      размер, sha256 plaintext и таблицу ``offset/length``;
    * ``seal_file``/``open_file`` пишут только во временный ``.part`` с
      последующим ``os.replace`` и fsync каталога; при сбое временный файл
      удаляется.

    Это opt-in для архивных копий. Живой workspace не шифруется.
    """

    def __init__(
        self,
        codec: Any,
        *,
        store_type: int,
        chunk_size: int = BLOB_DEFAULT_CHUNK,
        max_chunks: int = BLOB_MAX_CHUNKS,
    ) -> None:
        if not hasattr(codec, "seal") or not hasattr(codec, "open"):
            raise TypeError("codec must provide seal() and open() (EnvelopeCodec)")
        if isinstance(store_type, bool) or not isinstance(store_type, int) or not (1 <= store_type <= 255):
            raise ValueError("store_type must be an integer in 1..255")
        self.codec = codec
        self.store_type = store_type
        self.chunk_size = self._check_chunk_size(chunk_size)
        self.max_chunks = int(max_chunks)
        if self.max_chunks <= 0:
            raise ValueError("max_chunks must be positive")

    @staticmethod
    def _check_chunk_size(chunk_size: Optional[int]) -> int:
        if chunk_size is None:
            return BLOB_DEFAULT_CHUNK
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int):
            raise ValueError("chunk_size must be an integer")
        if not (1 <= chunk_size <= BLOB_MAX_CHUNK):
            raise ValueError(f"chunk_size must be in 1..{BLOB_MAX_CHUNK}")
        return chunk_size

    @staticmethod
    def _check_blob_id(blob_id: Any) -> str:
        if not isinstance(blob_id, str) or not blob_id or "\0" in blob_id:
            raise ValueError("blob_id must be a non-empty string without NUL")
        if len(blob_id) > 512:
            raise ValueError("blob_id is too long")
        return blob_id

    @staticmethod
    def _fresh_rev(low: int = 0) -> int:
        """Уникальная rev: случайная 31-битная база контейнера | low.

        Повторный seal того же blob_id/индекса получает другую ревизию, поэтому
        одноразовый ключ записи (MK выводится из rev) не переиспользуется.
        """
        return (secrets.randbits(31) << 32) | (int(low) & 0xFFFFFFFF)

    # -- отдельные записи (также используются chunked uploads) ----------------
    def seal_chunk(
        self, blob_id: str, index: int, data: bytes, *, rev: Optional[int] = None
    ) -> bytes:
        """Зашифровать один chunk с привязкой к blob_id и индексу."""
        blob_id = self._check_blob_id(blob_id)
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError("chunk index must be a non-negative integer")
        if index >= self.max_chunks:
            raise BlobError("too many chunks")
        return self.codec.seal(
            store_type=self.store_type,
            scope_id=blob_id,
            record_id=f"chunk:{index}",
            field=BLOB_CHUNK_FIELD,
            plaintext=bytes(data),
            rev=self._fresh_rev(index) if rev is None else rev,
        )

    def open_chunk(self, blob_id: str, index: int, blob: bytes) -> bytes:
        """Расшифровать chunk и проверить его привязку/порядковый номер."""
        blob_id = self._check_blob_id(blob_id)
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError("chunk index must be a non-negative integer")
        return self.codec.open(
            blob,
            store_type=self.store_type,
            scope_id=blob_id,
            record_id=f"chunk:{index}",
            field=BLOB_CHUNK_FIELD,
        )

    def seal_manifest(
        self, blob_id: str, raw: bytes, *, rev: Optional[int] = None
    ) -> bytes:
        """Зашифровать manifest (привязан к blob_id и store_type)."""
        blob_id = self._check_blob_id(blob_id)
        return self.codec.seal(
            store_type=self.store_type,
            scope_id=blob_id,
            record_id=BLOB_MANIFEST_RECORD,
            field=BLOB_MANIFEST_FIELD,
            plaintext=bytes(raw),
            rev=self._fresh_rev(0xFFFFFFFF) if rev is None else rev,
        )

    def open_manifest(self, blob_id: str, blob: bytes) -> bytes:
        """Расшифровать manifest и проверить привязку."""
        blob_id = self._check_blob_id(blob_id)
        return self.codec.open(
            blob,
            store_type=self.store_type,
            scope_id=blob_id,
            record_id=BLOB_MANIFEST_RECORD,
            field=BLOB_MANIFEST_FIELD,
        )

    # -- запись/чтение --------------------------------------------------------
    def _seal_into(self, out: Any, reader: Any, blob_id: str, chunk_size: int) -> dict[str, Any]:
        out.write(BLOB_HEADER.pack(BLOB_MAGIC, BLOB_VERSION, 0, 0))
        offset = BLOB_HEADER_BYTES
        digest = hashlib.sha256()
        chunks: list[dict[str, int]] = []
        total = 0
        index = 0
        # Одна случайная база ревизий на контейнер: повторная запись того же
        # blob_id не переиспользует MK ни для одного chunk/manifest.
        rev_base = secrets.randbits(31) << 32
        while True:
            piece = reader.read(chunk_size)
            if not piece:
                break
            if index >= self.max_chunks:
                raise BlobError("too many chunks")
            envelope = self.seal_chunk(
                blob_id, index, piece, rev=rev_base | (index & 0xFFFFFFFF)
            )
            out.write(envelope)
            chunks.append({"index": index, "offset": offset, "length": len(envelope)})
            offset += len(envelope)
            total += len(piece)
            digest.update(piece)
            index += 1
        manifest = {
            "format": BLOB_FORMAT,
            "version": BLOB_VERSION,
            "blob_id": blob_id,
            "store_type": self.store_type,
            "chunk_size": chunk_size,
            "chunk_count": len(chunks),
            "plaintext_size": total,
            "plaintext_sha256": digest.hexdigest(),
            "chunks": chunks,
        }
        raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
        sealed = self.seal_manifest(blob_id, raw, rev=rev_base | 0xFFFFFFFF)
        out.write(sealed)
        out.write(struct.pack(">I", len(sealed)))
        return {
            **manifest,
            "manifest_offset": offset,
            "manifest_length": len(sealed),
            "file_size": offset + len(sealed) + BLOB_FOOTER_BYTES,
        }

    def seal_file(
        self, source: Path, destination: Path, *, blob_id: str, chunk_size: Optional[int] = None
    ) -> dict[str, Any]:
        """Зашифровать файл *source* в *destination* атомарно (``.part`` -> rename)."""
        blob_id = self._check_blob_id(blob_id)
        size = self._check_chunk_size(chunk_size if chunk_size is not None else self.chunk_size)
        source = Path(source)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp = _blob_temp_path(destination)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temp, flags, 0o600)
        try:
            try:
                out = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with out:
                with open(source, "rb") as reader:
                    summary = self._seal_into(out, reader, blob_id, size)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, destination)
            _fsync_directory(destination.parent)
            return summary
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    def seal_bytes(self, data: bytes, *, blob_id: str, chunk_size: Optional[int] = None) -> bytes:
        """Зашифровать байты в самодостаточный контейнер (для небольших копий)."""
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes")
        blob_id = self._check_blob_id(blob_id)
        size = self._check_chunk_size(chunk_size if chunk_size is not None else self.chunk_size)
        out = io.BytesIO()
        self._seal_into(out, io.BytesIO(bytes(data)), blob_id, size)
        return out.getvalue()

    def _read_container(self, f: Any, blob_id: str) -> dict[str, Any]:
        f.seek(0, io.SEEK_END)
        size = f.tell()
        if size < BLOB_HEADER_BYTES + BLOB_FOOTER_BYTES:
            raise BlobError("blob is truncated")
        f.seek(0)
        head = f.read(BLOB_HEADER_BYTES)
        if len(head) != BLOB_HEADER_BYTES:
            raise BlobError("blob header is truncated")
        magic, version, flags, reserved = BLOB_HEADER.unpack(head)
        if magic != BLOB_MAGIC:
            raise BlobError("unknown blob magic")
        if version != BLOB_VERSION:
            raise BlobError("unsupported blob version")
        if flags != 0 or reserved != 0:
            raise BlobError("unsupported blob flags")
        f.seek(size - BLOB_FOOTER_BYTES)
        raw_len = f.read(BLOB_FOOTER_BYTES)
        if len(raw_len) != BLOB_FOOTER_BYTES:
            raise BlobError("blob footer is truncated")
        manifest_len = struct.unpack(">I", raw_len)[0]
        if manifest_len <= 0 or manifest_len > size - BLOB_HEADER_BYTES - BLOB_FOOTER_BYTES:
            raise BlobError("invalid manifest length")
        manifest_offset = size - BLOB_FOOTER_BYTES - manifest_len
        if manifest_offset < BLOB_HEADER_BYTES:
            raise BlobError("manifest overlaps blob header")
        f.seek(manifest_offset)
        sealed = f.read(manifest_len)
        if len(sealed) != manifest_len:
            raise BlobError("manifest is truncated")
        raw = self.open_manifest(blob_id, sealed)
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise BlobError("invalid blob manifest") from None
        if not isinstance(manifest, dict):
            raise BlobError("invalid blob manifest")
        self._validate_manifest(manifest, blob_id, manifest_offset)
        return manifest

    def _validate_manifest(self, manifest: dict[str, Any], blob_id: str, manifest_offset: int) -> None:
        if manifest.get("format") != BLOB_FORMAT or manifest.get("version") != BLOB_VERSION:
            raise BlobError("unsupported manifest format")
        if manifest.get("blob_id") != blob_id:
            raise BlobError("manifest blob_id mismatch")
        if manifest.get("store_type") != self.store_type:
            raise BlobError("manifest store_type mismatch")
        chunk_size = manifest.get("chunk_size")
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or not (
            1 <= chunk_size <= BLOB_MAX_CHUNK
        ):
            raise BlobError("invalid manifest chunk_size")
        total = manifest.get("plaintext_size")
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise BlobError("invalid manifest plaintext_size")
        digest = manifest.get("plaintext_sha256")
        if not isinstance(digest, str) or len(digest) != 64:
            raise BlobError("invalid manifest digest")
        try:
            int(digest, 16)
        except ValueError:
            raise BlobError("invalid manifest digest") from None
        chunks = manifest.get("chunks")
        count = manifest.get("chunk_count")
        if not isinstance(chunks, list) or isinstance(count, bool) or not isinstance(count, int):
            raise BlobError("invalid manifest chunk table")
        expected_count = (total + chunk_size - 1) // chunk_size if total else 0
        if count != expected_count or len(chunks) != count:
            raise BlobError("manifest chunk count mismatch")
        cursor = BLOB_HEADER_BYTES
        for expected_index, entry in enumerate(chunks):
            if not isinstance(entry, dict):
                raise BlobError("invalid manifest chunk entry")
            if entry.get("index") != expected_index:
                raise BlobError("manifest chunk order mismatch")
            offset = entry.get("offset")
            length = entry.get("length")
            if (
                isinstance(offset, bool)
                or not isinstance(offset, int)
                or isinstance(length, bool)
                or not isinstance(length, int)
                or offset != cursor
                or length <= 0
            ):
                raise BlobError("manifest chunk layout mismatch")
            cursor += length
        if cursor != manifest_offset:
            raise BlobError("manifest offset mismatch")

    def _decrypt_into(self, f: Any, manifest: dict[str, Any], blob_id: str, sink: Any) -> None:
        chunk_size = manifest["chunk_size"]
        total = manifest["plaintext_size"]
        digest = hashlib.sha256()
        written = 0
        for entry in manifest["chunks"]:
            index = entry["index"]
            f.seek(entry["offset"])
            blob = f.read(entry["length"])
            if len(blob) != entry["length"]:
                raise BlobError("blob chunk is truncated")
            plain = self.open_chunk(blob_id, index, blob)
            expected = min(chunk_size, total - index * chunk_size)
            if len(plain) != expected:
                raise BlobError("blob chunk length mismatch")
            digest.update(plain)
            written += len(plain)
            if sink is not None:
                sink.write(plain)
        if written != total or digest.hexdigest() != manifest["plaintext_sha256"]:
            raise BlobError("blob digest mismatch")

    def open_file(
        self, source: Path, destination: Optional[Path] = None, *, blob_id: str
    ) -> dict[str, Any]:
        """Проверить и расшифровать blob.

        Если *destination* задан, plaintext пишется атомарно (``.part`` ->
        rename); при любом сбое временный файл удаляется и цель не появляется.
        """
        blob_id = self._check_blob_id(blob_id)
        source = Path(source)
        with open(source, "rb") as f:
            manifest = self._read_container(f, blob_id)
            if destination is None:
                self._decrypt_into(f, manifest, blob_id, None)
                return manifest
            destination = Path(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            temp = _blob_temp_path(destination)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(temp, flags, 0o600)
            try:
                try:
                    out = os.fdopen(fd, "wb")
                except BaseException:
                    os.close(fd)
                    raise
                with out:
                    self._decrypt_into(f, manifest, blob_id, out)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temp, destination)
                _fsync_directory(destination.parent)
                return manifest
            except BaseException:
                try:
                    os.unlink(temp)
                except OSError:
                    pass
                raise

    def open_bytes(self, blob: bytes, *, blob_id: str) -> bytes:
        """Расшифровать контейнер из памяти."""
        if not isinstance(blob, (bytes, bytearray, memoryview)):
            raise TypeError("blob must be bytes")
        blob_id = self._check_blob_id(blob_id)
        f = io.BytesIO(bytes(blob))
        manifest = self._read_container(f, blob_id)
        out = io.BytesIO()
        self._decrypt_into(f, manifest, blob_id, out)
        return out.getvalue()

    def manifest_of(self, source: Path, *, blob_id: str) -> dict[str, Any]:
        """Прочитать и проверить зашифрованный manifest без расшифровки chunk."""
        blob_id = self._check_blob_id(blob_id)
        with open(Path(source), "rb") as f:
            return self._read_container(f, blob_id)


class ColdBlobStore:
    """Opt-in хранилище холодных блобов вне живого workspace.

    Имя файла — ``sha256(blob_id).blob``; сам ``blob_id`` лежит внутри
    зашифрованного manifest. Plaintext-дублей (включая data-URL) здесь не
    создаётся: только ciphertext-контейнеры.
    """

    def __init__(
        self,
        directory: Path,
        codec: Any,
        *,
        store_type: Optional[int] = None,
        chunk_size: int = BLOB_DEFAULT_CHUNK,
    ) -> None:
        from core.crypto import StoreType

        self.directory = Path(directory)
        if isinstance(codec, ChunkedBlobCodec):
            self.blob_codec = codec
        else:
            self.blob_codec = ChunkedBlobCodec(
                codec,
                store_type=StoreType.UPLOADS if store_type is None else store_type,
                chunk_size=chunk_size,
            )

    def path_for(self, blob_id: str) -> Path:
        blob_id = ChunkedBlobCodec._check_blob_id(blob_id)
        return self.directory / (hashlib.sha256(blob_id.encode("utf-8")).hexdigest() + ".blob")

    def put_bytes(self, blob_id: str, data: bytes) -> Path:
        """Атомарно положить зашифрованный blob из памяти."""
        destination = self.path_for(blob_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        container = self.blob_codec.seal_bytes(data, blob_id=blob_id)
        temp = _blob_temp_path(destination)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temp, flags, 0o600)
        try:
            try:
                out = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with out:
                out.write(container)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, destination)
            _fsync_directory(destination.parent)
            return destination
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    def put_file(self, blob_id: str, source: Path) -> Path:
        """Атомарно зашифровать файл *source* в холодное хранилище."""
        destination = self.path_for(blob_id)
        self.blob_codec.seal_file(Path(source), destination, blob_id=blob_id)
        return destination

    def get_bytes(self, blob_id: str) -> bytes:
        """Прочитать и расшифровать blob из памяти."""
        source = self.path_for(blob_id)
        with open(source, "rb") as f:
            manifest = self.blob_codec._read_container(f, blob_id)
            out = io.BytesIO()
            self.blob_codec._decrypt_into(f, manifest, blob_id, out)
            return out.getvalue()

    def get_file(self, blob_id: str, destination: Path) -> dict[str, Any]:
        """Расшифровать blob атомарно в *destination*."""
        return self.blob_codec.open_file(self.path_for(blob_id), Path(destination), blob_id=blob_id)

    def exists(self, blob_id: str) -> bool:
        return self.path_for(blob_id).is_file()

    def delete(self, blob_id: str) -> None:
        try:
            self.path_for(blob_id).unlink()
        except FileNotFoundError:
            pass

    def cleanup(self, *, older_than: float = 0.0) -> int:
        """Убрать оставшиеся ``.part``/``.tmp`` этого хранилища."""
        return cleanup_stale_parts(self.directory, older_than=older_than)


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

    def close(self) -> None:
        """Закрыть дескриптор каталога, если он есть; повторный вызов безопасен."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def __exit__(self, *_: Any) -> None:
        self.close()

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


def _close_fd_quiet(fd: int) -> None:
    """Закрыть дескриптор, не давая ошибке закрытия заслонить исходную."""
    try:
        os.close(fd)
    except OSError:
        pass


def _write_all_fd(fd: int, data: bytes) -> None:
    """Записать весь блок в *fd* (вызывается в рабочем потоке)."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


async def _off_loop(func: Callable[..., Any], *args: Any) -> Any:
    """Выполнить *func* в потоке и дождаться его завершения даже при отмене.

    ``run_in_threadpool``/anyio при отмене внешней задачи возвращает
    ``CancelledError`` раньше, чем рабочий поток закончил: закрывать fd или
    удалять файл в этот момент нельзя — поток ещё пишет/создаёт ресурс.
    Отдельная задача под ``shield`` не отменяется вместе с обработчиком, а
    цикл дожидается её конца и только потом пробрасывает отмену.
    """
    task = asyncio.create_task(run_in_threadpool(func, *args))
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
    """Уборка в потоке: дождаться её окончания, даже если задачу отменяют."""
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


def _close_response(response: Any) -> None:
    close = getattr(response, "close", None)
    if close is not None:
        close()


def _resolve_upload_target(
    space: Any, context: Optional[str], directory: Optional[str]
) -> tuple[Path, Optional[str], str]:
    """Каталог загрузки, папка в нём и префикс имени пространства."""
    if directory is None:
        workspace, folder = workspace_of(space, context), None
    else:
        workspace, folder = locate(space, context, directory)
    workspace = workspace.resolve()
    prefix = space_prefix(space, context, workspace)
    return workspace, folder, prefix


def _rollback_uploads(
    uploads: Uploads, saved: list[dict[str, Any]], cold_store: Optional["ColdBlobStore"]
) -> None:
    """Убрать файлы уже принятой партии, если партия не удалась целиком."""
    for item in saved:
        try:
            uploads.unlink(item["name"])
        except OSError:
            pass
        if cold_store is not None and item.get("cold_blob"):
            cold_store.delete(item["cold_blob"])


def _open_download(
    space: Any,
    context: Optional[str],
    path: str,
    inline: bool,
    request: Any,
    box: dict[str, Any],
) -> Response:
    """Открыть файл, определить inline-тип и построить ответ в рабочем потоке."""
    fd, name, size = open_in_workspace(*locate(space, context, path))
    try:
        media_type, extra_headers = inline_media(fd, name) if inline else (None, {})
    except BaseException:
        _close_fd_quiet(fd)
        raise
    response = file_response(
        fd,
        name,
        size=size,
        request=request,
        inline=inline,
        media_type=media_type,
        extra_headers=extra_headers,
    )
    box["response"] = response
    return response


def _probe_workspace_media(
    space: Any, context: Optional[str], path: str
) -> tuple[Optional[dict[str, Any]], str]:
    """Открыть файл, прочитать его MP4-заголовки и закрыть дескриптор в том же потоке."""
    fd, name, size = open_in_workspace(*locate(space, context, path))
    try:
        probed = probe_mp4_fd(fd, size)
    finally:
        _close_fd_quiet(fd)
    return probed, name


async def save_upload(
    workspace: Path,
    upload: UploadFile,
    uploads: Uploads,
    *,
    max_bytes: int,
    quota_bytes: int,
    cold_store: Optional[ColdBlobStore] = None,
) -> dict[str, Any]:
    """Write one uploaded file into ``uploads/``; what it became.

    *uploads* is the batch's already-open directory handle: opening a second
    one per file would redo the Windows plain-directory safety check (and its
    TOCTOU window) once per file instead of once for the whole batch.
    """
    state: dict[str, Any] = {}
    state_lock = threading.Lock()

    def prepare() -> tuple[str, int, int]:
        room = quota_bytes - uploads.used_bytes()
        name = _free_name(uploads.names(), safe_name(upload.filename or "file"))
        fd = uploads.create(name)
        state["name"] = name
        state["fd"] = fd
        return name, fd, room

    def finish_fd() -> None:
        with state_lock:
            fd = state.pop("fd", None)
            if fd is None:
                return
            try:
                keep_ownership(workspace, fd)
            finally:
                _close_fd_quiet(fd)

    def cleanup() -> None:
        with state_lock:
            fd = state.pop("fd", None)
            if fd is not None:
                _close_fd_quiet(fd)
        name = state.get("name")
        if name is not None:
            try:
                uploads.unlink(name)
            except OSError:
                pass
        blob = state.get("cold_blob")
        if cold_store is not None and blob:
            try:
                cold_store.delete(blob)
            except Exception:
                pass

    try:
        name, fd, room = await _off_loop(prepare)
    except BaseException:
        # Отмена могла прийти уже после создания файла — убрать его в потоке.
        await _run_cleanup(cleanup)
        raise
    written = 0
    try:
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
            await _off_loop(_write_all_fd, fd, chunk)
        await _off_loop(finish_fd)
    except BaseException:
        await _run_cleanup(cleanup)
        raise
    path = f"{uploads.prefix}/{name}" if uploads.prefix else name
    result: dict[str, Any] = {
        "path": path,
        "name": name,
        "bytes": written,
        "type": upload.content_type or "application/octet-stream",
        "url": download_url(path),
    }
    if cold_store is not None:
        # Opt-in архивная копия вне живого workspace: только шифртекст.
        blob_id = f"workspace-upload/{path}"
        state["cold_blob"] = blob_id
        try:
            await _off_loop(cold_store.put_file, blob_id, workspace / path)
        except BaseException:
            await _run_cleanup(cleanup)
            raise
        result["cold_blob"] = blob_id
    return result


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
    api: APIRouter,
    current_space: Callable[..., Any],
    policy: Callable[[], Any],
    *,
    cold_store: Optional[ColdBlobStore] = None,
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
            workspace, folder, prefix = await _off_loop(
                _resolve_upload_target, space, context, dir
            )
            box: dict[str, Any] = {}

            def open_batch() -> Uploads:
                batch = Uploads(workspace, folder)
                box["uploads"] = batch
                return batch

            async with locks.setdefault(workspace, asyncio.Lock()):
                try:
                    uploads = await _off_loop(open_batch)
                except BaseException:
                    batch = box.get("uploads")
                    if batch is not None:
                        await _run_cleanup(batch.close)
                    raise
                try:
                    try:
                        for item in files:
                            saved.append(
                                await save_upload(
                                    workspace,
                                    item,
                                    uploads,
                                    max_bytes=max_bytes,
                                    quota_bytes=limits.quota_mb * 1024 * 1024,
                                    cold_store=cold_store,
                                )
                            )
                    except BaseException:
                        # A batch is all-or-nothing: refused batches leave no files
                        # that the client never learned how to refer to.
                        await _run_cleanup(
                            _rollback_uploads, uploads, saved, cold_store
                        )
                        raise
                finally:
                    await _run_cleanup(uploads.close)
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
        box: dict[str, Any] = {}
        try:
            response = await _off_loop(
                _open_download, space, context, path, inline, request, box
            )
        except UploadError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except BaseException:
            response = box.get("response")
            if response is not None:
                await _run_cleanup(_close_response, response)
            raise
        return response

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
            probed, name = await _off_loop(
                _probe_workspace_media, space, context, path
            )
        except UploadError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        if probed is None:
            raise HTTPException(
                status_code=415, detail=f"{name} is not an MP4 or MOV file."
            )
        return JSONResponse(probed)
