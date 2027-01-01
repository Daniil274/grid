"""Conversations kept one file each: compressed, encrypted, written in the background.

A single JSON file of every conversation costs a full rewrite of all of them on
each change - tens of megabytes once traces pile up - and the rewrite blocks
whoever saves. Here each conversation is a file of its own, written only when
it changed, by a writer thread: the caller hands over the conversation's JSON
and goes on.

A file is ``MAGIC`` + a flags byte + the body. The body is the conversation's
JSON, gzip-compressed; with a codec it is then sealed with AES-GCM under a key
derived from the server's secrets key (``GRID_SECRETS_KEY``), and starts with
the id of that key and the nonce. Rotating the secrets key keeps old files
readable: every key of the list opens, the first one seals.

``manifest.json`` holds what is not a conversation (the active one) and marks
the directory as complete: a store without it is not loaded.
"""

from __future__ import annotations

import atexit
import base64
import functools
import gzip
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core.crypto import EnvelopeCodec, Keyring, StoreType, parse_header
from core.crypto import errors as crypto_errors
from core.crypto.envelope import MAGIC as GRC2_MAGIC

logger = logging.getLogger("grid.conversation_store")

MAGIC = b"GRC1"
COMPRESSED = 0x01
SEALED = 0x02
SUFFIX = ".grc"
MANIFEST = "manifest.json"
MIGRATE_TMP_SUFFIX = ".migrate.tmp"
_KEY_ID_BYTES = 8
_NONCE_BYTES = 12
#: Seconds between attempts while writing fails (a full disk, say).
RETRY_PAUSE = 2.0
#: How long a single read waits for a write that is mid-flight, so it never
#: lands between "taken out of the queue" and "replaced the file".
READ_SETTLE_SECONDS = 5.0


class StoreError(RuntimeError):
    """A conversation file that cannot be read: damaged, or sealed with an unknown key."""


class KeyMissing(StoreError):
    """A sealed file whose key this server lacks: ``GRID_SECRETS_KEY`` is unset or
    names other keys. A configuration problem, not a damaged file - nothing is
    moved aside for it, and the store refuses to load until the key is back."""


class DowngradeError(StoreError):
    """Файл в старом формате GRC1/plaintext там, где включён GRC2.

    Такое чтение разрешено только явным ``legacy_read=True`` (или через
    ``migrate_legacy``); молчаливый откат на старый формат запрещён.
    """


class ConversationCodec:
    """AES-256-GCM over conversation files; the first key seals, every key opens."""

    def __init__(self, keys: Iterable[bytes]) -> None:
        self._keys: Dict[bytes, AESGCM] = {}
        self._sealing: Optional[bytes] = None
        for key in keys:
            key_id = hashlib.sha256(key).digest()[:_KEY_ID_BYTES]
            self._keys[key_id] = AESGCM(key)
            self._sealing = self._sealing or key_id
        if self._sealing is None:
            raise ValueError("A conversation codec needs at least one key")

    @classmethod
    def from_secrets(cls, raw: Optional[str]) -> Optional["ConversationCodec"]:
        """The codec of a comma-separated list of secrets keys; None when there is none.

        Each key (the vault's Fernet keys) yields its own AES key through HKDF,
        so the conversations never share a key with the stored credentials.
        """
        secrets = [part.strip() for part in (raw or "").split(",") if part.strip()]
        if not secrets:
            return None
        keys = []
        for secret in secrets:
            try:
                material = base64.urlsafe_b64decode(secret.encode())
            except (ValueError, TypeError):
                material = secret.encode()
            keys.append(
                HKDF(
                    algorithm=hashes.SHA256(), length=32, salt=None,
                    info=b"grid-conversations-v1",
                ).derive(material)
            )
        return cls(keys)

    def seal(self, data: bytes, binding: bytes) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        return self._sealing + nonce + self._keys[self._sealing].encrypt(nonce, data, binding)

    def open(self, blob: bytes, binding: bytes) -> bytes:
        key_id, nonce, sealed = (
            blob[:_KEY_ID_BYTES],
            blob[_KEY_ID_BYTES:_KEY_ID_BYTES + _NONCE_BYTES],
            blob[_KEY_ID_BYTES + _NONCE_BYTES:],
        )
        aead = self._keys.get(key_id)
        if aead is None:
            raise KeyMissing("sealed with a key this server does not have")
        try:
            return aead.decrypt(nonce, sealed, binding)
        except Exception as exc:  # cryptography's InvalidTag says nothing more
            raise StoreError("damaged, or not this conversation's file") from exc


def pack(
    text: str,
    context_id: str,
    codec: Optional[ConversationCodec],
    *,
    envelope_codec: Optional[EnvelopeCodec] = None,
    rev: int = 1,
) -> bytes:
    """A conversation's JSON as the bytes of its file (GRC2 при envelope_codec)."""
    if envelope_codec is not None:
        return pack_grc2(text, context_id, envelope_codec, rev=rev)
    return _pack_grc1(text, context_id, codec)


def _pack_grc1(text: str, context_id: str, codec: Optional[ConversationCodec]) -> bytes:
    body = gzip.compress(text.encode("utf-8"), compresslevel=5)
    if codec is None:
        return MAGIC + bytes([COMPRESSED]) + body
    # Bound to its conversation: a file copied under another id does not open.
    return MAGIC + bytes([COMPRESSED | SEALED]) + codec.seal(body, context_id.encode())


def pack_grc2(text: str, context_id: str, envelope_codec: EnvelopeCodec, *, rev: int = 1) -> bytes:
    """Сериализовать разговор в конверт GRC2 (сжатый JSON внутри AEAD)."""
    if not isinstance(rev, int) or isinstance(rev, bool) or rev < 0:
        raise ValueError("rev must be a non-negative integer")
    body = gzip.compress(text.encode("utf-8"), compresslevel=5)
    return envelope_codec.seal(
        store_type=StoreType.GRC,
        scope_id=context_id,
        record_id=None,
        field=None,
        plaintext=body,
        rev=rev,
    )


def unpack_grc2(blob: bytes, context_id: str, envelope_codec: EnvelopeCodec) -> str:
    """Открыть конверт GRC2; ошибки криптоядра переводятся в ошибки store."""
    if blob[:4] != GRC2_MAGIC:
        raise StoreError("not a GRC2 conversation file")
    try:
        body = envelope_codec.open(
            blob,
            store_type=StoreType.GRC,
            scope_id=context_id,
            record_id=None,
            field=None,
        )
    except (
        crypto_errors.KeyMissing,
        crypto_errors.KeyDestroyed,
        crypto_errors.RootKeyUnavailable,
    ) as exc:
        # Нет ROOT/DEK — конфигурационная проблема: останавливаем загрузку,
        # а не прячем файл в .unreadable.
        raise KeyMissing("GRC2 conversation requires a key this server does not have") from exc
    except crypto_errors.CryptoError as exc:
        raise StoreError("damaged, or not this conversation's file") from exc
    try:
        body = gzip.decompress(body)
        return body.decode("utf-8")
    except (OSError, EOFError, UnicodeDecodeError) as exc:
        raise StoreError("damaged, or not this conversation's file") from exc


def unpack(
    blob: bytes,
    context_id: str,
    codec: Optional[ConversationCodec],
    *,
    envelope_codec: Optional[EnvelopeCodec] = None,
    legacy_read: Optional[bool] = None,
) -> str:
    """The JSON of a conversation file (GRC2 при наличии EnvelopeCodec).

    Без ``envelope_codec`` поведение полностью совместимо со старым GRC1 API.
    С ``envelope_codec`` старые GRC1/plaintext читаются только при явном
    ``legacy_read=True``; иначе — :class:`DowngradeError`.
    """
    if blob[:4] == GRC2_MAGIC:
        if envelope_codec is None:
            raise KeyMissing("GRC2 conversation requires an EnvelopeCodec")
        return unpack_grc2(blob, context_id, envelope_codec)
    if envelope_codec is not None and not legacy_read:
        if blob[:4] == MAGIC:
            raise DowngradeError(
                "legacy GRC1/plaintext conversation is not allowed while GRC2 is active; "
                "use legacy_read=True or migrate_legacy()"
            )
    if blob[:4] != MAGIC or len(blob) < 5:
        raise StoreError("not a conversation file")
    flags, body = blob[4], blob[5:]
    if flags & SEALED:
        if codec is None:
            raise KeyMissing("sealed, and no secrets key is set (GRID_SECRETS_KEY)")
        body = codec.open(body, context_id.encode())
    if flags & COMPRESSED:
        body = gzip.decompress(body)
    return body.decode("utf-8")


class ConversationStore:
    """A directory of conversation files and the thread that writes them."""

    def __init__(
        self,
        directory: Path,
        codec: Optional[ConversationCodec] = None,
        *,
        envelope_codec: Optional[EnvelopeCodec] = None,
        keyring: Optional[Keyring] = None,
        user_id: Optional[str] = None,
        scope: str = "chat",
        legacy_read: bool = False,
    ) -> None:
        self.directory = Path(directory)
        self.codec = codec
        if envelope_codec is not None and keyring is not None:
            raise ValueError("pass either envelope_codec or keyring, not both")
        if keyring is not None:
            if not user_id:
                raise ValueError("keyring injection requires user_id")
            envelope_codec = EnvelopeCodec(keyring, user_id=user_id, scope=scope)
        #: Кодек GRC2; при None стор работает в старом GRC1-режиме.
        self.envelope_codec = envelope_codec
        #: Явное разрешение читать legacy GRC1/plaintext в GRC2-режиме.
        self.legacy_read = bool(legacy_read)
        self._revs: Dict[str, int] = {}
        self._pending: OrderedDict[str, Optional[str]] = OrderedDict()
        self._checkpoints: deque[tuple[str, str, dict, Future[None]]] = deque()
        self._manifest: Optional[dict] = None
        self._unsynced_parents: tuple[Path, ...] = ()
        self._busy = False
        self._failed = False
        self._condition = threading.Condition()
        self._thread: Optional[threading.Thread] = None
        self._atexit_cb: Optional[Callable[[], bool]] = None
        self._closed = False

    # -- reading ---------------------------------------------------------------
    @property
    def exists(self) -> bool:
        return (self.directory / MANIFEST).exists()

    def path_of(self, context_id: str) -> Path:
        return self.directory / f"{context_id}{SUFFIX}"

    def read(self, context_id: str) -> Optional[str]:
        """One conversation's JSON, or None when the store does not hold it.

        Read after write: a conversation with a write still queued is answered
        from the queue, so a caller never sees a stale file behind a newer
        :meth:`put` (or a file that a queued :meth:`remove` already deleted).
        The file is unpacked here, in the calling thread - one conversation,
        never the whole directory.
        """
        with self._condition:
            for queued_id, text, _manifest, _done in reversed(self._checkpoints):
                if queued_id == context_id:
                    return text
            if context_id in self._pending:
                return self._pending[context_id]
            # The writer takes an item out of the queue before it writes it: in
            # that window the queue is empty and the file is not there yet.
            # Waiting it out is what makes read-after-write hold.
            if self._busy:
                self._condition.wait_for(lambda: not self._busy, timeout=READ_SETTLE_SECONDS)
        path = self.path_of(context_id)
        if not path.is_file():
            return None
        return self._unpack(path.read_bytes(), context_id)

    def _unpack(self, blob: bytes, context_id: str) -> str:
        """Разобрать файл с учётом режима store (GRC2 или legacy)."""
        legacy = self.legacy_read if self.envelope_codec is not None else True
        return unpack(
            blob,
            context_id,
            self.codec,
            envelope_codec=self.envelope_codec,
            legacy_read=legacy,
        )

    def read_one(self, context_id: str) -> Optional[str]:
        """One conversation's JSON, read without touching the others.

        The name the catalog's sync uses (core.context.ContextManager): a start
        reads the conversations that are new or have changed one at a time, and
        nothing else in the directory is opened.

        A damaged file is moved aside and answered as None, exactly as
        :meth:`read_all` does for the whole directory; a sealed file raises
        :class:`KeyMissing` instead, because a missing key must stop the start
        rather than hide every chat behind ``.unreadable`` files.
        """
        try:
            return self.read(context_id)
        except (KeyMissing, DowngradeError):
            raise
        except (StoreError, OSError, EOFError, ValueError) as exc:
            self.quarantine(context_id, exc)
            return None

    def quarantine(self, context_id: str, reason: Any = None) -> None:
        """Move a conversation's unreadable file aside; it is never deleted.

        The same rule a whole-directory read follows (:meth:`read_all`): a
        damaged file is kept under ``.unreadable`` and logged, so what it holds
        can still be looked at, and the space loads without it.
        """
        path = self.path_of(context_id)
        kept = path.with_name(path.name + ".unreadable")
        logger.error("Conversation %s cannot be read (%s); kept as %s", context_id, reason, kept.name)
        try:
            os.replace(path, kept)
        except OSError:
            logger.error("Could not move %s aside", path.name)

    def ids(self) -> set:
        """The conversations the store holds, from their files' names.

        Nothing is unpacked: the directory listing is the record, adjusted by
        what the queue still owes - a queued write counts as stored, a queued
        removal as gone.
        """
        with self._condition:
            if self._busy:
                # Mid-write: the item is out of the queue and not yet a file.
                self._condition.wait_for(lambda: not self._busy, timeout=READ_SETTLE_SECONDS)
            # The listing is taken under the lock: a file is added or removed by
            # the writer while it holds this lock and marks itself busy, so a
            # name seen here is a name the queue agrees with.
            found = self._stored_names()
            for context_id, text in self._pending.items():
                if text is None:
                    found.discard(context_id)
                else:
                    found.add(context_id)
            for context_id, text, _manifest, _done in self._checkpoints:
                if text is None:
                    found.discard(context_id)
                else:
                    found.add(context_id)
        return found

    def _stored_names(self) -> set:
        """The conversation ids the directory holds; the caller holds the lock."""
        found = set()
        if self.directory.is_dir():
            for path in self.directory.glob(f"*{SUFFIX}"):
                found.add(path.name[: -len(SUFFIX)])
        return found

    def stat(self, context_id: str) -> Optional[Tuple[int, int]]:
        """``(size_bytes, mtime_ns)`` of one conversation's file; None when it
        is not stored. Used to tell an unchanged file from a rewritten one
        without unpacking either."""
        with self._condition:
            if context_id in self._pending and self._pending[context_id] is None:
                return None
            if context_id not in self._pending and self._busy:
                # The writer may have this very file out of the queue and not
                # yet in place: stat would answer for the gap.
                self._condition.wait_for(lambda: not self._busy, timeout=READ_SETTLE_SECONDS)
        try:
            stored = self.path_of(context_id).stat()
        except OSError:
            return None
        return (stored.st_size, stored.st_mtime_ns)

    def read_all(self) -> Tuple[dict, Dict[str, str]]:
        """(manifest, {id: JSON}) of the stored conversations. A damaged file is
        moved aside and logged, never silently dropped.

        A file sealed with a key the server lacks raises :class:`KeyMissing`
        before anything is moved: a missing or wrong ``GRID_SECRETS_KEY`` must
        stop the start, not empty every chat list behind ``.unreadable`` files.
        """
        manifest = json.loads((self.directory / MANIFEST).read_text(encoding="utf-8"))
        found: Dict[str, str] = {}
        damaged = []
        locked = []
        downgraded = []
        for path in sorted(self.directory.glob(f"*{SUFFIX}")):
            context_id = path.name[: -len(SUFFIX)]
            try:
                found[context_id] = self._unpack(path.read_bytes(), context_id)
            except KeyMissing:
                locked.append(path.name)
            except DowngradeError:
                downgraded.append(path.name)
            except (StoreError, OSError, EOFError, ValueError) as exc:
                damaged.append((path, context_id, exc))
        if locked:
            raise KeyMissing(
                f"{len(locked)} conversation file(s) in {self.directory} are sealed with a key this "
                f"server does not have (first: {locked[0]}). Set GRID_SECRETS_KEY to the key they were "
                "written with - a rotated key goes after the new one, comma-separated."
            )
        if downgraded:
            raise DowngradeError(
                f"{len(downgraded)} conversation file(s) in {self.directory} use legacy GRC1/plaintext "
                f"while GRC2 is active (first: {downgraded[0]}); set legacy_read=True or run "
                "migrate_legacy()"
            )
        for path, context_id, exc in damaged:
            kept = path.with_name(path.name + ".unreadable")
            logger.error("Conversation %s cannot be read (%s); kept as %s", context_id, exc, kept.name)
            try:
                os.replace(path, kept)
            except OSError:
                logger.error("Could not move %s aside", path)
        return manifest, found

    # -- writing ---------------------------------------------------------------
    def put(self, context_id: str, text: str) -> None:
        """Write a conversation's JSON soon; a newer put of it replaces this one."""
        self._queue(context_id, text)

    def remove(self, context_id: str) -> None:
        self._queue(context_id, None)

    def checkpoint(self, context_id: str, text: str, manifest: dict) -> Future[None]:
        """Queue an exact, durable snapshot ahead of the ordinary backlog.

        The caller serializes checkpoints and ordinary submissions for this id.
        This snapshot supersedes older pending writes to the same file; if it
        fails the caller must submit the authoritative state again. A write
        already in progress finishes first. No unrelated queued write is needed
        for this future, except creation of the store's initial manifest.
        """
        done: Future[None] = Future()
        with self._condition:
            self._pending.pop(context_id, None)
            self._checkpoints.append((context_id, text, dict(manifest), done))
            self._start()
            self._condition.notify_all()
        return done

    def set_manifest(self, manifest: dict) -> None:
        with self._condition:
            self._manifest = dict(manifest)
            self._start()
            self._condition.notify_all()

    def flush(self, *, durable: bool = False, timeout: float = 60.0) -> bool:
        """Wait until everything handed over is on disk; ``durable`` syncs the
        directory too. False when an ordinary write failed or the writer did
        not finish in time. Checkpoint errors go to their own futures."""
        with self._condition:
            done = self._condition.wait_for(
                lambda: not self._pending and not self._checkpoints and self._manifest is None and not self._busy,
                timeout=timeout,
            )
            failed, self._failed = self._failed, False
        if done and durable:
            self._sync_directory()
        return done and not failed

    def close(self, timeout: float = 5.0) -> None:
        """Write what is queued and stop the writer; the store holds nothing after.

        The exit hook registered when the writer started is taken off here: a
        store that was closed with its space must not be kept alive by the
        ``atexit`` module until the process ends. Closing twice is harmless.
        """
        self.flush()
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        self._forget_exit_hook()

    def _forget_exit_hook(self) -> None:
        """Take this store's ``atexit`` hook off, once."""
        with self._condition:
            callback, self._atexit_cb = self._atexit_cb, None
        if callback is not None:
            atexit.unregister(callback)

    def _queue(self, context_id: str, text: Optional[str]) -> None:
        with self._condition:
            self._pending[context_id] = text
            self._start()
            self._condition.notify_all()

    def _start(self) -> None:
        if self._atexit_cb is None:
            # A daemon thread dies with the process: what it holds is written first.
            # The hook is kept so close() can take it off again.
            self._atexit_cb = functools.partial(self.flush, timeout=10.0)
            atexit.register(self._atexit_cb)
        if self._thread is None or not self._thread.is_alive():
            self._closed = False
            self._thread = threading.Thread(target=self._run, name="conversation-writer", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        retry_at = 0.0
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: self._pending or self._checkpoints or self._manifest is not None or self._closed
                )
                checkpoint = self._checkpoints.popleft() if self._checkpoints else None
                context_id = text = manifest = None
                if checkpoint is not None:
                    context_id, text, manifest, done = checkpoint
                    if not done.set_running_or_notify_cancel():
                        self._condition.notify_all()
                        continue
                elif not self._pending and self._manifest is None:
                    return
                elif (pause := retry_at - time.monotonic()) > 0:
                    self._condition.wait(timeout=pause)
                    continue
                elif self._pending:
                    context_id, text = self._pending.popitem(last=False)
                else:
                    manifest, self._manifest = self._manifest, None
                self._busy = True
            try:
                if not self.directory.is_dir():
                    # Sync the parent entries for any directories we create,
                    # even if the first write is ordinary or mkdir partly fails.
                    parents = []
                    path = self.directory
                    while not path.exists() and path != path.parent:
                        path = path.parent
                        parents.append(path)
                    with self._condition:
                        self._unsynced_parents = tuple(dict.fromkeys(parents + list(self._unsynced_parents)))
                    self.directory.mkdir(parents=True, exist_ok=True)
                if context_id is not None:
                    if text is None:
                        self.path_of(context_id).unlink(missing_ok=True)
                        self._revs.pop(context_id, None)
                    else:
                        if self.envelope_codec is not None:
                            # rev растёт при каждой перезаписи, чтобы не
                            # переиспользовать одноразовый ключ записи.
                            rev = self._next_rev(context_id)
                            data = pack_grc2(text, context_id, self.envelope_codec, rev=rev)
                        else:
                            data = pack(text, context_id, self.codec)
                        self._write(self.path_of(context_id), data)
                if manifest is not None and (checkpoint is None or not self.exists):
                    self._write(self.directory / MANIFEST, json.dumps(manifest).encode("utf-8"))
                if checkpoint is not None:
                    self._sync_directory()
            except Exception as exc:
                logger.exception("Writing conversations to %s failed", self.directory)
                if checkpoint is not None:
                    done.set_exception(exc)
                else:
                    retry_at = time.monotonic() + RETRY_PAUSE
                    with self._condition:
                        self._failed = True
                        if context_id is not None:
                            # A checkpoint already queued supersedes this write.
                            if not any(job[0] == context_id for job in self._checkpoints):
                                self._pending.setdefault(context_id, text)
                        elif self._manifest is None:
                            self._manifest = manifest
            else:
                if checkpoint is not None:
                    done.set_result(None)
            finally:
                with self._condition:
                    self._busy = False
                    self._condition.notify_all()

    def _sync_directory(self) -> None:
        if os.name == "posix":
            with self._condition:
                parents = self._unsynced_parents
            for path in (self.directory, *parents):
                self._fsync_directory(path)
            with self._condition:
                if self._unsynced_parents is parents:
                    self._unsynced_parents = ()

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        partial = path.with_name(path.name + ".tmp")
        with open(partial, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(partial, path)

    def _next_rev(self, context_id: str) -> int:
        """Следующая монотонная ревизия для GRC2-файла разговора."""
        rev = self._revs.get(context_id, 0)
        path = self.path_of(context_id)
        try:
            if path.is_file():
                blob = path.read_bytes()
                if blob[:4] == GRC2_MAGIC:
                    header, _ciphertext = parse_header(blob)
                    rev = max(rev, header.rev)
        except Exception:
            # Повреждённый/старый файл не мешает выбрать новую ревизию:
            # запись всё равно заменит его атомарно.
            pass
        rev += 1
        self._revs[context_id] = rev
        return rev

    def migrate_legacy(
        self,
        *,
        codec: Optional[ConversationCodec] = None,
        legacy_read: bool = True,
    ) -> "MigrationReport":
        """Явно мигрировать GRC1/plaintext-файлы этого store в GRC2.

        Идемпотентно: уже корректные GRC2-файлы пропускаются. Перед заменой
        исходника временный GRC2-файл проходит roundtrip-проверку и fsync;
        после ``os.replace`` синхронизируется каталог.
        """
        if self.envelope_codec is None:
            raise ValueError("GRC2 migration requires an injected EnvelopeCodec")
        if not self.flush(durable=True):
            raise StoreError("conversation store could not be flushed before migration")
        report = migrate_legacy(
            self.directory,
            envelope_codec=self.envelope_codec,
            codec=self.codec if codec is None else codec,
            legacy_read=legacy_read,
        )
        for context_id in report.migrated:
            self._revs.pop(context_id, None)
        return report


@dataclass(frozen=True)
class MigrationReport:
    """Итог миграции: что переписано, что уже было GRC2, какие tmp убраны."""

    migrated: Tuple[str, ...] = ()
    skipped: Tuple[str, ...] = ()
    removed_temp: Tuple[str, ...] = ()


def _fsync_directory(path: Path) -> None:
    """Синхронизировать каталог после атомарной замены файла."""
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_durable(path: Path, data: bytes) -> None:
    """Записать файл с fsync содержимого (без rename)."""
    with open(path, "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def migrate_legacy(
    directory: Path,
    *,
    envelope_codec: EnvelopeCodec,
    codec: Optional[ConversationCodec] = None,
    legacy_read: bool = True,
) -> MigrationReport:
    """Атомарно и идемпотентно перевести ``*.grc`` каталога на GRC2.

    Явный legacy-режим: функция сама читает GRC1/plaintext (через ``codec``
    для запечатанных GRC1 и без ключа для compressed-only), затем для каждого
    файла:

    1. шифрует JSON в GRC2 (rev=1);
    2. пишет во временный ``*.grc.migrate.tmp`` с fsync;
    3. проверяет roundtrip (открывает tmp тем же EnvelopeCodec и сравнивает
       с исходным текстом) — только после этого заменяет исходный файл;
    4. ``os.replace`` + fsync каталога + контрольное чтение результата.

    Сбой до ``os.replace`` оставляет исходный legacy-файл нетронутым, а tmp
    убирается (или подчищается при следующем запуске). Сбой после replace
    оставляет уже проверенный GRC2, поэтому повторный запуск идемпотентно
    пропустит его.
    """
    if envelope_codec is None:
        raise ValueError("migrate_legacy requires an EnvelopeCodec")
    directory = Path(directory)
    if not directory.is_dir():
        raise StoreError(f"{directory} is not a conversation store directory")

    migrated: list = []
    skipped: list = []
    removed_temp: list = []

    # Подчистить хвосты прошлого crash-resume (недописанные/проверенные tmp).
    for tmp in sorted(directory.glob(f"*{SUFFIX}{MIGRATE_TMP_SUFFIX}")):
        context_id = tmp.name[: -len(f"{SUFFIX}{MIGRATE_TMP_SUFFIX}")]
        try:
            tmp.unlink()
        except OSError:
            logger.warning("Could not remove stale migration temp %s", tmp.name)
        else:
            removed_temp.append(context_id)

    for path in sorted(directory.glob(f"*{SUFFIX}")):
        context_id = path.name[: -len(SUFFIX)]
        blob = path.read_bytes()
        if blob[:4] == GRC2_MAGIC:
            # Уже GRC2: проверяем целостность и привязку, не перезаписываем.
            unpack_grc2(blob, context_id, envelope_codec)
            skipped.append(context_id)
            continue
        # Явное чтение legacy-формата (GRC1/plaintext).
        text = unpack(
            blob,
            context_id,
            codec,
            envelope_codec=envelope_codec,
            legacy_read=legacy_read,
        )
        data = pack_grc2(text, context_id, envelope_codec, rev=1)
        tmp = path.with_name(path.name + MIGRATE_TMP_SUFFIX)
        try:
            _write_durable(tmp, data)
            # Проверка ДО замены/удаления исходника.
            if unpack_grc2(tmp.read_bytes(), context_id, envelope_codec) != text:
                raise StoreError(f"migration roundtrip verification failed for {context_id}")
            os.replace(tmp, path)
            _fsync_directory(directory)
            # Контрольное чтение уже на месте (после durable replace).
            if unpack_grc2(path.read_bytes(), context_id, envelope_codec) != text:
                raise StoreError(f"migration post-verify failed for {context_id}")
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        migrated.append(context_id)

    return MigrationReport(
        migrated=tuple(migrated),
        skipped=tuple(skipped),
        removed_temp=tuple(removed_temp),
    )


def export_legacy(
    directory: Path,
    target: Path,
    codec: Optional[ConversationCodec],
    *,
    envelope_codec: Optional[EnvelopeCodec] = None,
    legacy_read: bool = False,
) -> int:
    """Write the store's conversations as the old single file (``conversations.json``).

    The way back to a build without the store: that build reads *target* where
    it kept its conversations. Returns how many conversations were written.
    """
    store = ConversationStore(
        Path(directory),
        codec,
        envelope_codec=envelope_codec,
        legacy_read=legacy_read,
    )
    if not store.exists:
        raise StoreError(f"{directory} holds no conversation store ({MANIFEST} is missing)")
    manifest, found = store.read_all()
    parts = [json.dumps(context_id) + ":" + text for context_id, text in found.items()]
    document = (
        '{"active_context_id":' + json.dumps(manifest.get("active_context_id"))
        + ',"contexts":{' + ",".join(parts) + "}}"
    )
    ConversationStore._write(Path(target), document.encode("utf-8"))
    return len(found)


def main(argv: Optional[list] = None) -> int:
    """``python -m core.conversation_store export <store dir> <conversations.json>``."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core.conversation_store")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="write the store back as the old single conversations file")
    export.add_argument("directory", type=Path)
    export.add_argument("target", type=Path)
    args = parser.parse_args(argv)
    if args.target.exists():
        parser.error(f"{args.target} exists; move it aside first")
    count = export_legacy(args.directory, args.target, ConversationCodec.from_secrets(os.environ.get("GRID_SECRETS_KEY")))
    print(f"Wrote {count} conversation(s) to {args.target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
