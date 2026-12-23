"""GRC2 в conversation store: запись/чтение, downgrade, миграция и crash-resume."""

import json

import pytest
from cryptography.fernet import Fernet

import core.conversation_store as cs
from core.conversation_store import (
    ConversationCodec,
    ConversationStore,
    DowngradeError,
    KeyMissing,
    MigrationReport,
    StoreError,
    migrate_legacy,
    pack,
    pack_grc2,
    unpack,
    unpack_grc2,
)
from core.crypto import (
    EnvelopeCodec,
    Keyring,
    StaticKeyProvider,
    StoreType,
    parse_header,
)


@pytest.fixture
def keyring(tmp_path):
    ring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    yield ring
    ring.close()


@pytest.fixture
def envelope_codec(keyring):
    return EnvelopeCodec(keyring, user_id="alice", scope="chat")


def legacy_codec():
    return ConversationCodec.from_secrets(Fernet.generate_key().decode())


def put_and_flush(store, context_id, text):
    store.put(context_id, text)
    assert store.flush(durable=True)


def test_grc2_written_when_envelope_codec_injected(tmp_path, envelope_codec):
    store = ConversationStore(tmp_path / "conversations", envelope_codec=envelope_codec)
    try:
        text = json.dumps({"messages": [{"content": "секрет"}]}, ensure_ascii=False)
        put_and_flush(store, "ctx-1", text)
        blob = store.path_of("ctx-1").read_bytes()
        assert blob[:4] == b"GRC2"
        assert text.encode("utf-8") not in blob
        assert "секрет".encode("utf-8") not in blob
        header, _ = parse_header(blob)
        assert header.store_type == StoreType.GRC
        assert header.scope_id == "ctx-1"
        assert header.user_id == "alice"
        assert header.rev == 1
        assert store.read("ctx-1") == text
        assert store.read_one("ctx-1") == text
        # Никаких временных файлов после durable-записи.
        assert not list(store.directory.glob("*.tmp"))
    finally:
        store.close()


def test_keyring_can_be_injected_directly(tmp_path, keyring):
    store = ConversationStore(
        tmp_path / "conversations", keyring=keyring, user_id="bob", scope="chat"
    )
    try:
        put_and_flush(store, "ctx-1", '{"a": 1}')
        assert store.path_of("ctx-1").read_bytes()[:4] == b"GRC2"
        assert store.read("ctx-1") == '{"a": 1}'
    finally:
        store.close()


def test_rewrite_increments_rev(tmp_path, envelope_codec):
    store = ConversationStore(tmp_path / "conversations", envelope_codec=envelope_codec)
    try:
        put_and_flush(store, "ctx-1", '{"v": 1}')
        first = parse_header(store.path_of("ctx-1").read_bytes())[0]
        put_and_flush(store, "ctx-1", '{"v": 2}')
        second = parse_header(store.path_of("ctx-1").read_bytes())[0]
        assert (first.rev, second.rev) == (1, 2)
        assert store.read("ctx-1") == '{"v": 2}'
    finally:
        store.close()


def test_grc2_store_reads_legacy_only_explicitly(tmp_path, envelope_codec):
    directory = tmp_path / "conversations"
    directory.mkdir()
    legacy = legacy_codec()
    sealed = pack('{"legacy": "sealed"}', "sealed-1", legacy)
    plain = pack('{"legacy": "plain"}', "plain-1", None)
    (directory / "sealed-1.grc").write_bytes(sealed)
    (directory / "plain-1.grc").write_bytes(plain)
    (directory / "manifest.json").write_text(json.dumps({"active_context_id": None}))

    strict = ConversationStore(directory, envelope_codec=envelope_codec)
    try:
        with pytest.raises(DowngradeError):
            strict.read("sealed-1")
        with pytest.raises(DowngradeError):
            strict.read("plain-1")
        with pytest.raises(DowngradeError):
            strict.read_one("plain-1")
        with pytest.raises(DowngradeError):
            strict.read_all()
        # Явный отказ не должен молчаливо прятать файлы в .unreadable.
        assert not list(directory.glob("*.unreadable"))
    finally:
        strict.close()

    explicit = ConversationStore(
        directory, legacy, envelope_codec=envelope_codec, legacy_read=True
    )
    try:
        assert explicit.read("sealed-1") == '{"legacy": "sealed"}'
        assert explicit.read("plain-1") == '{"legacy": "plain"}'
    finally:
        explicit.close()


def test_legacy_store_cannot_read_grc2(tmp_path, envelope_codec):
    directory = tmp_path / "conversations"
    store = ConversationStore(directory, envelope_codec=envelope_codec)
    try:
        put_and_flush(store, "ctx-1", '{"a": 1}')
    finally:
        store.close()
    legacy_store = ConversationStore(directory, legacy_codec())
    try:
        with pytest.raises(KeyMissing):
            legacy_store.read("ctx-1")
    finally:
        legacy_store.close()


def test_tampered_grc2_is_rejected_and_quarantined(tmp_path, envelope_codec):
    directory = tmp_path / "conversations"
    store = ConversationStore(directory, envelope_codec=envelope_codec)
    try:
        put_and_flush(store, "ctx-1", '{"a": 1}')
    finally:
        store.close()
    path = directory / "ctx-1.grc"
    tampered = bytearray(path.read_bytes())
    tampered[-1] ^= 0x01
    path.write_bytes(bytes(tampered))

    reader = ConversationStore(directory, envelope_codec=envelope_codec)
    try:
        with pytest.raises(StoreError):
            reader.read("ctx-1")
        assert reader.read_one("ctx-1") is None
        assert (directory / "ctx-1.grc.unreadable").exists()
    finally:
        reader.close()


def test_copied_grc2_under_other_context_does_not_open(tmp_path, envelope_codec):
    directory = tmp_path / "conversations"
    store = ConversationStore(directory, envelope_codec=envelope_codec)
    try:
        put_and_flush(store, "ctx-1", '{"a": 1}')
    finally:
        store.close()
    (directory / "ctx-2.grc").write_bytes((directory / "ctx-1.grc").read_bytes())
    reader = ConversationStore(directory, envelope_codec=envelope_codec)
    try:
        with pytest.raises(StoreError):
            reader.read("ctx-2")
    finally:
        reader.close()


def test_migration_is_atomic_idempotent_and_verifies_roundtrip(tmp_path, envelope_codec):
    directory = tmp_path / "conversations"
    directory.mkdir()
    legacy = legacy_codec()
    texts = {
        "sealed-1": json.dumps({"m": ["sealed", "секрет"]}, ensure_ascii=False),
        "plain-1": json.dumps({"m": ["plain"]}),
    }
    (directory / "sealed-1.grc").write_bytes(pack(texts["sealed-1"], "sealed-1", legacy))
    (directory / "plain-1.grc").write_bytes(pack(texts["plain-1"], "plain-1", None))
    manifest = {"active_context_id": "sealed-1"}
    (directory / "manifest.json").write_text(json.dumps(manifest))

    store = ConversationStore(directory, legacy, envelope_codec=envelope_codec)
    try:
        report = store.migrate_legacy()
        assert isinstance(report, MigrationReport)
        assert report.migrated == ("plain-1", "sealed-1")
        assert report.skipped == ()
        for context_id, text in texts.items():
            blob = (directory / f"{context_id}.grc").read_bytes()
            assert blob[:4] == b"GRC2"
            assert text.encode("utf-8") not in blob
            assert store.read(context_id) == text
            assert parse_header(blob)[0].rev == 1
        assert not list(directory.glob("*.tmp"))
        assert json.loads((directory / "manifest.json").read_text()) == manifest

        # Повторный запуск идемпотентен и ничего не переписывает.
        before = {cid: (directory / f"{cid}.grc").read_bytes() for cid in texts}
        again = store.migrate_legacy()
        assert again.migrated == ()
        assert again.skipped == ("plain-1", "sealed-1")
        after = {cid: (directory / f"{cid}.grc").read_bytes() for cid in texts}
        assert before == after
        # После миграции новая запись продолжает rev с 2.
        put_and_flush(store, "plain-1", '{"next": true}')
        assert parse_header((directory / "plain-1.grc").read_bytes())[0].rev == 2
    finally:
        store.close()


def test_migration_refuses_tampered_existing_grc2(tmp_path, envelope_codec):
    directory = tmp_path / "conversations"
    directory.mkdir()
    blob = bytearray(pack_grc2('{"a": 1}', "ctx-1", envelope_codec, rev=1))
    blob[-1] ^= 0x01
    (directory / "ctx-1.grc").write_bytes(bytes(blob))
    with pytest.raises(StoreError):
        migrate_legacy(directory, envelope_codec=envelope_codec)
    # Повреждённый GRC2 не перезаписан.
    assert (directory / "ctx-1.grc").read_bytes() == bytes(blob)


def test_migration_crash_before_replace_keeps_legacy_and_resumes(
    tmp_path, envelope_codec, monkeypatch
):
    directory = tmp_path / "conversations"
    directory.mkdir()
    legacy = legacy_codec()
    original = pack('{"a": "legacy"}', "ctx-1", legacy)
    path = directory / "ctx-1.grc"
    path.write_bytes(original)

    real_replace = cs.os.replace

    def crash_replace(src, dst):
        if str(src).endswith(".migrate.tmp"):
            raise OSError("simulated crash before replace")
        return real_replace(src, dst)

    monkeypatch.setattr(cs.os, "replace", crash_replace)
    with pytest.raises(OSError, match="simulated crash"):
        migrate_legacy(directory, envelope_codec=envelope_codec, codec=legacy)
    # Исходник цел, временный файл убран.
    assert path.read_bytes() == original
    assert not list(directory.glob("*.migrate.tmp"))

    monkeypatch.setattr(cs.os, "replace", real_replace)
    report = migrate_legacy(directory, envelope_codec=envelope_codec, codec=legacy)
    assert report.migrated == ("ctx-1",)
    assert path.read_bytes()[:4] == b"GRC2"
    assert unpack_grc2(path.read_bytes(), "ctx-1", envelope_codec) == '{"a": "legacy"}'


def test_migration_failed_verification_does_not_replace_legacy(
    tmp_path, envelope_codec, monkeypatch
):
    directory = tmp_path / "conversations"
    directory.mkdir()
    original = pack('{"a": "legacy"}', "ctx-1", None)
    path = directory / "ctx-1.grc"
    path.write_bytes(original)

    def write_corrupt(tmp, data):
        tmp.write_bytes(b"GRC2\x02corrupt")

    monkeypatch.setattr(cs, "_write_durable", write_corrupt)
    with pytest.raises(StoreError):
        migrate_legacy(directory, envelope_codec=envelope_codec)
    # verify-before-delete: старый файл не тронут, tmp убран.
    assert path.read_bytes() == original
    assert not list(directory.glob("*.migrate.tmp"))


def test_migration_crash_after_replace_is_resumable(tmp_path, envelope_codec, monkeypatch):
    directory = tmp_path / "conversations"
    directory.mkdir()
    legacy = legacy_codec()
    path = directory / "ctx-1.grc"
    path.write_bytes(pack('{"a": "legacy"}', "ctx-1", legacy))

    def crash_fsync(path_arg):
        raise RuntimeError("simulated crash after replace")

    monkeypatch.setattr(cs, "_fsync_directory", crash_fsync)
    with pytest.raises(RuntimeError, match="simulated crash"):
        migrate_legacy(directory, envelope_codec=envelope_codec, codec=legacy)
    # Замена уже состоялась (атомарно), файл — валидный GRC2.
    assert path.read_bytes()[:4] == b"GRC2"
    assert unpack_grc2(path.read_bytes(), "ctx-1", envelope_codec) == '{"a": "legacy"}'

    # Повторный запуск после "рестарта" видит готовый GRC2 и пропускает его.
    report = migrate_legacy(directory, envelope_codec=envelope_codec, codec=legacy)
    assert report.migrated == ()
    assert report.skipped == ("ctx-1",)


def test_migration_cleans_stale_temp_files(tmp_path, envelope_codec):
    directory = tmp_path / "conversations"
    directory.mkdir()
    (directory / "ctx-1.grc").write_bytes(pack('{"a": 1}', "ctx-1", None))
    stale = directory / "ctx-1.grc.migrate.tmp"
    stale.write_bytes(b"half-written")

    report = migrate_legacy(directory, envelope_codec=envelope_codec)
    assert report.removed_temp == ("ctx-1",)
    assert report.migrated == ("ctx-1",)
    assert not stale.exists()


def test_downgrade_after_migration_is_rejected(tmp_path, envelope_codec):
    directory = tmp_path / "conversations"
    directory.mkdir()
    legacy = legacy_codec()
    (directory / "ctx-1.grc").write_bytes(pack('{"a": "legacy"}', "ctx-1", legacy))
    (directory / "manifest.json").write_text(json.dumps({"active_context_id": None}))

    store = ConversationStore(directory, legacy, envelope_codec=envelope_codec)
    try:
        store.migrate_legacy()
        assert store.read("ctx-1") == '{"a": "legacy"}'
    finally:
        store.close()

    # Кто-то подменил мигрированный файл обратно на legacy plaintext/GRC1.
    path = directory / "ctx-1.grc"
    path.write_bytes(pack('{"a": "downgraded"}', "ctx-1", None))
    strict = ConversationStore(directory, legacy, envelope_codec=envelope_codec)
    try:
        with pytest.raises(DowngradeError):
            strict.read("ctx-1")
        with pytest.raises(DowngradeError):
            strict.read_all()
        assert not (directory / "ctx-1.grc.unreadable").exists()
    finally:
        strict.close()


def test_pack_unpack_grc2_direct_api(envelope_codec):
    blob = pack('{"x": "y"}', "ctx-1", None, envelope_codec=envelope_codec, rev=7)
    assert blob[:4] == b"GRC2"
    assert parse_header(blob)[0].rev == 7
    assert unpack(blob, "ctx-1", None, envelope_codec=envelope_codec) == '{"x": "y"}'
    with pytest.raises(StoreError):
        unpack(blob, "ctx-2", None, envelope_codec=envelope_codec)
