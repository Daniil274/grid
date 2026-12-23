"""Строгий конверт GRC2: векторы, привязка, подмена, неизвестные поля, nonce."""

import os

import pytest

from core.crypto import (
    EnvelopeBindingError,
    EnvelopeDecryptError,
    EnvelopeFormatError,
    SUITE_AES_256_GCM,
    StoreType,
    UnsupportedSuite,
    UnsupportedVersion,
    canon_aad,
    decode_text,
    derive_key_id,
    derive_record_key,
    encode_text,
    open_envelope,
    parse_header,
    seal_envelope,
)

DEK = bytes(range(32))
NONCE = bytes(range(12))
CTX = dict(
    store_type=StoreType.GRC,
    user_id="u1",
    scope_id="chat-1",
    record_id="msg-1",
    field="body",
)


def seal_fixed(**overrides):
    params = dict(CTX, epoch=1, rev=1, plaintext=b"hello", nonce=NONCE)
    params.update(overrides)
    return seal_envelope(DEK, **params)


def test_golden_vectors_key_id_aad_and_envelope():
    assert derive_key_id(DEK).hex() == "e34c87516e7f9a48"
    blob = seal_fixed()
    header, ciphertext = parse_header(blob)
    assert len(ciphertext) == len(b"hello") + 16
    assert canon_aad(header).hex() == (
        "010000000102020000000200010300000001000400000001000500000008e34c87516e7f9a48"
        "06000000040000000107000000080000000000000001080000000c000102030405060708090a0b"
        "0900000001010a0000000275310b00000006636861742d310c000000080100056d73672d310d"
        "00000007010004626f6479"
    )
    assert blob.hex() == (
        "475243320200010000e34c87516e7f9a48000000010000000000000001000102030405060708090a0b"
        "01000275310006636861742d310100056d73672d31010004626f6479"
        "f5c68c1408575c4279bedbc8457f6f900c999ae127"
    )
    assert open_envelope(DEK, blob, **CTX) == b"hello"


def test_roundtrip_with_nullable_fields_and_text_layer():
    blob = seal_fixed(record_id=None, field=None, plaintext=b"payload")
    assert open_envelope(DEK, blob, **dict(CTX, record_id=None, field=None)) == b"payload"
    text = encode_text(blob)
    assert text.startswith("g2:")
    assert decode_text(text) == blob
    with pytest.raises(EnvelopeFormatError):
        decode_text("g1:AAAA")
    with pytest.raises(EnvelopeFormatError):
        decode_text("g2:!!!")


@pytest.mark.parametrize(
    "override",
    [
        {"user_id": "u2"},
        {"scope_id": "chat-2"},
        {"record_id": "msg-2"},
        {"record_id": None},
        {"field": "title"},
        {"field": None},
        {"store_type": StoreType.CATALOG},
    ],
)
def test_wrong_context_is_rejected(override):
    blob = seal_fixed()
    with pytest.raises(EnvelopeBindingError):
        open_envelope(DEK, blob, **dict(CTX, **override))


def test_wrong_key_is_rejected():
    blob = seal_fixed()
    wrong_dek = os.urandom(32)
    with pytest.raises(EnvelopeDecryptError):
        open_envelope(wrong_dek, blob, **CTX)


def test_tampered_ciphertext_is_rejected():
    blob = bytearray(seal_fixed())
    blob[-1] ^= 0x01
    with pytest.raises(EnvelopeDecryptError):
        open_envelope(DEK, bytes(blob), **CTX)


def test_tampered_header_fields_are_rejected():
    blob = seal_fixed()
    # rev в заголовке -> другой MK/AAD -> провал AEAD
    tampered = bytearray(blob)
    tampered[21:29] = (2).to_bytes(8, "big")
    with pytest.raises(EnvelopeDecryptError):
        open_envelope(DEK, bytes(tampered), **CTX)
    # epoch
    tampered = bytearray(blob)
    tampered[17:21] = (2).to_bytes(4, "big")
    with pytest.raises(EnvelopeDecryptError):
        open_envelope(DEK, bytes(tampered), **CTX)
    # nonce
    tampered = bytearray(blob)
    tampered[29] ^= 0x01
    with pytest.raises(EnvelopeDecryptError):
        open_envelope(DEK, bytes(tampered), **CTX)
    # key_id
    tampered = bytearray(blob)
    tampered[9] ^= 0x01
    with pytest.raises(EnvelopeDecryptError):
        open_envelope(DEK, bytes(tampered), **CTX)
    # user_id (offset 44 — первый байт строки "u1")
    tampered = bytearray(blob)
    tampered[44] = ord("x")
    with pytest.raises(EnvelopeBindingError):
        open_envelope(DEK, bytes(tampered), **CTX)


def test_unknown_version_suite_flags_and_key_kind_are_rejected():
    blob = seal_fixed()

    bad = bytearray(blob)
    bad[4] = 3
    with pytest.raises(UnsupportedVersion):
        parse_header(bytes(bad))

    bad = bytearray(blob)
    bad[5:7] = (0x0002).to_bytes(2, "big")
    with pytest.raises(UnsupportedSuite):
        parse_header(bytes(bad))

    bad = bytearray(blob)
    bad[5:7] = (0x8001).to_bytes(2, "big")  # experimental range запрещён в базовом формате
    with pytest.raises(UnsupportedSuite):
        parse_header(bytes(bad))

    bad = bytearray(blob)
    bad[7] = 0x01  # неизвестный флаг
    with pytest.raises(EnvelopeFormatError):
        parse_header(bytes(bad))

    bad = bytearray(blob)
    bad[8] = 1  # неизвестный key_kind
    with pytest.raises(EnvelopeFormatError):
        parse_header(bytes(bad))

    bad = bytearray(blob)
    bad[41] = 0  # неизвестный store_type
    with pytest.raises(EnvelopeFormatError):
        parse_header(bytes(bad))


def test_bad_magic_and_truncation_are_rejected():
    blob = seal_fixed()
    with pytest.raises(EnvelopeFormatError):
        parse_header(b"GRC1" + blob[4:])
    with pytest.raises(EnvelopeFormatError):
        parse_header(blob[:20])
    with pytest.raises(EnvelopeFormatError):
        parse_header(blob[:-17])  # шифртекст короче тега


def test_rev_changes_derive_a_different_record_key_and_both_open():
    key1 = derive_record_key(DEK, user_id="u1", store_type=StoreType.GRC, scope_id="chat-1",
                             epoch=1, rev=1, record_id="msg-1", field="body")
    key2 = derive_record_key(DEK, user_id="u1", store_type=StoreType.GRC, scope_id="chat-1",
                             epoch=1, rev=2, record_id="msg-1", field="body")
    assert key1 != key2
    b1 = seal_fixed(rev=1, nonce=os.urandom(12))
    b2 = seal_fixed(rev=2, nonce=os.urandom(12))
    assert open_envelope(DEK, b1, **CTX) == b"hello"
    assert open_envelope(DEK, b2, **CTX) == b"hello"


def test_nonce_uniqueness_strategy_produces_distinct_nonces_and_ciphertexts():
    nonces = set()
    blobs = set()
    for _ in range(200):
        blob = seal_envelope(
            DEK,
            store_type=StoreType.GRC,
            user_id="u1",
            scope_id="chat-1",
            record_id="msg-1",
            field="body",
            epoch=1,
            rev=1,
            plaintext=b"same",
        )
        header, _ = parse_header(blob)
        assert len(header.nonce) == 12
        nonces.add(header.nonce)
        blobs.add(blob)
    assert len(nonces) == 200
    assert len(blobs) == 200


def test_seal_rejects_invalid_arguments():
    with pytest.raises(ValueError):
        seal_fixed(nonce=b"short")
    with pytest.raises(ValueError):
        seal_fixed(epoch=0)
    with pytest.raises(ValueError):
        seal_fixed(rev=-1)
    with pytest.raises(ValueError):
        seal_fixed(user_id="")
    with pytest.raises(ValueError):
        seal_fixed(scope_id="")
    with pytest.raises(ValueError):
        seal_fixed(store_type=0)
    with pytest.raises(ValueError):
        seal_fixed(field="")
    assert SUITE_AES_256_GCM == 0x0001
