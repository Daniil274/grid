"""Высокоуровневый кодек: keyring + конверт GRC2 с привязкой к контексту.

``EnvelopeCodec`` — стабильная точка интеграции для адаптеров хранилищ
(conversations, catalog, trace, search, memory, ...):

- ``seal(...)`` находит/создаёт активный DEK для (user, scope, scope_id),
  выводит одноразовый MK и возвращает байты GRC2 (или ``g2:``-текст);
- ``open(...)`` строго разбирает заголовок, сверяет привязку к ожидаемому
  (store_type, user_id, scope_id, record_id, field), находит ключ в keyring,
  проверяет scope/user/scope_id/epoch, разворачивает DEK и открывает AEAD.

Любое расхождение или отсутствие ROOT/ключа — исключение (fail-closed),
никакого возврата к plaintext.
"""

from __future__ import annotations

from typing import Optional

from .envelope import (
    Header,
    decode_text,
    encode_text,
    open_envelope,
    parse_header,
    seal_envelope,
    verify_binding,
)
from .errors import EnvelopeBindingError, KeyDestroyed, KeyMissing, KeyringError
from .keyring import (
    STATE_ACTIVE,
    STATE_DESTROYED,
    STATE_RETIRED,
    SCOPE_CHAT,
    SCOPE_STORE,
    DekRecord,
    Keyring,
)

_MAX_REV = 0xFFFFFFFFFFFFFFFF
_VALID_SCOPES = (SCOPE_CHAT, SCOPE_STORE)


class EnvelopeCodec:
    """Шифрование/расшифровка записей одного пользователя и области ключей."""

    def __init__(self, keyring: Keyring, *, user_id: str, scope: str = SCOPE_CHAT) -> None:
        if not isinstance(user_id, str) or not user_id:
            raise ValueError("user_id must be a non-empty string")
        if scope not in _VALID_SCOPES:
            raise ValueError(f"scope must be one of {_VALID_SCOPES}")
        self.keyring = keyring
        self.user_id = user_id
        self.scope = scope

    def _resolve_active_record(self, scope_id: str, epoch: Optional[int]) -> DekRecord:
        if epoch is None:
            return self.keyring.ensure_active(self.user_id, self.scope, scope_id)
        record = self.keyring.get_epoch(self.user_id, self.scope, scope_id, epoch)
        if record is None:
            raise KeyMissing("no key for the requested epoch")
        if record.state == STATE_DESTROYED:
            raise KeyDestroyed("key for the requested epoch was destroyed")
        if record.state != STATE_ACTIVE:
            raise KeyringError("requested epoch is not active")
        return record

    def seal(
        self,
        *,
        store_type: int,
        scope_id: str,
        record_id: Optional[str],
        field: Optional[str],
        plaintext: bytes,
        rev: int,
        epoch: Optional[int] = None,
    ) -> bytes:
        """Зашифровать запись в конверт GRC2 (байты)."""
        if not isinstance(plaintext, (bytes, bytearray, memoryview)):
            raise TypeError("plaintext must be bytes")
        if not isinstance(rev, int) or isinstance(rev, bool) or not (0 <= rev <= _MAX_REV):
            raise ValueError("rev must be an integer in 0..2^64-1")
        record = self._resolve_active_record(scope_id, epoch)
        dek = self.keyring.unwrap(record)
        return seal_envelope(
            dek,
            store_type=store_type,
            user_id=self.user_id,
            scope_id=scope_id,
            record_id=record_id,
            field=field,
            epoch=record.epoch,
            rev=rev,
            plaintext=bytes(plaintext),
        )

    def open(
        self,
        blob: bytes,
        *,
        store_type: int,
        scope_id: str,
        record_id: Optional[str],
        field: Optional[str],
    ) -> bytes:
        """Проверить привязку и расшифровать конверт GRC2 (байты)."""
        header, _ciphertext = parse_header(blob)
        verify_binding(
            header,
            store_type=store_type,
            user_id=self.user_id,
            scope_id=scope_id,
            record_id=record_id,
            field=field,
        )
        record = self.keyring.get(header.key_id)
        if record is None:
            raise KeyMissing("envelope key is not present in keyring")
        if (
            record.user_id != self.user_id
            or record.scope != self.scope
            or record.scope_id != header.scope_id
            or record.epoch != header.epoch
        ):
            raise EnvelopeBindingError("keyring key does not match envelope context")
        if record.state == STATE_DESTROYED:
            raise KeyDestroyed("envelope key was destroyed")
        if record.state not in (STATE_ACTIVE, STATE_RETIRED):
            raise KeyringError("unknown key state")
        dek = self.keyring.unwrap(record)
        return open_envelope(
            dek,
            blob,
            store_type=store_type,
            user_id=self.user_id,
            scope_id=scope_id,
            record_id=record_id,
            field=field,
        )

    def seal_text(
        self,
        *,
        store_type: int,
        scope_id: str,
        record_id: Optional[str],
        field: Optional[str],
        plaintext: bytes,
        rev: int,
        epoch: Optional[int] = None,
    ) -> str:
        """Текстовый слой: ``g2:`` + base64url(GRC2)."""
        return encode_text(
            self.seal(
                store_type=store_type,
                scope_id=scope_id,
                record_id=record_id,
                field=field,
                plaintext=plaintext,
                rev=rev,
                epoch=epoch,
            )
        )

    def open_text(
        self,
        text: str,
        *,
        store_type: int,
        scope_id: str,
        record_id: Optional[str],
        field: Optional[str],
    ) -> bytes:
        return self.open(
            decode_text(text),
            store_type=store_type,
            scope_id=scope_id,
            record_id=record_id,
            field=field,
        )

    def header_of(self, blob: bytes) -> Header:
        """Разобрать заголовок конверта (для миграции/диагностики)."""
        header, _ = parse_header(blob)
        return header


def decode_base64url(text: str) -> bytes:
    """Утилита для адаптеров, хранящих ``g2:``-строки."""
    return decode_text(text)


def encode_base64url(blob: bytes) -> str:
    """Утилита для адаптеров, хранящих ``g2:``-строки."""
    return encode_text(blob)


__all__ = ["EnvelopeCodec", "encode_base64url", "decode_base64url"]
