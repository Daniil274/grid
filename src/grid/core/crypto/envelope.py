"""Строгий самодостаточный конверт GRC2 (AES-256-GCM) и канонический AAD.

Заголовок конверта содержит ВСЕ входы расшифровки, поэтому внешний ledger/rev
не нужен: ``rev``, ``epoch``, ``key_id``, ``nonce``, ``suite_id``, ``flags``,
``store_type``, ``user_id``, ``scope_id``, ``record_id``, ``field`` лежат в
самом конверте и целиком входят в AAD.

Бинарный формат заголовка (фиксированный порядок, строгий разбор):
    magic       4   b"GRC2"
    version     1   = 2
    suite_id    2   big-endian (0x0001 = AES-256-GCM)
    flags       1   = 0 (любой иной бит — отказ)
    key_kind    1   = 0 (DEK)
    key_id      8
    epoch       4   big-endian uint32 (>= 1)
    rev         8   big-endian uint64
    nonce       12
    store_type  1   1..255
    user_id     str (uint16 len + utf8, непустая)
    scope_id    str (uint16 len + utf8, непустая)
    record_id   nullable str (0x00 | 0x01 + str)
    field       nullable str (0x00 | 0x01 + str)
    ciphertext  остаток (>= 16 байт тега GCM)

AAD = ``canon_tlv`` от полей заголовка с ``aad_version=2``. Чтение полностью
самодостаточно: копия конверта в другой чат/пользователя/запись/поле/ревизию
не откроется.

Стратегия nonce: для каждой записи выводится одноразовый ключ
``MK = HKDF(DEK, salt=scope_id, info="grid:record-v2" || canon_tlv(...))``,
включающий ``user_id/store_type/scope_id/epoch/rev/record_id/field``. Nonce —
12 случайных байт на одну операцию шифрования под одноразовым MK (лимит
SP 800-38D §8.3 не достигается). При перезаписи той же записи вызывающий
обязан увеличить ``rev``, чтобы MK не переиспользовался.
"""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass
from typing import Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .errors import (
    EnvelopeBindingError,
    EnvelopeDecryptError,
    EnvelopeFormatError,
    UnsupportedSuite,
    UnsupportedVersion,
)
from .tlv import canon_tlv

MAGIC = b"GRC2"
VERSION = 2
AAD_VERSION = 2

SUITE_AES_256_GCM = 0x0001
#: Диапазон экспериментальных suite_id (зарезервирован, в базовом формате запрещён).
EXPERIMENTAL_SUITE_MIN = 0x8000
EXPERIMENTAL_SUITE_MAX = 0x8FFF

KEY_KIND_DEK = 0
FLAG_NONE = 0

NONCE_BYTES = 12
KEY_ID_BYTES = 8
GCM_TAG_BYTES = 16

_MAX_EPOCH = 0xFFFFFFFF
_MAX_REV = 0xFFFFFFFFFFFFFFFF
_FIXED_HEADER_BYTES = 42

_TEXT_PREFIX = "g2:"

# Теги канонического AAD (фиксированы и версионируются вместе с AAD_VERSION).
_AAD_TAG_VERSION = 1
_AAD_TAG_SUITE = 2
_AAD_TAG_FLAGS = 3
_AAD_TAG_KEY_KIND = 4
_AAD_TAG_KEY_ID = 5
_AAD_TAG_EPOCH = 6
_AAD_TAG_REV = 7
_AAD_TAG_NONCE = 8
_AAD_TAG_STORE_TYPE = 9
_AAD_TAG_USER_ID = 10
_AAD_TAG_SCOPE_ID = 11
_AAD_TAG_RECORD_ID = 12
_AAD_TAG_FIELD = 13

# Теги HKDF info для одноразового ключа записи.
_MK_TAG_USER_ID = 1
_MK_TAG_STORE_TYPE = 2
_MK_TAG_SCOPE_ID = 3
_MK_TAG_RECORD_ID = 4
_MK_TAG_FIELD = 5
_MK_TAG_EPOCH = 6
_MK_TAG_REV = 7

_KEY_ID_INFO = b"grid:keyid:v2"
_RECORD_INFO_PREFIX = b"grid:record-v2"


class StoreType:
    """Числовые типы хранилищ, разделяющие домены конвертов (1..255)."""

    GRC = 1
    CATALOG = 2
    TRACE_STEPS = 3
    TIMELINE = 4
    SEARCH = 5
    SESSIONS = 6
    MEMORY = 7
    UPLOADS = 8
    CHECKPOINTS = 9
    SHARES = 10
    OTHER = 255


@dataclass(frozen=True)
class Header:
    """Разобранный заголовок GRC2 (все поля входят в AAD)."""

    version: int
    suite_id: int
    flags: int
    key_kind: int
    key_id: bytes
    epoch: int
    rev: int
    nonce: bytes
    store_type: int
    user_id: str
    scope_id: str
    record_id: Optional[str]
    field: Optional[str]


def _encode_str(value: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError("string field must be non-empty")
    raw = value.encode("utf-8")
    if len(raw) > 0xFFFF:
        raise ValueError("string field is too long")
    return len(raw).to_bytes(2, "big") + raw


def _encode_nullable(value: Optional[str]) -> bytes:
    if value is None:
        return b"\x00"
    return b"\x01" + _encode_str(value)


def _read_str(data: bytes, pos: int) -> Tuple[str, int]:
    if pos + 2 > len(data):
        raise EnvelopeFormatError("truncated string length")
    length = int.from_bytes(data[pos:pos + 2], "big")
    pos += 2
    if length == 0:
        raise EnvelopeFormatError("empty string field")
    if pos + length > len(data):
        raise EnvelopeFormatError("truncated string value")
    try:
        text = data[pos:pos + length].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EnvelopeFormatError("invalid utf-8 in header") from exc
    return text, pos + length


def _read_nullable(data: bytes, pos: int) -> Tuple[Optional[str], int]:
    if pos >= len(data):
        raise EnvelopeFormatError("truncated nullable marker")
    marker = data[pos]
    pos += 1
    if marker == 0:
        return None, pos
    if marker == 1:
        return _read_str(data, pos)
    raise EnvelopeFormatError("invalid nullable marker")


def _validate_seal_args(
    *,
    store_type: int,
    user_id: str,
    scope_id: str,
    record_id: Optional[str],
    field: Optional[str],
    epoch: int,
    rev: int,
) -> None:
    if not isinstance(store_type, int) or isinstance(store_type, bool) or not (1 <= store_type <= 255):
        raise ValueError("store_type must be an integer in 1..255")
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id must be a non-empty string")
    if not isinstance(scope_id, str) or not scope_id:
        raise ValueError("scope_id must be a non-empty string")
    for name, value in (("record_id", record_id), ("field", field)):
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"{name} must be None or a non-empty string")
    if not isinstance(epoch, int) or isinstance(epoch, bool) or not (1 <= epoch <= _MAX_EPOCH):
        raise ValueError("epoch must be an integer in 1..2^32-1")
    if not isinstance(rev, int) or isinstance(rev, bool) or not (0 <= rev <= _MAX_REV):
        raise ValueError("rev must be an integer in 0..2^64-1")


def serialize_header(header: Header) -> bytes:
    """Сериализовать заголовок строго по формату GRC2."""
    if header.version != VERSION:
        raise UnsupportedVersion(f"unsupported version {header.version}")
    if header.suite_id != SUITE_AES_256_GCM:
        raise UnsupportedSuite(f"unsupported suite {header.suite_id:#06x}")
    if header.flags != FLAG_NONE:
        raise EnvelopeFormatError("unknown flags")
    if header.key_kind != KEY_KIND_DEK:
        raise EnvelopeFormatError("unknown key kind")
    if len(header.key_id) != KEY_ID_BYTES:
        raise EnvelopeFormatError("key_id must be 8 bytes")
    if not (1 <= header.epoch <= _MAX_EPOCH):
        raise EnvelopeFormatError("epoch out of range")
    if not (0 <= header.rev <= _MAX_REV):
        raise EnvelopeFormatError("rev out of range")
    if len(header.nonce) != NONCE_BYTES:
        raise EnvelopeFormatError("nonce must be 12 bytes")
    if not (1 <= header.store_type <= 255):
        raise EnvelopeFormatError("store_type out of range")
    return (
        MAGIC
        + bytes([header.version])
        + header.suite_id.to_bytes(2, "big")
        + bytes([header.flags, header.key_kind])
        + header.key_id
        + header.epoch.to_bytes(4, "big")
        + header.rev.to_bytes(8, "big")
        + header.nonce
        + bytes([header.store_type])
        + _encode_str(header.user_id)
        + _encode_str(header.scope_id)
        + _encode_nullable(header.record_id)
        + _encode_nullable(header.field)
    )


def parse_header(data: bytes) -> Tuple[Header, bytes]:
    """Строго разобрать конверт GRC2 на заголовок и шифртекст.

    Отклоняет неверный magic/version/suite/flags/key_kind, обрезанные поля,
    пустые обязательные строки и слишком короткий шифртекст.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("envelope must be bytes")
    raw = bytes(data)
    if len(raw) < _FIXED_HEADER_BYTES:
        raise EnvelopeFormatError("envelope is too short")
    if raw[:4] != MAGIC:
        raise EnvelopeFormatError("bad magic")
    pos = 4
    version = raw[pos]
    pos += 1
    if version != VERSION:
        raise UnsupportedVersion(f"unsupported version {version}")
    suite_id = int.from_bytes(raw[pos:pos + 2], "big")
    pos += 2
    if suite_id != SUITE_AES_256_GCM:
        raise UnsupportedSuite(f"unsupported suite {suite_id:#06x}")
    flags = raw[pos]
    pos += 1
    if flags != FLAG_NONE:
        raise EnvelopeFormatError("unknown flags")
    key_kind = raw[pos]
    pos += 1
    if key_kind != KEY_KIND_DEK:
        raise EnvelopeFormatError("unknown key kind")
    key_id = raw[pos:pos + KEY_ID_BYTES]
    pos += KEY_ID_BYTES
    epoch = int.from_bytes(raw[pos:pos + 4], "big")
    pos += 4
    if epoch == 0:
        raise EnvelopeFormatError("epoch must be >= 1")
    rev = int.from_bytes(raw[pos:pos + 8], "big")
    pos += 8
    nonce = raw[pos:pos + NONCE_BYTES]
    pos += NONCE_BYTES
    store_type = raw[pos]
    pos += 1
    if store_type == 0:
        raise EnvelopeFormatError("unknown store type")
    user_id, pos = _read_str(raw, pos)
    scope_id, pos = _read_str(raw, pos)
    record_id, pos = _read_nullable(raw, pos)
    field, pos = _read_nullable(raw, pos)
    ciphertext = raw[pos:]
    if len(ciphertext) < GCM_TAG_BYTES:
        raise EnvelopeFormatError("ciphertext is too short")
    header = Header(
        version=version,
        suite_id=suite_id,
        flags=flags,
        key_kind=key_kind,
        key_id=key_id,
        epoch=epoch,
        rev=rev,
        nonce=nonce,
        store_type=store_type,
        user_id=user_id,
        scope_id=scope_id,
        record_id=record_id,
        field=field,
    )
    return header, ciphertext


def canon_aad(header: Header) -> bytes:
    """Канонический AAD из всех полей заголовка (включая aad_version)."""
    return canon_tlv(
        {
            _AAD_TAG_VERSION: bytes([AAD_VERSION]),
            _AAD_TAG_SUITE: header.suite_id.to_bytes(2, "big"),
            _AAD_TAG_FLAGS: bytes([header.flags]),
            _AAD_TAG_KEY_KIND: bytes([header.key_kind]),
            _AAD_TAG_KEY_ID: header.key_id,
            _AAD_TAG_EPOCH: header.epoch.to_bytes(4, "big"),
            _AAD_TAG_REV: header.rev.to_bytes(8, "big"),
            _AAD_TAG_NONCE: header.nonce,
            _AAD_TAG_STORE_TYPE: bytes([header.store_type]),
            _AAD_TAG_USER_ID: header.user_id.encode("utf-8"),
            _AAD_TAG_SCOPE_ID: header.scope_id.encode("utf-8"),
            _AAD_TAG_RECORD_ID: _encode_nullable(header.record_id),
            _AAD_TAG_FIELD: _encode_nullable(header.field),
        }
    )


def derive_key_id(dek: bytes) -> bytes:
    """8-байтный key_id из DEK (HKDF-label, не голый sha256)."""
    if not isinstance(dek, (bytes, bytearray, memoryview)) or len(dek) != 32:
        raise ValueError("DEK must be 32 bytes")
    return HKDF(algorithm=hashes.SHA256(), length=KEY_ID_BYTES, salt=None, info=_KEY_ID_INFO).derive(bytes(dek))


def derive_record_key(
    dek: bytes,
    *,
    user_id: str,
    store_type: int,
    scope_id: str,
    epoch: int,
    rev: int,
    record_id: Optional[str],
    field: Optional[str],
) -> bytes:
    """Одноразовый ключ записи MK из DEK и полного контекста."""
    if not isinstance(dek, (bytes, bytearray, memoryview)) or len(dek) != 32:
        raise ValueError("DEK must be 32 bytes")
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id must be a non-empty string")
    if not isinstance(scope_id, str) or not scope_id:
        raise ValueError("scope_id must be a non-empty string")
    if not isinstance(store_type, int) or not (1 <= store_type <= 255):
        raise ValueError("store_type out of range")
    if not isinstance(epoch, int) or not (1 <= epoch <= _MAX_EPOCH):
        raise ValueError("epoch out of range")
    if not isinstance(rev, int) or not (0 <= rev <= _MAX_REV):
        raise ValueError("rev out of range")
    info = _RECORD_INFO_PREFIX + canon_tlv(
        {
            _MK_TAG_USER_ID: user_id.encode("utf-8"),
            _MK_TAG_STORE_TYPE: bytes([store_type]),
            _MK_TAG_SCOPE_ID: scope_id.encode("utf-8"),
            _MK_TAG_RECORD_ID: _encode_nullable(record_id),
            _MK_TAG_FIELD: _encode_nullable(field),
            _MK_TAG_EPOCH: epoch.to_bytes(4, "big"),
            _MK_TAG_REV: rev.to_bytes(8, "big"),
        }
    )
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=scope_id.encode("utf-8"),
        info=info,
    ).derive(bytes(dek))


def verify_binding(
    header: Header,
    *,
    store_type: int,
    user_id: str,
    scope_id: str,
    record_id: Optional[str],
    field: Optional[str],
) -> None:
    """Сверить поля заголовка с ожидаемым контекстом места чтения."""
    if (
        header.store_type != store_type
        or header.user_id != user_id
        or header.scope_id != scope_id
        or header.record_id != record_id
        or header.field != field
    ):
        raise EnvelopeBindingError("envelope is bound to a different context")


def seal_envelope(
    dek: bytes,
    *,
    store_type: int,
    user_id: str,
    scope_id: str,
    record_id: Optional[str],
    field: Optional[str],
    epoch: int,
    rev: int,
    plaintext: bytes,
    nonce: Optional[bytes] = None,
) -> bytes:
    """Зашифровать запись в конверт GRC2.

    ``nonce`` предназначен только для тест-векторов; в обычной работе его
    подбирает CSPRNG (12 случайных байт под одноразовым MK).
    """
    if not isinstance(plaintext, (bytes, bytearray, memoryview)):
        raise TypeError("plaintext must be bytes")
    _validate_seal_args(
        store_type=store_type,
        user_id=user_id,
        scope_id=scope_id,
        record_id=record_id,
        field=field,
        epoch=epoch,
        rev=rev,
    )
    if nonce is None:
        nonce_bytes = os.urandom(NONCE_BYTES)
    else:
        if not isinstance(nonce, (bytes, bytearray, memoryview)) or len(nonce) != NONCE_BYTES:
            raise ValueError("nonce must be 12 bytes")
        nonce_bytes = bytes(nonce)
    key_id = derive_key_id(dek)
    header = Header(
        version=VERSION,
        suite_id=SUITE_AES_256_GCM,
        flags=FLAG_NONE,
        key_kind=KEY_KIND_DEK,
        key_id=key_id,
        epoch=epoch,
        rev=rev,
        nonce=nonce_bytes,
        store_type=store_type,
        user_id=user_id,
        scope_id=scope_id,
        record_id=record_id,
        field=field,
    )
    mk = derive_record_key(
        dek,
        user_id=user_id,
        store_type=store_type,
        scope_id=scope_id,
        epoch=epoch,
        rev=rev,
        record_id=record_id,
        field=field,
    )
    ciphertext = AESGCM(mk).encrypt(nonce_bytes, bytes(plaintext), canon_aad(header))
    return serialize_header(header) + ciphertext


def open_envelope(
    dek: bytes,
    blob: bytes,
    *,
    store_type: int,
    user_id: str,
    scope_id: str,
    record_id: Optional[str],
    field: Optional[str],
) -> bytes:
    """Разобрать и открыть конверт GRC2, проверив привязку и AEAD."""
    header, ciphertext = parse_header(blob)
    verify_binding(
        header,
        store_type=store_type,
        user_id=user_id,
        scope_id=scope_id,
        record_id=record_id,
        field=field,
    )
    if derive_key_id(dek) != header.key_id:
        raise EnvelopeDecryptError("key does not match envelope key_id")
    mk = derive_record_key(
        dek,
        user_id=header.user_id,
        store_type=header.store_type,
        scope_id=header.scope_id,
        epoch=header.epoch,
        rev=header.rev,
        record_id=header.record_id,
        field=header.field,
    )
    try:
        return AESGCM(mk).decrypt(header.nonce, ciphertext, canon_aad(header))
    except InvalidTag as exc:
        raise EnvelopeDecryptError("envelope authentication failed") from exc


def encode_text(blob: bytes) -> str:
    """Текстовый слой конверта: ``g2:`` + base64url."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise TypeError("envelope must be bytes")
    return _TEXT_PREFIX + base64.urlsafe_b64encode(bytes(blob)).decode("ascii")


def decode_text(text: str) -> bytes:
    """Обратное преобразование текстового слоя ``g2:``."""
    if not isinstance(text, str) or not text.startswith(_TEXT_PREFIX):
        raise EnvelopeFormatError("text envelope must start with 'g2:'")
    payload = text[len(_TEXT_PREFIX):]
    if not payload:
        raise EnvelopeFormatError("empty text envelope")
    try:
        return base64.b64decode(payload.encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        raise EnvelopeFormatError("invalid base64url in text envelope") from exc
