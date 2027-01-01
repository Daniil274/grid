"""Раскладка миграций accounts.db: свежая и старая SQLite переживают переоткрытие."""

import sqlite3

import pytest

from web_chat.accounts.store import MIGRATIONS, AccountStore, InviteRecord
from web_chat.identity import User


def _apply_old_schema(path, version):
    """Создать БД ровно на исторической версии схемы, без «заглядывания» вперёд."""
    db = sqlite3.connect(path)
    for number, script in enumerate(MIGRATIONS[:version], start=1):
        for statement in filter(str.strip, script.split(";")):
            db.execute(statement)
        db.execute(f"PRAGMA user_version = {number}")
    db.commit()
    db.close()


def test_a_fresh_database_reopens_with_all_data_and_current_version(tmp_path):
    path = tmp_path / "accounts.db"
    store = AccountStore(path)
    store.add_user(
        User(id="u1", username="alice", role="user", tier="pro", account_type="tester",
             services=("stt", "tts")),
        "hash", 1.0, account_type="tester", services=("stt", "tts"),
    )
    store.add_invite(
        InviteRecord(
            id="i1", role="user", tier="pro", note="заметка", created_by="u1",
            created_at=2.0, expires_at=3.0, used_by=None, used_at=None,
            credential_kind="openrouter", credential_hint="…hint", credential_sealed=b"sealed",
            account_type="tester", services=("stt",),
        ),
        "codehash",
    )
    store.add_session("tok", "u1", 4.0, 5.0)
    store.put_credential("u1", "openrouter", b"cipher", "hint", 6.0)
    store.add_password_reset("reset", "u1", "u1", 7.0, 8.0)
    store.mark_early_notice_seen("u1", 9.0)
    assert store.count_turn("u1", "2026-09-21", None)
    store.add_tokens("u1", "2026-09-21", 100, 20)
    store.add_service_usage("u1", "2026-09-21", "stt", calls=2, tokens_in=10, tokens_out=5)
    store.close()

    for _ in range(2):  # повторное открытие свежей БД ничего не теряет
        store = AccountStore(path)
        try:
            record = store.user_by_id("u1")
            assert record.user.username == "alice"
            assert record.user.tier == "pro"
            assert record.account_type == "tester"
            assert record.services == ("stt", "tts")
            invite = store.invite_by_code("codehash")
            assert invite.note == "заметка" and invite.account_type == "tester"
            assert invite.credential_sealed == b"sealed"
            assert invite.services == ("stt",)
            assert store.session("tok").user_id == "u1"
            assert store.credential("u1", "openrouter").ciphertext == b"cipher"
            assert store.password_reset("reset").user_id == "u1"
            assert store.early_notice_seen("u1") is True
            assert store.turns_on("u1", "2026-09-21") == 1
            assert store.tokens_on("u1", "2026-09-21") == 120
            assert store.service_usage("u1")[0]["calls"] == 2
            with sqlite3.connect(path) as db:
                assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        finally:
            store.close()


@pytest.mark.parametrize("version", range(1, len(MIGRATIONS)))
def test_an_old_database_migrates_and_reopens_without_losing_data(tmp_path, version):
    path = tmp_path / f"accounts-v{version}.db"
    _apply_old_schema(path, version)
    db = sqlite3.connect(path)
    db.execute(
        "INSERT INTO users (id, username, password_hash, role, disabled, created_at) "
        "VALUES ('u1', 'olduser', 'h', 'admin', 0, 1.0)"
    )
    db.execute(
        "INSERT INTO invites (id, code_hash, role, note, created_by, created_at, expires_at) "
        "VALUES ('i1', 'oldhash', 'user', 'old invite', 'u1', 2.0, 3.0)"
    )
    if version >= 2:
        if version >= 3:
            db.execute(
                "INSERT INTO usage (user_id, day, turns, tokens_in, tokens_out) "
                "VALUES ('u1', '2026-09-21', 4, 30, 7)"
            )
        else:
            db.execute(
                "INSERT INTO usage (user_id, day, turns) VALUES ('u1', '2026-09-21', 4)"
            )
    db.commit()
    db.close()

    for _ in range(2):  # первое открытие мигрирует, второе — просто читает
        store = AccountStore(path)
        try:
            record = store.user_by_id("u1")
            assert record.user.username == "olduser"
            assert record.user.role == "admin"
            assert record.created_at == 1.0
            # v8-поля появились с пустыми значениями и не задели данные.
            assert record.account_type == "" and record.services == ()
            invite = store.invite_by_code("oldhash")
            assert invite.note == "old invite" and invite.created_by == "u1"
            assert invite.account_type == "" and invite.services == ()
            if version >= 2:
                assert store.turns_on("u1", "2026-09-21") == 4
            if version >= 3:
                assert store.tokens_on("u1", "2026-09-21") == 37
            with sqlite3.connect(path) as db:
                assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        finally:
            store.close()
