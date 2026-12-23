"""Защищённые публикации GRC2: chat shares и project shares.

Проверяем: filename=SHA-256(token), отсутствие token в публичном файле,
шифрование payload, владельческий индекс под K_user, legacy-миграцию,
удаление публикаций чата/проекта, санитизацию events/tool payloads.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from core.crypto import StaticKeyProvider, decode_text, parse_header
from web_chat.project_shares import (
    CONTRIBUTOR,
    ProjectShareError,
    ProjectShareStore,
    open_project_share_store,
)
from web_chat.shares import ShareError, ShareStore, open_share_store

TOKEN_HASH = lambda token: hashlib.sha256(token.encode("utf-8")).hexdigest()


def provider():
    return StaticKeyProvider.generate()


def chat_document(title="Secret chat", text="private message"):
    return {
        "version": 2,
        "title": title,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "message_count": 1,
        "messages": [
            {
                "id": "m1",
                "role": "user",
                "content": text,
                "timestamp": "2026-01-01T00:00:00+00:00",
                "events": [{"type": "tool", "payload": "TOOL-SECRET"}],
                "trace": [{"tool": "shell", "output": "TOOL-OUTPUT"}],
                "ui": [{"values": "UI-SECRET"}],
            }
        ],
    }


def public_blob(path: Path) -> bytes:
    return path.read_bytes()


# -- chat shares: защищённый режим -------------------------------------------


def test_protected_share_filename_payload_and_token_absence(tmp_path):
    store = ShareStore(tmp_path / "shares", protected=True, key_provider=provider())
    share = store.publish("u1", "ctx-1", chat_document())

    path = store.directory / f"{TOKEN_HASH(share.token)}.json"
    assert path.is_file()
    assert list(store.directory.glob("*.json")) == [path]
    # token отсутствует и в имени, и в теле файла
    assert share.token not in path.name
    raw = public_blob(path)
    assert share.token.encode() not in raw
    assert b"Secret chat" not in raw and b"private message" not in raw
    assert b"TOOL-SECRET" not in raw and b"TOOL-OUTPUT" not in raw
    wrapper = json.loads(raw.decode("utf-8"))
    assert wrapper["format"] == "grc2" and wrapper["payload"].startswith("g2:")
    assert "token" not in wrapper

    loaded = store.get(share.token)
    assert loaded is not None
    assert loaded.document["title"] == "Secret chat"
    assert loaded.document["messages"][0]["content"] == "private message"
    # events/tool payloads вырезаны по умолчанию
    message = loaded.document["messages"][0]
    assert "events" not in message and "trace" not in message and "ui" not in message
    assert "TOOL-SECRET" not in json.dumps(loaded.document)


def test_protected_include_events_is_explicit_opt_in(tmp_path):
    store = ShareStore(
        tmp_path / "shares", protected=True, key_provider=provider(), include_events=True
    )
    share = store.publish("u1", "ctx-1", chat_document())
    loaded = store.get(share.token)
    assert loaded is not None
    assert loaded.document["messages"][0]["events"][0]["payload"] == "TOOL-SECRET"


def test_protected_owner_index_find_state_revoke_and_remove_contexts(tmp_path):
    key = provider()
    store = ShareStore(tmp_path / "shares", protected=True, key_provider=key)
    first = store.publish("u1", "ctx-1", chat_document("One", "one"))
    second = store.publish("u1", "ctx-2", chat_document("Two", "two"))
    other_user = store.publish("u2", "ctx-1", chat_document("Other", "other"))

    # Владельческий индекс зашифрован: ни token, ни context_id открыто не видны.
    index_files = list((store.directory / "_index").glob("*.g2"))
    assert len(index_files) == 2
    for index_path in index_files:
        text = index_path.read_text(encoding="utf-8")
        assert text.startswith("g2:")
        assert first.token not in text and second.token not in text
        assert "ctx-1" not in text and "One" not in text

    assert store.find("u1", "ctx-1").token == first.token
    assert store.find("u1", "ctx-2").token == second.token
    assert store.find("u1", "ctx-missing") is None
    assert store.state("u1", "ctx-1")["token"] == first.token
    assert store.state("u1", "ctx-1")["message_count"] == 1
    assert store.state("u1", "ctx-missing") == {"shared": False}
    # Один context_id у разных владельцев не смешивается.
    assert store.find("u2", "ctx-1").token == other_user.token

    # Переоткрытие с тем же ROOT читает индекс и находит ссылку владельца.
    reopened = ShareStore(tmp_path / "shares", protected=True, key_provider=key)
    assert reopened.find("u1", "ctx-1").token == first.token
    assert reopened.get(first.token).document["title"] == "One"

    # Отзыв удаляет и публичный файл, и запись индекса.
    assert store.revoke("u1", "ctx-1") is True
    assert store.revoke("u1", "ctx-1") is False
    assert store.get(first.token) is None
    assert store.state("u1", "ctx-1") == {"shared": False}
    assert not (store.directory / f"{TOKEN_HASH(first.token)}.json").exists()

    # Удаление чата (remove_contexts) очищает публикации только этого владельца.
    assert store.remove_contexts("u1", ["ctx-2"]) == 1
    assert store.get(second.token) is None
    assert store.find("u1", "ctx-2") is None
    # Чужая публикация с тем же context_id осталась.
    assert store.get(other_user.token) is not None
    assert store.remove_contexts("u1", ["ctx-2"]) == 0


def test_protected_refresh_rewrites_with_next_rev(tmp_path):
    store = ShareStore(tmp_path / "shares", protected=True, key_provider=provider())
    share = store.publish("u1", "ctx-1", chat_document("Old", "old"))
    path = store.directory / f"{TOKEN_HASH(share.token)}.json"
    first_rev = parse_header(decode_text(json.loads(path.read_text())["payload"]))[0].rev

    again = store.publish("u1", "ctx-1", chat_document("Old", "old"))
    assert again.token == share.token  # без refresh ссылка не меняется
    unchanged_rev = parse_header(decode_text(json.loads(path.read_text())["payload"]))[0].rev
    assert unchanged_rev == first_rev

    refreshed = store.publish("u1", "ctx-1", chat_document("New", "new"), refresh=True)
    assert refreshed.token == share.token
    second_rev = parse_header(decode_text(json.loads(path.read_text())["payload"]))[0].rev
    assert second_rev == first_rev + 1
    assert store.get(share.token).document["title"] == "New"
    assert "old" not in json.dumps(store.get(share.token).document)


def test_protected_tampered_public_file_is_not_served(tmp_path):
    store = ShareStore(tmp_path / "shares", protected=True, key_provider=provider())
    share = store.publish("u1", "ctx-1", chat_document())
    path = store.directory / f"{TOKEN_HASH(share.token)}.json"
    wrapper = json.loads(path.read_text(encoding="utf-8"))
    payload = wrapper["payload"]
    wrapper["payload"] = payload[:-4] + ("AAAA" if not payload.endswith("AAAA") else "BBBB")
    path.write_text(json.dumps(wrapper), encoding="utf-8")
    assert store.get(share.token) is None


def test_protected_requires_root_and_fails_closed_on_wrong_root(tmp_path, monkeypatch):
    monkeypatch.delenv("GRID_SECRETS_KEY", raising=False)
    with pytest.raises(ShareError):
        ShareStore(tmp_path / "no-key", protected=True)

    key = provider()
    store = ShareStore(tmp_path / "shares", protected=True, key_provider=key)
    share = store.publish("u1", "ctx-1", chat_document())

    # Публичный доступ по token не зависит от keyring, а владельческий индекс — да.
    wrong = ShareStore(tmp_path / "shares", protected=True, key_provider=provider())
    assert wrong.get(share.token) is not None
    with pytest.raises(ShareError):
        wrong.find("u1", "ctx-1")


def test_protected_legacy_migration(tmp_path):
    legacy = ShareStore(tmp_path / "shares")
    share = legacy.publish("u1", "ctx-legacy", chat_document("Legacy", "legacy body"))
    legacy_path = legacy.directory / f"{share.token}.json"
    assert legacy_path.is_file()

    migrated = ShareStore(tmp_path / "shares", protected=True, key_provider=provider())
    assert not legacy_path.exists()
    protected_path = migrated.directory / f"{TOKEN_HASH(share.token)}.json"
    assert protected_path.is_file()
    assert share.token.encode() not in public_blob(protected_path)
    assert b"legacy body" not in public_blob(protected_path)

    loaded = migrated.get(share.token)
    assert loaded is not None and loaded.context_id == "ctx-legacy"
    assert loaded.document["title"] == "Legacy"
    assert migrated.find("u1", "ctx-legacy").token == share.token


def test_open_share_store_adapter_defaults_to_legacy_and_env_opt_in(tmp_path, monkeypatch):
    monkeypatch.delenv("GRID_SHARES_PROTECTED", raising=False)
    legacy = open_share_store(tmp_path / "shares")
    share = legacy.publish("u1", "ctx-1", chat_document())
    assert (legacy.directory / f"{share.token}.json").is_file()

    monkeypatch.setenv("GRID_SHARES_PROTECTED", "1")
    protected = open_share_store(tmp_path / "protected", key_provider=provider())
    protected_share = protected.publish("u1", "ctx-1", chat_document())
    assert (protected.directory / f"{TOKEN_HASH(protected_share.token)}.json").is_file()


# -- project shares: защищённый режим ----------------------------------------


def project_store(tmp_path, key):
    return ProjectShareStore(tmp_path / "shares", protected=True, key_provider=key)


def test_protected_project_share_is_encrypted_and_has_no_token(tmp_path):
    store = project_store(tmp_path, provider())
    share = store.publish_or_update(
        "u1",
        "prj-aaaa",
        title="Secret project",
        description="private description",
        mode=CONTRIBUTOR,
        allow_uploads=True,
        allow_guest_chat=True,
        invite_code="INVITE-123",
    )
    path = store.directory / f"{TOKEN_HASH(share.token)}.json"
    assert path.is_file()
    assert list(store.directory.glob("*.json")) == [path]
    raw = public_blob(path)
    assert share.token.encode() not in raw
    assert b"Secret project" not in raw and b"private description" not in raw
    assert b"INVITE-123" not in raw
    wrapper = json.loads(raw.decode("utf-8"))
    assert wrapper["format"] == "grc2" and "token" not in wrapper

    loaded = store.get(share.token)
    assert loaded is not None
    assert loaded.token == share.token and loaded.project_id == "prj-aaaa"
    assert loaded.title == "Secret project"
    assert store.find("u1", "prj-aaaa").token == share.token
    assert store.state_for_project("u1", "prj-aaaa")["token"] == share.token
    assert store.state_for_project("u1", "prj-none") == {"shared": False}

    # Гостевые операции работают через зашифрованное хранилище.
    minted = store.verify_invite_and_mint_guest(share.token, "INVITE-123", "Alice")
    assert minted is not None
    _updated, guest, guest_token = minted
    assert store.authenticate_guest(share.token, guest_token).guest_id == guest.guest_id
    assert share.token.encode() not in public_blob(path)

    # Индекс проекта тоже зашифрован.
    index_files = list((store.directory / "_index").glob("*.g2"))
    assert len(index_files) == 1
    assert share.token not in index_files[0].read_text(encoding="utf-8")
    assert "prj-aaaa" not in index_files[0].read_text(encoding="utf-8")


def test_protected_project_rotate_revoke_remove_and_guests(tmp_path):
    key = provider()
    store = project_store(tmp_path, key)
    share = store.publish_or_update("u1", "prj-aaaa", title="Grid")
    old_path = store.directory / f"{TOKEN_HASH(share.token)}.json"

    rotated = store.rotate_token("u1", "prj-aaaa")
    assert rotated.token != share.token
    assert not old_path.exists()
    assert store.get(share.token) is None
    assert store.get(rotated.token).project_id == "prj-aaaa"
    assert store.find("u1", "prj-aaaa").token == rotated.token

    # Переоткрытие читает зашифрованный индекс владельца.
    reopened = project_store(tmp_path, key)
    assert reopened.find("u1", "prj-aaaa").token == rotated.token

    assert store.revoke_project("u1", "prj-aaaa") is True
    assert store.revoke_project("u1", "prj-aaaa") is False
    assert store.get(rotated.token) is None
    assert store.find("u1", "prj-aaaa") is None

    store.publish_or_update("u1", "prj-bbbb")
    store.publish_or_update("u1", "prj-cccc")
    other = store.publish_or_update("u2", "prj-bbbb")
    assert store.remove_projects("u1", ["prj-bbbb", "prj-cccc"]) == 2
    assert store.find("u1", "prj-bbbb") is None
    assert store.get(other.token) is not None


def test_protected_project_legacy_migration_and_expiry(tmp_path):
    legacy = ProjectShareStore(tmp_path / "shares")
    share = legacy.publish_or_update("u1", "prj-old", title="Old project")
    legacy_path = legacy.directory / f"{share.token}.json"
    assert legacy_path.is_file()

    migrated = project_store(tmp_path, provider())
    assert not legacy_path.exists()
    protected_path = migrated.directory / f"{TOKEN_HASH(share.token)}.json"
    assert protected_path.is_file()
    assert share.token.encode() not in public_blob(protected_path)
    assert migrated.get(share.token).title == "Old project"
    assert migrated.find("u1", "prj-old").token == share.token

    expiring = migrated.publish_or_update(
        "u1", "prj-exp", expires_at="2999-01-01T00:00:00+00:00"
    )
    assert migrated.get(expiring.token) is not None
    # Подменяем зашифрованный payload с истёкшим сроком нельзя без ключа token,
    # поэтому проверяем поведение на новой записи с уже прошедшим сроком через
    # прямое переписывание публичного файла тем же token (владелец знает token).
    from core.crypto import StoreType, encode_text, seal_envelope
    from web_chat.shares import _token_dek, _token_hash

    data = expiring.to_dict()
    data.pop("token", None)
    data["expires_at"] = "2000-01-01T00:00:00+00:00"
    path = migrated.directory / f"{_token_hash(expiring.token)}.json"
    rev = parse_header(decode_text(json.loads(path.read_text())["payload"]))[0].rev + 1
    blob = seal_envelope(
        _token_dek(expiring.token),
        store_type=StoreType.SHARES,
        user_id="share",
        scope_id=_token_hash(expiring.token),
        record_id=None,
        field=None,
        epoch=1,
        rev=rev,
        plaintext=json.dumps(data, ensure_ascii=False).encode("utf-8"),
    )
    path.write_text(
        json.dumps({"version": 2, "format": "grc2", "payload": encode_text(blob)}),
        encoding="utf-8",
    )
    assert migrated.get(expiring.token) is None
    assert migrated.find("u1", "prj-exp") is None
    assert migrated.state_for_project("u1", "prj-exp") == {"shared": False}


def test_protected_project_wrong_root_fails_owner_ops(tmp_path):
    key = provider()
    store = project_store(tmp_path, key)
    share = store.publish_or_update("u1", "prj-aaaa", title="Grid")
    wrong = project_store(tmp_path, provider())
    # Публичный доступ по token остаётся возможным, владельческий индекс — нет.
    assert wrong.get(share.token) is not None
    with pytest.raises(ProjectShareError):
        wrong.find("u1", "prj-aaaa")
    with pytest.raises(ProjectShareError):
        wrong.state_for_project("u1", "prj-aaaa")


def test_open_project_share_store_adapter_defaults_to_legacy(tmp_path, monkeypatch):
    monkeypatch.delenv("GRID_SHARES_PROTECTED", raising=False)
    legacy = open_project_share_store(tmp_path / "shares")
    share = legacy.publish_or_update("u1", "prj-aaaa")
    assert (legacy.directory / f"{share.token}.json").is_file()

    monkeypatch.setenv("GRID_SHARES_PROTECTED", "1")
    protected = open_project_share_store(tmp_path / "protected", key_provider=provider())
    protected_share = protected.publish_or_update("u1", "prj-aaaa")
    assert (protected.directory / f"{TOKEN_HASH(protected_share.token)}.json").is_file()
