"""Каноническая TLV-сериализация: векторы и строгий разбор."""

import pytest

from core.crypto.tlv import canon_tlv, parse_tlv
from core.crypto.errors import TlvError


def test_canon_tlv_golden_vector_and_order_independence():
    expected = bytes.fromhex("01000000014102000000024243")
    assert canon_tlv({1: b"A", 2: b"BC"}) == expected
    assert canon_tlv({2: b"BC", 1: b"A"}) == expected  # порядок вставки не важен
    assert parse_tlv(expected) == {1: b"A", 2: b"BC"}


def test_canon_tlv_empty_and_single():
    assert canon_tlv({}) == b""
    assert parse_tlv(b"") == {}
    assert canon_tlv({255: b""}) == bytes.fromhex("ff00000000")
    assert parse_tlv(bytes.fromhex("ff00000000")) == {255: b""}


def test_canon_tlv_rejects_bad_tags_and_values():
    with pytest.raises(ValueError):
        canon_tlv({0: b"x"})
    with pytest.raises(ValueError):
        canon_tlv({256: b"x"})
    with pytest.raises(ValueError):
        canon_tlv({True: b"x"})  # bool не тег
    with pytest.raises(TypeError):
        canon_tlv({1: "text"})  # только bytes


def test_parse_tlv_is_strict():
    with pytest.raises(TlvError):
        parse_tlv(b"\x01\x00\x00")  # усечённый заголовок
    with pytest.raises(TlvError):
        parse_tlv(bytes.fromhex("0100000002 41".replace(" ", "")))  # усечённое значение
    # теги должны строго возрастать
    out_of_order = bytes.fromhex("020000000142010000000141")
    with pytest.raises(TlvError):
        parse_tlv(out_of_order)
    # дубликат тега
    duplicate = bytes.fromhex("010000000141010000000141")
    with pytest.raises(TlvError):
        parse_tlv(duplicate)
    # нулевой тег запрещён
    with pytest.raises(TlvError):
        parse_tlv(bytes.fromhex("0000000000"))
