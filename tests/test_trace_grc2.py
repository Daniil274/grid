"""TraceStepStore: opt-in GRC2, привязка, legacy-чтение и WAL без plaintext."""

from __future__ import annotations

import pytest

from core.crypto import (
    EnvelopeCodec,
    Keyring,
    StaticKeyProvider,
    StoreType,
    decode_text,
    parse_header,
)
from web_chat.trace import LAZY_FIELD_BYTES
from web_chat.trace_store import TraceStepStore


def _codec(keyring, user_id="alice", scope="chat"):
    return EnvelopeCodec(keyring, user_id=user_id, scope=scope)


@pytest.fixture
def keyring(tmp_path):
    ring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    yield ring
    ring.close()


def _heavy_step(marker: str, step_id: str = "s1") -> dict:
    return {
        "id": step_id,
        "kind": "tool",
        "title": "read",
        "status": "done",
        "body": marker + ":" + ("x" * (LAZY_FIELD_BYTES * 2)),
    }


def _raw_bytes(path) -> bytes:
    data = b""
    for suffix in ("", "-wal"):
        candidate = path.with_name(path.name + suffix)
        if candidate.exists():
            data += candidate.read_bytes()
    return data


def test_encrypted_step_is_bound_and_absent_from_db_and_wal(tmp_path, keyring):
    marker = "TRACE-SECRET-MARKER-9f3a"
    path = tmp_path / "trace_steps.sqlite"
    store = TraceStepStore(path, codec=_codec(keyring))
    try:
        light = store.put_steps("chat-1", "msg-1", [_heavy_step(marker)])
        assert light[0]["lazy"] is True
        assert store.get_step("chat-1", "msg-1", "s1")["body"].startswith(marker)
    finally:
        store.close()

    raw = _raw_bytes(path)
    assert marker.encode() not in raw
    assert b"GRC2" in raw
    # Заголовок конверта привязан к store/user/context/record/field/rev.
    import sqlite3

    conn = sqlite3.connect(path)
    blob = conn.execute("SELECT payload FROM step_payloads").fetchone()[0]
    conn.close()
    header = parse_header(blob)[0]
    assert header.store_type == StoreType.TRACE_STEPS
    assert header.user_id == "alice"
    assert header.scope_id == "chat-1"
    assert header.record_id == "msg-1:s1"
    assert header.field == "payload"
    assert header.rev == 1


def test_legacy_plaintext_rows_are_readable_with_codec_and_new_rows_encrypted(
    tmp_path, keyring
):
    path = tmp_path / "trace_steps.sqlite"
    legacy_marker = "LEGACY-TRACE-MARKER"
    plain = TraceStepStore(path)
    try:
        plain.put_steps("chat-1", "msg-1", [_heavy_step(legacy_marker, "old")])
    finally:
        plain.close()

    encrypted_marker = "NEW-TRACE-SECRET-MARKER"
    store = TraceStepStore(path, codec=_codec(keyring))
    try:
        # Legacy-строка читается даже при включённом codec.
        assert store.get_step("chat-1", "msg-1", "old")["body"].startswith(legacy_marker)
        store.put_steps("chat-1", "msg-1", [_heavy_step(encrypted_marker, "new")])
        steps = store.get_message_steps("chat-1", "msg-1")
        assert steps["old"]["body"].startswith(legacy_marker)
        assert steps["new"]["body"].startswith(encrypted_marker)
    finally:
        store.close()
    assert encrypted_marker.encode() not in _raw_bytes(path)


def test_without_codec_encrypted_rows_are_not_readable(tmp_path, keyring):
    path = tmp_path / "trace_steps.sqlite"
    marker = "NO-CODEC-MARKER"
    writer = TraceStepStore(path, codec=_codec(keyring))
    try:
        writer.put_steps("chat-1", "msg-1", [_heavy_step(marker)])
    finally:
        writer.close()

    reader = TraceStepStore(path)
    try:
        assert reader.get_step("chat-1", "msg-1", "s1") is None
        assert reader.get_message_steps("chat-1", "msg-1") == {}
    finally:
        reader.close()


def test_wrong_user_or_context_codec_cannot_open(tmp_path, keyring):
    path = tmp_path / "trace_steps.sqlite"
    writer = TraceStepStore(path, codec=_codec(keyring, "alice"))
    try:
        writer.put_steps("chat-1", "msg-1", [_heavy_step("BINDING-MARKER")])
    finally:
        writer.close()

    bob = TraceStepStore(path, codec=_codec(keyring, "bob"))
    try:
        assert bob.get_step("chat-1", "msg-1", "s1") is None
    finally:
        bob.close()


def test_rewrite_increments_rev(tmp_path, keyring):
    path = tmp_path / "trace_steps.sqlite"
    store = TraceStepStore(path, codec=_codec(keyring))
    try:
        step = _heavy_step("REV-MARKER")
        store.put_steps("chat-1", "msg-1", [step])
        store.put_steps("chat-1", "msg-1", [step])
        assert store.get_step("chat-1", "msg-1", "s1")["body"] == step["body"]
        import sqlite3

        conn = sqlite3.connect(path)
        blob, rev = conn.execute("SELECT payload, rev FROM step_payloads").fetchone()
        conn.close()
        assert rev == 2 and parse_header(blob)[0].rev == 2
    finally:
        store.close()


def test_copy_context_reseals_for_target_binding(tmp_path, keyring):
    path = tmp_path / "trace_steps.sqlite"
    marker = "COPY-SECRET-MARKER"
    store = TraceStepStore(path, codec=_codec(keyring))
    try:
        store.put_steps("root", "msg-1", [_heavy_step(marker)])
        assert store.copy_context("root", "fork", {"msg-1"}) == 1
        # Копия читается под новым контекстом, оригинал не тронут.
        assert store.get_step("fork", "msg-1", "s1")["body"].startswith(marker)
        assert store.get_step("root", "msg-1", "s1")["body"].startswith(marker)

        import sqlite3

        conn = sqlite3.connect(path)
        rows = conn.execute(
            "SELECT context_id, payload FROM step_payloads ORDER BY context_id"
        ).fetchall()
        conn.close()
        assert len(rows) == 2
        for context_id, blob in rows:
            header = parse_header(blob)[0]
            assert header.scope_id == context_id
            assert header.record_id == "msg-1:s1"
            assert header.user_id == "alice"
    finally:
        store.close()
    assert marker.encode() not in _raw_bytes(path)
