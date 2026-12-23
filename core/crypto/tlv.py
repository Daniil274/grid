"""Строгая каноническая TLV-сериализация без внешних зависимостей.

Формат одного элемента:
    tag : 1 байт (1..255, 0 зарезервирован)
    len : 4 байта big-endian (беззнаковое)
    val : len байт

Канонизация (RFC-подобная детерминированная схема):
- теги уникальны и строго возрастают;
- нулевой тег запрещён;
- отсутствие поля и пустое значение различимы на уровне вызывающего кода
  (для nullable-строк используется отдельный маркер, см. envelope.py);
- парсер отклоняет усечённые значения, неупорядоченные/повторяющиеся теги
  и любые хвостовые байты.

Эта сериализация используется для AAD конверта GRC2, AAD обёртки DEK и
HKDF info — везде, где важна байтовая однозначность.
"""

from __future__ import annotations

from typing import Dict, Mapping

from .errors import TlvError

_MAX_VALUE = 0xFFFFFFFF


def canon_tlv(fields: Mapping[int, bytes]) -> bytes:
    """Канонически сериализовать отображение ``tag -> bytes``.

    Теги сортируются по возрастанию, поэтому результат не зависит от порядка
    вставки в словарь. Недопустимые теги и значения отклоняются ``ValueError``.
    """
    parts: list[bytes] = []
    for tag in sorted(fields):
        if not isinstance(tag, int) or isinstance(tag, bool) or not (1 <= tag <= 255):
            raise ValueError("TLV tag must be an integer in 1..255")
        value = fields[tag]
        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise TypeError("TLV value must be bytes")
        raw = bytes(value)
        if len(raw) > _MAX_VALUE:
            raise ValueError("TLV value is too long")
        parts.append(bytes([tag]) + len(raw).to_bytes(4, "big") + raw)
    return b"".join(parts)


def parse_tlv(data: bytes) -> Dict[int, bytes]:
    """Строго разобрать канонический TLV; при малейшем нарушении — ``TlvError``."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("TLV input must be bytes")
    raw = bytes(data)
    out: Dict[int, bytes] = {}
    pos = 0
    last_tag = 0
    size = len(raw)
    while pos < size:
        if size - pos < 5:
            raise TlvError("truncated TLV header")
        tag = raw[pos]
        pos += 1
        if tag == 0:
            raise TlvError("TLV tag 0 is reserved")
        if tag <= last_tag:
            raise TlvError("TLV tags must be strictly ascending and unique")
        length = int.from_bytes(raw[pos:pos + 4], "big")
        pos += 4
        if pos + length > size:
            raise TlvError("truncated TLV value")
        out[tag] = raw[pos:pos + length]
        pos += length
        last_tag = tag
    return out
