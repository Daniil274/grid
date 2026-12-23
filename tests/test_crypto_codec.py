"""EnvelopeCodec: сквозной seal/open, привязка, эпохи, fail-closed, reopen."""

import pytest

from core.crypto import (
    EnvelopeBindingError,
    EnvelopeDecryptError,
    EnvelopeFormatError,
    EnvKeyProvider,
    KeyDestroyed,
    KeyMissing,
    Keyring,
    KeyringError,
    RootKeyUnavailable,
    StaticKeyProvider,
    StoreType,
    EnvelopeCodec,
)

GRC = StoreType.GRC


@pytest.fixture
def provider():
    return StaticKeyProvider.generate()


@pytest.fixture
def keyring(tmp_path, provider):
    ring = Keyring(tmp_path / "keys.sqlite", provider)
    yield ring
    ring.close()


@pytest.fixture
def codec(keyring):
    return EnvelopeCodec(keyring, user_id="alice", scope="chat")


def seal(codec, **overrides):
    params = dict(
        store_type=GRC,
        scope_id="chat-1",
        record_id="msg-1",
        field="body",
        plaintext=b"secret text",
        rev=1,
    )
    params.update(overrides)
    return codec.seal(**params)


def open_(codec, blob, **overrides):
    params = dict(store_type=GRC, scope_id="chat-1", record_id="msg-1", field="body")
    params.update(overrides)
    return codec.open(blob, **params)


def test_roundtrip_bytes_and_text_and_header_epoch(codec):
    blob = seal(codec)
    assert b"secret text" not in blob
    assert open_(codec, blob) == b"secret text"
    header = codec.header_of(blob)
    assert header.epoch == 1 and header.rev == 1 and header.user_id == "alice"

    text = codec.seal_text(
        store_type=GRC, scope_id="chat-1", record_id=None, field="title",
        plaintext="Заголовок".encode(), rev=2,
    )
    assert text.startswith("g2:")
    assert codec.open_text(
        text, store_type=GRC, scope_id="chat-1", record_id=None, field="title"
    ).decode() == "Заголовок"


def test_wrong_user_chat_record_field_and_store_are_rejected(keyring, codec):
    blob = seal(codec)
    bob = EnvelopeCodec(keyring, user_id="bob", scope="chat")
    with pytest.raises(EnvelopeBindingError):
        open_(bob, blob)
    with pytest.raises(EnvelopeBindingError):
        open_(codec, blob, scope_id="chat-2")
    with pytest.raises(EnvelopeBindingError):
        open_(codec, blob, record_id="msg-2")
    with pytest.raises(EnvelopeBindingError):
        open_(codec, blob, field="title")
    with pytest.raises(EnvelopeBindingError):
        open_(codec, blob, store_type=StoreType.CATALOG)
    # Другая область ключей (scope='store') при том же user_id/scope_id.
    store_codec = EnvelopeCodec(keyring, user_id="alice", scope="store")
    with pytest.raises(EnvelopeBindingError):
        open_(store_codec, blob)


def test_tamper_and_unknown_format_are_rejected(codec):
    blob = seal(codec)
    tampered = bytearray(blob)
    tampered[-1] ^= 0x01
    with pytest.raises(EnvelopeDecryptError):
        open_(codec, bytes(tampered))

    bad_version = bytearray(blob)
    bad_version[4] = 9
    with pytest.raises(EnvelopeFormatError):
        open_(codec, bytes(bad_version))

    bad_suite = bytearray(blob)
    bad_suite[5:7] = b"\x00\x02"
    with pytest.raises(EnvelopeFormatError):
        open_(codec, bytes(bad_suite))

    bad_flags = bytearray(blob)
    bad_flags[7] = 1
    with pytest.raises(EnvelopeFormatError):
        open_(codec, bytes(bad_flags))

    bad_rev = bytearray(blob)
    bad_rev[21:29] = (2).to_bytes(8, "big")
    with pytest.raises(EnvelopeDecryptError):
        open_(codec, bytes(bad_rev))


def test_key_missing_when_envelope_key_is_not_in_keyring(tmp_path, provider, codec):
    blob = seal(codec)
    other = Keyring(tmp_path / "other.sqlite", provider)
    try:
        other_codec = EnvelopeCodec(other, user_id="alice", scope="chat")
        with pytest.raises(KeyMissing):
            open_(other_codec, blob)
    finally:
        other.close()


def test_epoch_binding_and_rotation_keep_old_records_readable(keyring, codec):
    old_blob = seal(codec, rev=1)
    assert codec.header_of(old_blob).epoch == 1

    rotated = keyring.rotate("alice", "chat", "chat-1")
    assert rotated.epoch == 2
    # Старая запись читается retired-ключом.
    assert open_(codec, old_blob) == b"secret text"
    # Новые записи идут под новой эпохой.
    new_blob = seal(codec, rev=1)
    assert codec.header_of(new_blob).epoch == 2
    assert open_(codec, new_blob) == b"secret text"
    # Явная запись под retired-эпохой запрещена.
    with pytest.raises(KeyringError):
        seal(codec, rev=2, epoch=1)
    # Подмена epoch в заголовке старого конверта -> отказ.
    tampered = bytearray(old_blob)
    tampered[17:21] = (2).to_bytes(4, "big")
    with pytest.raises((EnvelopeDecryptError, EnvelopeBindingError)):
        open_(codec, bytes(tampered))


def test_reopen_keyring_and_codec_still_opens(tmp_path, provider, keyring, codec):
    blob = seal(codec, plaintext=b"persisted")
    keyring.close()

    reopened = Keyring(tmp_path / "keys.sqlite", provider)
    try:
        reopened_codec = EnvelopeCodec(reopened, user_id="alice", scope="chat")
        assert open_(reopened_codec, blob) == b"persisted"
        # И новые записи используют тот же активный ключ.
        blob2 = seal(reopened_codec, plaintext=b"again", rev=2)
        assert open_(reopened_codec, blob2) == b"again"
        assert reopened_codec.header_of(blob2).key_id == reopened_codec.header_of(blob).key_id
    finally:
        reopened.close()


def test_fail_closed_without_root(tmp_path, provider, keyring, codec):
    blob = seal(codec)
    keyring.close()

    locked = Keyring(tmp_path / "keys.sqlite", EnvKeyProvider({}))
    try:
        locked_codec = EnvelopeCodec(locked, user_id="alice", scope="chat")
        # Чтение существующего конверта без ROOT — отказ, не plaintext.
        with pytest.raises(RootKeyUnavailable):
            open_(locked_codec, blob)
        # Запись в новую область без ROOT — отказ.
        with pytest.raises(RootKeyUnavailable):
            seal(locked_codec, scope_id="chat-new")
    finally:
        locked.close()


def test_destroyed_chat_cannot_be_opened_or_written(keyring, codec):
    blob = seal(codec)
    keyring.destroy("alice", "chat", "chat-1")
    with pytest.raises(KeyDestroyed):
        open_(codec, blob)
    with pytest.raises(KeyDestroyed):
        seal(codec, rev=2)


def test_two_users_same_chat_id_use_independent_keys(keyring):
    alice = EnvelopeCodec(keyring, user_id="alice", scope="chat")
    bob = EnvelopeCodec(keyring, user_id="bob", scope="chat")
    a_blob = seal(alice, plaintext=b"alice")
    b_blob = seal(bob, plaintext=b"bob")
    assert alice.header_of(a_blob).key_id != bob.header_of(b_blob).key_id
    assert open_(alice, a_blob) == b"alice"
    assert open_(bob, b_blob) == b"bob"
    with pytest.raises(EnvelopeBindingError):
        open_(bob, a_blob)


def test_codec_validates_constructor_and_arguments(keyring, codec):
    with pytest.raises(ValueError):
        EnvelopeCodec(keyring, user_id="", scope="chat")
    with pytest.raises(ValueError):
        EnvelopeCodec(keyring, user_id="alice", scope="nope")
    with pytest.raises(TypeError):
        seal(codec, plaintext="str")  # только bytes
    with pytest.raises(ValueError):
        seal(codec, rev=-1)
