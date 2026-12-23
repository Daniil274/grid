"""ExecutionTracer: owner user/context, opt-in GRC2, legacy и WAL без plaintext."""

from __future__ import annotations

import sqlite3

import pytest

from core.crypto import (
    CryptoError,
    EnvelopeCodec,
    Keyring,
    StaticKeyProvider,
    StoreType,
    decode_text,
    parse_header,
)
from core.tracing.tracer import ExecutionTracer

STAMP = "2026-01-01T10:00:00+00:00"
TRACE_ID = "trace_" + "a" * 32
SPAN_ID = "span_" + "b" * 16


class _Exported:
    def __init__(self, data):
        self._data = data

    def export(self):
        return self._data


def _trace(metadata: str | None = None) -> dict:
    data = {
        "object": "trace",
        "id": TRACE_ID,
        "workflow_name": "a turn",
        "started_at": STAMP,
    }
    if metadata is not None:
        data["metadata"] = {"note": metadata}
    return data


def _span(marker: str, *, ended: bool = True) -> dict:
    data = {
        "object": "trace.span",
        "id": SPAN_ID,
        "trace_id": TRACE_ID,
        "parent_id": None,
        "started_at": STAMP,
        "span_data": {
            "type": "function",
            "name": "file_read",
            "input": {"filepath": marker},
            "output": marker,
        },
    }
    if ended:
        data["ended_at"] = STAMP
    return data


@pytest.fixture
def keyring(tmp_path):
    ring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    yield ring
    ring.close()


def _codec(keyring, user_id="alice", scope="chat"):
    return EnvelopeCodec(keyring, user_id=user_id, scope=scope)


def _raw_bytes(path) -> bytes:
    data = b""
    for suffix in ("", "-wal"):
        candidate = path.with_name(path.name + suffix)
        if candidate.exists():
            data += candidate.read_bytes()
    return data


def test_encrypted_timeline_keeps_owner_and_no_plaintext_in_wal(tmp_path, keyring):
    path = tmp_path / "timeline.db"
    marker = "TIMELINE-SECRET-MARKER-5e2b"
    tracer = ExecutionTracer(path, codec=_codec(keyring), user_id="alice", context_id="chat-1")
    tracer.export([_Exported(_trace(marker)), _Exported(_span(marker))])

    trace = tracer.get_trace(TRACE_ID)
    assert trace["metadata"] == '{"note": "TIMELINE-SECRET-MARKER-5e2b"}'
    assert trace["owner_user_id"] == "alice"
    assert trace["owner_context_id"] == "chat-1"
    node = trace["nodes"][0]
    assert node["owner_user_id"] == "alice"
    assert node["owner_context_id"] == "chat-1"
    assert marker in node["input_data"]
    assert node["output_data"] == marker
    assert tracer.get_node(SPAN_ID)["output_data"] == marker
    assert tracer.get_traces()[0]["metadata"] == trace["metadata"]

    raw = _raw_bytes(path)
    assert marker.encode() not in raw
    conn = sqlite3.connect(path)
    input_text = conn.execute("SELECT input_data FROM nodes WHERE id = ?", (SPAN_ID,)).fetchone()[0]
    trace_meta = conn.execute("SELECT metadata FROM traces WHERE id = ?", (TRACE_ID,)).fetchone()[0]
    conn.close()
    assert input_text.startswith("g2:") and trace_meta.startswith("g2:")
    node_header = parse_header(decode_text(input_text))[0]
    assert node_header.store_type == StoreType.TIMELINE
    assert node_header.user_id == "alice"
    assert node_header.scope_id == "chat-1"
    assert node_header.record_id == SPAN_ID
    assert node_header.field == "input_data"
    trace_header = parse_header(decode_text(trace_meta))[0]
    assert trace_header.record_id == TRACE_ID and trace_header.field == "metadata"


def test_export_with_owner_is_narrow_adapter_and_rev_increments(tmp_path, keyring):
    path = tmp_path / "timeline.db"
    marker = "ADAPTER-MARKER"
    tracer = ExecutionTracer(path, codec=_codec(keyring), user_id="alice")
    assert tracer.get_owner() == ("alice", None)

    tracer.export_with_owner([_Exported(_trace()), _Exported(_span(marker, ended=False))],
                             "alice", "chat-7")
    assert tracer.get_owner() == ("alice", None)
    node = tracer.get_node(SPAN_ID)
    assert node["owner_context_id"] == "chat-7"

    # Повторный экспорт того же span обновляет поля с новой ревизией.
    tracer.export_with_owner([_Exported(_span(marker, ended=True))], "alice", "chat-7")
    conn = sqlite3.connect(path)
    out = conn.execute("SELECT output_data FROM nodes WHERE id = ?", (SPAN_ID,)).fetchone()[0]
    conn.close()
    # output_data присутствовал в обоих экспортах span -> rev увеличился.
    assert parse_header(decode_text(out))[0].rev == 2

    assert tracer.update_node_output(SPAN_ID, "edited " + marker) is True
    edited = tracer.get_node(SPAN_ID)["edited_output"]
    assert edited == "edited " + marker
    conn = sqlite3.connect(path)
    raw_edited = conn.execute(
        "SELECT edited_output FROM nodes WHERE id = ?", (SPAN_ID,)
    ).fetchone()[0]
    conn.close()
    assert raw_edited.startswith("g2:")
    assert parse_header(decode_text(raw_edited))[0].rev == 1
    tracer.update_node_output(SPAN_ID, "edited again")
    conn = sqlite3.connect(path)
    raw_edited2 = conn.execute(
        "SELECT edited_output FROM nodes WHERE id = ?", (SPAN_ID,)
    ).fetchone()[0]
    conn.close()
    assert parse_header(decode_text(raw_edited2))[0].rev == 2
    assert marker.encode() not in _raw_bytes(path)


def test_encrypted_mode_requires_owner_and_matching_user(tmp_path, keyring):
    path = tmp_path / "timeline.db"
    marker = "NO-OWNER-MARKER"
    tracer = ExecutionTracer(path, codec=_codec(keyring), user_id="alice")
    with pytest.raises(ValueError):
        tracer._handle_trace(_trace(marker))
    with pytest.raises(ValueError):
        tracer.set_owner("alice", None)
    with pytest.raises(CryptoError):
        tracer.set_owner("bob", "chat-1")
    # export() глушит исключение, но plaintext в БД не попадает.
    tracer.export([_Exported(_span(marker))])
    assert tracer.get_traces() == []
    assert marker.encode() not in _raw_bytes(path)


def test_legacy_plaintext_timeline_is_readable_with_codec(tmp_path, keyring):
    path = tmp_path / "timeline.db"
    legacy_marker = "LEGACY-TIMELINE-MARKER"
    plain = ExecutionTracer(path)
    plain.export([_Exported(_trace(legacy_marker)), _Exported(_span(legacy_marker))])
    assert plain.get_node(SPAN_ID)["output_data"] == legacy_marker

    secured = ExecutionTracer(
        path, codec=_codec(keyring), user_id="alice", context_id="chat-1"
    )
    # Legacy-строки (owner NULL, plaintext) читаются как раньше.
    node = secured.get_node(SPAN_ID)
    assert node["output_data"] == legacy_marker
    assert node["owner_user_id"] is None
    # Новые записи шифруются и несут owner.
    new_marker = "NEW-TIMELINE-SECRET"
    secured.export([_Exported(_trace(new_marker))])
    assert secured.get_trace(TRACE_ID)["metadata"].endswith(new_marker + '"}')
    assert new_marker.encode() not in _raw_bytes(path)


def test_wrong_or_missing_codec_cannot_open_encrypted_rows(tmp_path, keyring):
    path = tmp_path / "timeline.db"
    marker = "TIMELINE-BINDING-MARKER"
    writer = ExecutionTracer(
        path, codec=_codec(keyring, "alice"), user_id="alice", context_id="chat-1"
    )
    writer.export([_Exported(_trace(marker)), _Exported(_span(marker))])

    plain = ExecutionTracer(path)
    with pytest.raises(CryptoError):
        plain.get_node(SPAN_ID)
    with pytest.raises(CryptoError):
        plain.get_trace(TRACE_ID)

    bob = ExecutionTracer(
        path, codec=_codec(keyring, "bob"), user_id="bob", context_id="chat-1"
    )
    with pytest.raises(CryptoError):
        bob.get_node(SPAN_ID)
