"""FileSQLiteSession/SessionManager: opt-in GRC2, legacy, копирование, WAL."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from core.crypto import (
    EnvelopeCodec,
    Keyring,
    StaticKeyProvider,
    StoreType,
    decode_text,
    parse_header,
)
from core.context_budget import request_tokens
from core.managers.session_manager import FileSQLiteSession, SessionManager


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


def _items(marker: str, count: int = 3) -> list[dict]:
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"{marker}-{i}"}
        for i in range(count)
    ]


def test_encrypted_session_rows_are_bound_and_wal_has_no_plaintext(tmp_path, keyring):
    path = tmp_path / "sessions.db"
    marker = "SESSION-SECRET-MARKER-77c1"
    codec = _codec(keyring)

    async def scenario():
        session = FileSQLiteSession("agent_writer_chat-1", str(path), codec=codec)
        items = _items(marker)
        await session.add_items(items)
        assert await session.get_items() == items
        assert await session.arows_since(0) == [
            (1, items[0]),
            (2, items[1]),
            (3, items[2]),
        ]
        assert await session.aitems_slice(1, 3) == items[1:3]
        tokens, rows = await session.atoken_estimate_and_count()
        assert (tokens, rows) == (request_tokens(items), 3)
        assert (await session.pop_item())["content"] == f"{marker}-2"
        session.close()

    asyncio.run(scenario())
    raw = _raw_bytes(path)
    assert marker.encode() not in raw

    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT id, message_data FROM agent_messages ORDER BY id"
    ).fetchall()
    conn.close()
    assert rows and all(isinstance(text, str) and text.startswith("g2:") for _, text in rows)
    header = parse_header(decode_text(rows[0][1]))[0]
    assert header.store_type == StoreType.SESSIONS
    assert header.user_id == "alice"
    assert header.scope_id == "agent_writer_chat-1"
    assert header.record_id == f"agent_writer_chat-1:{rows[0][0]}"
    assert header.field == "message"
    assert header.rev == 1


def test_legacy_plaintext_rows_read_with_codec_and_new_rows_encrypted(tmp_path, keyring):
    path = tmp_path / "sessions.db"
    legacy_marker = "LEGACY-SESSION-MARKER"
    new_marker = "NEW-SESSION-SECRET-MARKER"

    async def scenario():
        plain = FileSQLiteSession("agent_writer_chat-1", str(path))
        await plain.add_items(_items(legacy_marker, 2))
        plain.close()

        secured = FileSQLiteSession(
            "agent_writer_chat-1", str(path), codec=_codec(keyring)
        )
        assert [item["content"] for item in await secured.get_items()] == [
            f"{legacy_marker}-0",
            f"{legacy_marker}-1",
        ]
        await secured.add_items(_items(new_marker, 1))
        contents = [item["content"] for item in await secured.get_items()]
        assert contents == [f"{legacy_marker}-0", f"{legacy_marker}-1", f"{new_marker}-0"]
        secured.close()

    asyncio.run(scenario())
    assert new_marker.encode() not in _raw_bytes(path)


def test_without_codec_encrypted_rows_are_skipped(tmp_path, keyring):
    path = tmp_path / "sessions.db"

    async def scenario():
        secured = FileSQLiteSession("agent_writer_chat-1", str(path), codec=_codec(keyring))
        await secured.add_items(_items("NO-CODEC-MARKER", 2))
        secured.close()
        plain = FileSQLiteSession("agent_writer_chat-1", str(path))
        assert await plain.get_items() == []
        plain.close()

    asyncio.run(scenario())


def test_wrong_user_codec_cannot_open(tmp_path, keyring):
    path = tmp_path / "sessions.db"

    async def scenario():
        alice = FileSQLiteSession("agent_writer_chat-1", str(path), codec=_codec(keyring, "alice"))
        await alice.add_items(_items("USER-BINDING", 1))
        alice.close()
        bob = FileSQLiteSession("agent_writer_chat-1", str(path), codec=_codec(keyring, "bob"))
        assert await bob.get_items() == []
        bob.close()

    asyncio.run(scenario())


def test_copy_prefix_reseals_for_target_scope(tmp_path, keyring):
    path = tmp_path / "sessions.db"
    marker = "COPY-SESSION-SECRET"
    codec = _codec(keyring)

    async def scenario():
        source = FileSQLiteSession(
            "agent_writer_chat-a", str(path), codec=codec, scope_id="chat-a"
        )
        await source.add_items(_items(marker, 3))
        copied = await source.acopy_prefix_to(
            "agent_writer_chat-b", 2, target_scope_id="chat-b"
        )
        assert copied == 2
        target = FileSQLiteSession(
            "agent_writer_chat-b", str(path), codec=codec, scope_id="chat-b"
        )
        assert [item["content"] for item in await target.get_items()] == [
            f"{marker}-0",
            f"{marker}-1",
        ]
        assert len(await source.get_items()) == 3
        source.close()
        target.close()

    asyncio.run(scenario())
    assert marker.encode() not in _raw_bytes(path)
    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT session_id, message_data FROM agent_messages WHERE session_id LIKE '%chat-b'"
    ).fetchall()
    conn.close()
    assert len(rows) == 2
    for session_id, text in rows:
        header = parse_header(decode_text(text))[0]
        assert header.scope_id == "chat-b"
        assert header.record_id.startswith(session_id + ":")


def test_session_manager_opt_in_codec_builds_encrypted_sessions(tmp_path, keyring):
    path = tmp_path / "sessions.db"
    marker = "MANAGER-SECRET-MARKER"
    codec = _codec(keyring)

    async def scenario():
        manager = SessionManager(db_path=str(path), codec=codec)
        session = manager.get_agent_session("writer", "chat-9")
        await session.add_items(_items(marker, 2))
        assert len(await session.get_items()) == 2
        await manager.cleanup_sessions()

        reopened = SessionManager(db_path=str(path), codec=codec)
        again = reopened.get_agent_session("writer", "chat-9")
        assert [item["content"] for item in await again.get_items()] == [
            f"{marker}-0",
            f"{marker}-1",
        ]
        await reopened.cleanup_sessions()

    asyncio.run(scenario())
    assert marker.encode() not in _raw_bytes(path)
