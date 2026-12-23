"""Durable keyring: per-user KEK -> случайный DEK на чат/стор и эпоху.

Хранилище — SQLite-файл (права 0600, WAL, synchronous=FULL, secure_delete=ON).
В БД лежит только обёрнутый DEK: ``wrapped_dek = AES-256-GCM(K_user, nonce,
DEK, AAD=wrap_aad)``, где ``K_user = HKDF(ROOT, salt=user_id)``, а AAD
реконструируется из колонок строки (scope, user_id, scope_id, epoch). Голый
DEK никогда не записывается на диск и не возвращается из ``DekRecord``.

Жизненный цикл эпохи:
- ``active`` — текущая для записи;
- ``retired`` — старая, доступна только для чтения истории;
- ``destroyed`` — crypto-shred: ``wrapped_dek`` обнулён, чтение запрещено.

Запись keyring коммитится с ``synchronous=FULL`` ДО записи шифртекста данных;
повторное открытие файла видит те же ключи.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .envelope import derive_key_id
from .errors import (
    KeyDestroyed,
    KeyMissing,
    KeyringDecryptError,
    KeyringError,
    RootKeyUnavailable,
)
from .keyprovider import KeyProvider, derive_user_kek
from .tlv import canon_tlv

logger = logging.getLogger("grid.crypto.keyring")

STATE_ACTIVE = "active"
STATE_RETIRED = "retired"
STATE_DESTROYED = "destroyed"
_VALID_STATES = (STATE_ACTIVE, STATE_RETIRED, STATE_DESTROYED)

SCOPE_CHAT = "chat"
SCOPE_STORE = "store"
_VALID_SCOPES = (SCOPE_CHAT, SCOPE_STORE)

WRAP_SUITE_AES_256_GCM_KEK_V2 = 0x0001

_WRAP_AAD_TAG_VERSION = 1
_WRAP_AAD_TAG_SCOPE = 2
_WRAP_AAD_TAG_USER_ID = 3
_WRAP_AAD_TAG_SCOPE_ID = 4
_WRAP_AAD_TAG_EPOCH = 5

_MAX_EPOCH = 0xFFFFFFFF

_COLUMNS = (
    "key_id, user_id, scope, scope_id, epoch, wrap_suite, "
    "wrap_nonce, wrapped_dek, state, created_at, destroyed_at"
)


@dataclass(frozen=True)
class DekRecord:
    """Метаданные ключа из keyring. Открытого DEK здесь нет."""

    key_id: bytes
    user_id: str
    scope: str
    scope_id: str
    epoch: int
    wrap_suite: int
    wrap_nonce: bytes
    wrapped_dek: bytes
    state: str
    created_at: float
    destroyed_at: Optional[float] = None

    @property
    def destroyed(self) -> bool:
        return self.state == STATE_DESTROYED


def wrap_aad(scope: str, user_id: str, scope_id: str, epoch: int) -> bytes:
    """Канонический AAD обёртки DEK — реконструируется из колонок строки."""
    return canon_tlv(
        {
            _WRAP_AAD_TAG_VERSION: b"grid:dek:v2",
            _WRAP_AAD_TAG_SCOPE: scope.encode("utf-8"),
            _WRAP_AAD_TAG_USER_ID: user_id.encode("utf-8"),
            _WRAP_AAD_TAG_SCOPE_ID: scope_id.encode("utf-8"),
            _WRAP_AAD_TAG_EPOCH: epoch.to_bytes(4, "big"),
        }
    )


def _validate_scope(user_id: str, scope: str, scope_id: str) -> None:
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id must be a non-empty string")
    if scope not in _VALID_SCOPES:
        raise ValueError(f"scope must be one of {_VALID_SCOPES}")
    if not isinstance(scope_id, str) or not scope_id:
        raise ValueError("scope_id must be a non-empty string")


def _validate_epoch(epoch: int) -> None:
    if not isinstance(epoch, int) or isinstance(epoch, bool) or not (1 <= epoch <= _MAX_EPOCH):
        raise ValueError("epoch must be an integer in 1..2^32-1")


def _row_to_record(row: sqlite3.Row) -> DekRecord:
    return DekRecord(
        key_id=bytes(row["key_id"]),
        user_id=row["user_id"],
        scope=row["scope"],
        scope_id=row["scope_id"],
        epoch=int(row["epoch"]),
        wrap_suite=int(row["wrap_suite"]),
        wrap_nonce=bytes(row["wrap_nonce"]),
        wrapped_dek=bytes(row["wrapped_dek"]),
        state=row["state"],
        created_at=float(row["created_at"]),
        destroyed_at=None if row["destroyed_at"] is None else float(row["destroyed_at"]),
    )


class Keyring:
    """SQLite-keyring с per-user KEK и случайными DEK на чат/стор/эпоху."""

    def __init__(self, path: Path, provider: KeyProvider) -> None:
        self.path = Path(path)
        self.provider = provider
        self._lock = threading.RLock()
        self._closed = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Файл keyring создаётся 0600 заранее (и существующий сразу
        # поджимается), чтобы SQLite не открыл его с umask-правами.
        try:
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(descriptor)
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._restrict_permissions()
        self._conn = sqlite3.connect(
            str(self.path),
            isolation_level=None,
            check_same_thread=False,
            timeout=5.0,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            # WAL мог появиться прямо сейчас: закрываем окно прав до первой
            # записи обёрнутых DEK.
            self._restrict_permissions()
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA secure_delete=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._init_schema()
            self._restrict_permissions()
        except Exception:
            self._conn.close()
            raise

    # -- служебное -------------------------------------------------------------
    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS keyring (
                key_id BLOB PRIMARY KEY,
                user_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                epoch INTEGER NOT NULL,
                wrap_suite INTEGER NOT NULL,
                wrap_nonce BLOB NOT NULL,
                wrapped_dek BLOB NOT NULL,
                state TEXT NOT NULL,
                created_at REAL NOT NULL,
                destroyed_at REAL,
                UNIQUE(user_id, scope, scope_id, epoch)
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS keyring_scope_idx "
            "ON keyring(user_id, scope, scope_id, state)"
        )

    def _restrict_permissions(self) -> None:
        """Файл keyring и его WAL/SHM — только владельцу (0600)."""
        for candidate in (
            self.path,
            self.path.with_name(self.path.name + "-wal"),
            self.path.with_name(self.path.name + "-shm"),
        ):
            if candidate.exists():
                try:
                    os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def _check_open(self) -> None:
        if self._closed:
            raise KeyringError("keyring is closed")

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        # BEGIN IMMEDIATE берёт write-lock, но ещё ничего не записал: права
        # WAL/SHM должны быть 0600 до появления в них wrapped DEK.
        self._restrict_permissions()
        try:
            yield
        except BaseException:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            self._conn.execute("COMMIT")
            # WAL/SHM могли появиться только что — вернуть им 0600.
            self._restrict_permissions()

    def _require_roots(self) -> Tuple[bytes, ...]:
        roots = self.provider.root_keys()
        if not roots:
            raise RootKeyUnavailable("no root key available")
        return roots

    def _fetch_key_locked(self, key_id: bytes) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            f"SELECT {_COLUMNS} FROM keyring WHERE key_id = ?", (key_id,)
        ).fetchone()

    def _fetch_active_locked(self, user_id: str, scope: str, scope_id: str) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            f"SELECT {_COLUMNS} FROM keyring WHERE user_id = ? AND scope = ? AND scope_id = ? AND state = ? "
            "ORDER BY epoch DESC LIMIT 1",
            (user_id, scope, scope_id, STATE_ACTIVE),
        ).fetchone()

    def _fetch_epoch_locked(
        self, user_id: str, scope: str, scope_id: str, epoch: int
    ) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            f"SELECT {_COLUMNS} FROM keyring WHERE user_id = ? AND scope = ? AND scope_id = ? AND epoch = ?",
            (user_id, scope, scope_id, epoch),
        ).fetchone()

    def _max_epoch_locked(self, user_id: str, scope: str, scope_id: str) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(epoch), 0) AS max_epoch FROM keyring "
            "WHERE user_id = ? AND scope = ? AND scope_id = ?",
            (user_id, scope, scope_id),
        ).fetchone()
        return int(row["max_epoch"])

    def _scope_has_destroyed_locked(self, user_id: str, scope: str, scope_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM keyring WHERE user_id = ? AND scope = ? AND scope_id = ? AND state = ? LIMIT 1",
            (user_id, scope, scope_id, STATE_DESTROYED),
        ).fetchone()
        return row is not None

    def _scope_has_any_locked(self, user_id: str, scope: str, scope_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM keyring WHERE user_id = ? AND scope = ? AND scope_id = ? LIMIT 1",
            (user_id, scope, scope_id),
        ).fetchone()
        return row is not None

    def _new_wrapped_key_locked(
        self,
        user_id: str,
        scope: str,
        scope_id: str,
        epoch: int,
        roots: Tuple[bytes, ...],
    ) -> Tuple[bytes, bytes, bytes]:
        """Сгенерировать случайный DEK и вернуть (key_id, wrap_nonce, wrapped_dek)."""
        key_id = b""
        for _ in range(8):
            dek = os.urandom(32)
            candidate = derive_key_id(dek)
            if self._fetch_key_locked(candidate) is None:
                key_id = candidate
                break
        else:  # практически недостижимо
            raise KeyringError("could not allocate unique key_id")
        kek = derive_user_kek(roots[0], user_id)
        nonce = os.urandom(12)
        aad = wrap_aad(scope, user_id, scope_id, epoch)
        wrapped = AESGCM(kek).encrypt(nonce, dek, aad)
        # dek — локальная переменная, на диск не попадает.
        return key_id, nonce, wrapped

    # -- публичное API ---------------------------------------------------------
    @property
    def provider_available(self) -> bool:
        return self.provider.available

    def get(self, key_id: bytes) -> Optional[DekRecord]:
        if not isinstance(key_id, (bytes, bytearray, memoryview)) or len(key_id) != 8:
            raise ValueError("key_id must be 8 bytes")
        with self._lock:
            self._check_open()
            row = self._fetch_key_locked(bytes(key_id))
            return None if row is None else _row_to_record(row)

    def active(self, user_id: str, scope: str, scope_id: str) -> Optional[DekRecord]:
        _validate_scope(user_id, scope, scope_id)
        with self._lock:
            self._check_open()
            row = self._fetch_active_locked(user_id, scope, scope_id)
            return None if row is None else _row_to_record(row)

    def get_epoch(self, user_id: str, scope: str, scope_id: str, epoch: int) -> Optional[DekRecord]:
        _validate_scope(user_id, scope, scope_id)
        _validate_epoch(epoch)
        with self._lock:
            self._check_open()
            row = self._fetch_epoch_locked(user_id, scope, scope_id, epoch)
            return None if row is None else _row_to_record(row)

    def list_keys(
        self,
        user_id: Optional[str] = None,
        scope: Optional[str] = None,
        scope_id: Optional[str] = None,
    ) -> List[DekRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if scope is not None:
            if scope not in _VALID_SCOPES:
                raise ValueError(f"scope must be one of {_VALID_SCOPES}")
            clauses.append("scope = ?")
            params.append(scope)
        if scope_id is not None:
            clauses.append("scope_id = ?")
            params.append(scope_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            self._check_open()
            rows = self._conn.execute(
                f"SELECT {_COLUMNS} FROM keyring{where} ORDER BY created_at, epoch", params
            ).fetchall()
            return [_row_to_record(row) for row in rows]

    def create_epoch(
        self,
        user_id: str,
        scope: str,
        scope_id: str,
        *,
        epoch: Optional[int] = None,
    ) -> DekRecord:
        """Создать новую эпоху DEK (durable, атомарно).

        При ``epoch=None`` номер = max(epoch)+1, предыдущая активная эпоха
        переводится в ``retired``. Явный номер должен быть свободным.
        """
        _validate_scope(user_id, scope, scope_id)
        if epoch is not None:
            _validate_epoch(epoch)
        roots = self._require_roots()
        with self._lock:
            self._check_open()
            with self._transaction():
                if self._scope_has_destroyed_locked(user_id, scope, scope_id):
                    # Уничтоженная область терминальна: не воскрешаем её новой эпохой.
                    raise KeyDestroyed("key scope was destroyed")
                if epoch is None:
                    epoch = self._max_epoch_locked(user_id, scope, scope_id) + 1
                    if epoch > _MAX_EPOCH:
                        raise KeyringError("epoch overflow")
                elif self._fetch_epoch_locked(user_id, scope, scope_id, epoch) is not None:
                    raise KeyringError("epoch already exists")
                now = time.time()
                key_id, nonce, wrapped = self._new_wrapped_key_locked(
                    user_id, scope, scope_id, epoch, roots
                )
                self._conn.execute(
                    "UPDATE keyring SET state = ? "
                    "WHERE user_id = ? AND scope = ? AND scope_id = ? AND state = ?",
                    (STATE_RETIRED, user_id, scope, scope_id, STATE_ACTIVE),
                )
                self._conn.execute(
                    "INSERT INTO keyring "
                    "(key_id, user_id, scope, scope_id, epoch, wrap_suite, wrap_nonce, "
                    "wrapped_dek, state, created_at, destroyed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        key_id,
                        user_id,
                        scope,
                        scope_id,
                        epoch,
                        WRAP_SUITE_AES_256_GCM_KEK_V2,
                        nonce,
                        wrapped,
                        STATE_ACTIVE,
                        now,
                    ),
                )
                record = DekRecord(
                    key_id=key_id,
                    user_id=user_id,
                    scope=scope,
                    scope_id=scope_id,
                    epoch=epoch,
                    wrap_suite=WRAP_SUITE_AES_256_GCM_KEK_V2,
                    wrap_nonce=nonce,
                    wrapped_dek=wrapped,
                    state=STATE_ACTIVE,
                    created_at=now,
                    destroyed_at=None,
                )
        return record

    def rotate(self, user_id: str, scope: str, scope_id: str) -> DekRecord:
        """Ротация: новая эпоха DEK, старая становится retired."""
        return self.create_epoch(user_id, scope, scope_id)

    def ensure_active(self, user_id: str, scope: str, scope_id: str) -> DekRecord:
        """Вернуть активный DEK или атомарно создать первую/следующую эпоху."""
        _validate_scope(user_id, scope, scope_id)
        with self._lock:
            self._check_open()
            with self._transaction():
                row = self._fetch_active_locked(user_id, scope, scope_id)
                if row is not None:
                    return _row_to_record(row)
                if self._scope_has_destroyed_locked(user_id, scope, scope_id):
                    raise KeyDestroyed("key scope was destroyed")
                if self._scope_has_any_locked(user_id, scope, scope_id):
                    # Есть эпохи, но нет активной — не создаём ключ молча (fail-closed).
                    raise KeyMissing("no active key for scope")
                roots = self._require_roots()
                epoch = self._max_epoch_locked(user_id, scope, scope_id) + 1
                if epoch > _MAX_EPOCH:
                    raise KeyringError("epoch overflow")
                now = time.time()
                key_id, nonce, wrapped = self._new_wrapped_key_locked(
                    user_id, scope, scope_id, epoch, roots
                )
                self._conn.execute(
                    "INSERT INTO keyring "
                    "(key_id, user_id, scope, scope_id, epoch, wrap_suite, wrap_nonce, "
                    "wrapped_dek, state, created_at, destroyed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        key_id,
                        user_id,
                        scope,
                        scope_id,
                        epoch,
                        WRAP_SUITE_AES_256_GCM_KEK_V2,
                        nonce,
                        wrapped,
                        STATE_ACTIVE,
                        now,
                    ),
                )
                return DekRecord(
                    key_id=key_id,
                    user_id=user_id,
                    scope=scope,
                    scope_id=scope_id,
                    epoch=epoch,
                    wrap_suite=WRAP_SUITE_AES_256_GCM_KEK_V2,
                    wrap_nonce=nonce,
                    wrapped_dek=wrapped,
                    state=STATE_ACTIVE,
                    created_at=now,
                    destroyed_at=None,
                )

    def unwrap(self, record: DekRecord) -> bytes:
        """Развернуть DEK из актуальной записи keyring (только в памяти).

        Состояние перечитывается из БД, поэтому устаревший ``DekRecord`` не
        позволит обойти crypto-shred.
        """
        if not isinstance(record, DekRecord):
            raise TypeError("record must be DekRecord")
        current = self.get(record.key_id)
        if current is None:
            raise KeyMissing("key is not present in keyring")
        if current.state == STATE_DESTROYED:
            raise KeyDestroyed("key was destroyed")
        if current.state not in (STATE_ACTIVE, STATE_RETIRED):
            raise KeyringError("unknown key state")
        if current.wrap_suite != WRAP_SUITE_AES_256_GCM_KEK_V2:
            raise KeyringError("unsupported wrap suite")
        if len(current.wrap_nonce) != 12 or not current.wrapped_dek:
            raise KeyringError("keyring entry is incomplete")
        roots = self._require_roots()
        aad = wrap_aad(current.scope, current.user_id, current.scope_id, current.epoch)
        for root in roots:
            kek = derive_user_kek(root, current.user_id)
            try:
                dek = AESGCM(kek).decrypt(current.wrap_nonce, current.wrapped_dek, aad)
            except InvalidTag:
                continue
            if len(dek) != 32:
                raise KeyringDecryptError("unwrapped key has wrong length")
            if derive_key_id(dek) != current.key_id:
                raise KeyringDecryptError("unwrapped key does not match key_id")
            return dek
        raise KeyringDecryptError("root key cannot unwrap this DEK")

    def destroy(self, user_id: str, scope: str, scope_id: str) -> int:
        """Crypto-shred всех эпох области: обнулить wrapped_dek и пометить destroyed."""
        _validate_scope(user_id, scope, scope_id)
        with self._lock:
            self._check_open()
            with self._transaction():
                cursor = self._conn.execute(
                    "UPDATE keyring SET state = ?, wrapped_dek = X'', wrap_nonce = X'', destroyed_at = ? "
                    "WHERE user_id = ? AND scope = ? AND scope_id = ? AND state != ?",
                    (STATE_DESTROYED, time.time(), user_id, scope, scope_id, STATE_DESTROYED),
                )
                count = cursor.rowcount
            if count:
                self._scrub()
            return count

    def destroy_key(self, key_id: bytes) -> bool:
        """Crypto-shred одного ключа по key_id."""
        if not isinstance(key_id, (bytes, bytearray, memoryview)) or len(key_id) != 8:
            raise ValueError("key_id must be 8 bytes")
        with self._lock:
            self._check_open()
            with self._transaction():
                cursor = self._conn.execute(
                    "UPDATE keyring SET state = ?, wrapped_dek = X'', wrap_nonce = X'', destroyed_at = ? "
                    "WHERE key_id = ? AND state != ?",
                    (STATE_DESTROYED, time.time(), bytes(key_id), STATE_DESTROYED),
                )
                changed = cursor.rowcount > 0
            if changed:
                self._scrub()
            return changed

    def _scrub(self) -> None:
        """Убрать старые байты из WAL/страниц после обнуления wrapped_dek."""
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error as exc:
            logger.warning("keyring scrub incomplete: %s", exc)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()
            self._closed = True

    def __enter__(self) -> "Keyring":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
