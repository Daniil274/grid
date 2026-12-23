"""Legacy -> GRC2 migration: dry-run, apply, resume, idempotence and CLI.

Проверяем ``core.crypto.migrate.migrate_space`` и ``python -m core.crypto.cli``
на настоящем legacy-пространстве: GRC1/plaintext разговоры, legacy-строки
каталога, stale ``*.tmp``. Dry-run ничего не меняет; apply переводит
поддерживаемые хранилища, чистит временные файлы и переживает обрыв; повторный
apply идемпотентен; неподдержанные хранилища явно помечаются ``unsupported``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

import core.conversation_store as cs
from core.conversation_catalog import ContextCatalog, catalog_path
from core.conversation_store import (
    ConversationCodec,
    ConversationStore,
    DowngradeError,
    pack,
    unpack_grc2,
)
from core.crypto import cli
from core.crypto.migrate import KNOWN_STORES, migrate_space
from web_chat.encryption import build_space_encryption

LEGACY_GRC1_SECRET = "legacygrc1secret11aa"
LEGACY_PLAIN_SECRET = "legacyplainsecret22bb"
LEGACY_CATALOG_TITLE = "legacycatalogtitle33cc"
LEGACY_CATALOG_FIRST = "legacycatalogfirst44dd"

UNSUPPORTED_STORES = (
    "memory",
    "trace_steps",
    "sessions",
    "timeline",
    "search",
    "shares",
    "uploads",
)


def _key() -> str:
    return Fernet.generate_key().decode()


def _environ(key: str | None) -> dict[str, str]:
    env = {"GRID_ENCRYPTION_MODE": "protected"}
    if key is not None:
        env["GRID_SECRETS_KEY"] = key
    return env


def _legacy_space(root: Path, *, key: str) -> Path:
    """Legacy-пространство: два разговора (GRC1 и plaintext), stale tmp, каталог."""
    conversations = root / "conversations"
    conversations.mkdir(parents=True, exist_ok=True)
    legacy = ConversationCodec.from_secrets(key)
    (conversations / "ctx-grc1.grc").write_bytes(
        pack(
            json.dumps({"messages": [{"role": "user", "content": LEGACY_GRC1_SECRET}]}),
            "ctx-grc1",
            legacy,
        )
    )
    (conversations / "ctx-plain.grc").write_bytes(
        pack(
            json.dumps({"messages": [{"role": "user", "content": LEGACY_PLAIN_SECRET}]}),
            "ctx-plain",
            None,
        )
    )
    (conversations / "ctx-plain.grc.migrate.tmp").write_bytes(b"half-written")
    (conversations / "manifest.json").write_text(
        json.dumps({"version": 1, "active_context_id": None}), encoding="utf-8"
    )
    catalog = ContextCatalog(catalog_path(conversations))
    try:
        catalog.put(
            {
                "context_id": "ctx-grc1",
                "metadata": {"title": LEGACY_CATALOG_TITLE},
                "message_count": 1,
                "visible_count": 1,
                "first_user": {"role": "user", "content": LEGACY_CATALOG_FIRST},
            }
        )
    finally:
        catalog.close()
    return conversations


def _catalog_legacy_rows(path: Path) -> list[tuple]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT context_id, metadata, first_user FROM chats"
        ).fetchall()
    finally:
        connection.close()


def _conversation_snapshot(conversations: Path) -> dict[str, bytes]:
    return {
        path.name: path.read_bytes()
        for path in sorted(conversations.iterdir())
        if path.is_file()
    }


def _encryption(root: Path, key: str, user_id: str = "u1"):
    encryption = build_space_encryption(
        user_id=user_id,
        root=root,
        environ={**_environ(key), "GRID_ENCRYPTION_REQUIRED": "1"},
    )
    assert encryption is not None
    return encryption


def test_dry_run_reports_pending_and_changes_nothing(tmp_path: Path) -> None:
    key = _key()
    root = tmp_path / "u1"
    conversations = _legacy_space(root, key=key)
    encryption = _encryption(root, key)
    try:
        before_conversations = _conversation_snapshot(conversations)
        catalog_file = catalog_path(conversations)
        before_rows = _catalog_legacy_rows(catalog_file)

        report = migrate_space(
            root,
            user_id="u1",
            chat_codec=encryption.chat_codec,
            apply=False,
            environ=_environ(key),
        )

        assert report.ok is True
        assert report.apply is False
        conv = report.store("conversations")
        assert conv is not None and conv.status == "dry_run" and conv.pending == 2
        catalog = report.store("catalog")
        assert catalog is not None and catalog.status == "dry_run" and catalog.pending == 1
        for name in UNSUPPORTED_STORES:
            store = report.store(name)
            assert store is not None and store.status == "unsupported", name
            assert store.detail, name
        timeline = report.store("timeline")
        assert timeline is not None and "not owner-bound" in timeline.detail
        uploads = report.store("uploads")
        assert uploads is not None and "plaintext-by-design" in uploads.detail

        # Ни один файл разговоров не изменился, stale tmp на месте, каталог legacy.
        assert _conversation_snapshot(conversations) == before_conversations
        assert (conversations / "ctx-plain.grc.migrate.tmp").exists()
        assert (conversations / "ctx-grc1.grc").read_bytes()[:4] != b"GRC2"
        assert (conversations / "ctx-plain.grc").read_bytes()[:4] != b"GRC2"
        assert _catalog_legacy_rows(catalog_file) == before_rows
        assert not all(row[1].startswith("g2:") for row in before_rows)
    finally:
        encryption.close()


def test_apply_migrates_conversations_and_catalog_idempotently(tmp_path: Path) -> None:
    key = _key()
    root = tmp_path / "u1"
    conversations = _legacy_space(root, key=key)
    encryption = _encryption(root, key)
    try:
        report = migrate_space(
            root,
            user_id="u1",
            chat_codec=encryption.chat_codec,
            apply=True,
            environ=_environ(key),
        )
        assert report.ok is True
        conv = report.store("conversations")
        assert conv is not None
        assert conv.status == "migrated"
        assert (conv.migrated, conv.skipped, conv.removed_temp, conv.pending) == (2, 0, 1, 0)
        catalog = report.store("catalog")
        assert catalog is not None
        assert catalog.status == "migrated"
        assert (catalog.migrated, catalog.pending) == (1, 0)

        # Разговоры стали GRC2 и читаются через общий chat-codec.
        for context_id, marker in (
            ("ctx-grc1", LEGACY_GRC1_SECRET),
            ("ctx-plain", LEGACY_PLAIN_SECRET),
        ):
            path = conversations / f"{context_id}.grc"
            blob = path.read_bytes()
            assert blob[:4] == b"GRC2"
            assert marker.encode("utf-8") not in blob
            assert marker in unpack_grc2(blob, context_id, encryption.chat_codec)
        assert not list(conversations.glob("*.tmp"))

        # Каталог перешифрован: raw-строки g2:, API отдаёт расшифрованное.
        catalog_file = catalog_path(conversations)
        rows = _catalog_legacy_rows(catalog_file)
        assert rows and all(row[1].startswith("g2:") for row in rows)
        assert all(row[2].startswith("g2:") for row in rows if row[2])
        decoded = ContextCatalog(catalog_file, codec=encryption.chat_codec)
        try:
            assert decoded.rows()["ctx-grc1"]["metadata"]["title"] == LEGACY_CATALOG_TITLE
            assert decoded.search(LEGACY_CATALOG_TITLE) == ["ctx-grc1"]
        finally:
            decoded.close()

        # Контрольного plaintext нет ни в разговорах, ни в файлах каталога/WAL.
        for folder in (conversations,):
            for path in folder.rglob("*"):
                if path.is_file():
                    data = path.read_bytes()
                    for marker in (
                        LEGACY_GRC1_SECRET,
                        LEGACY_PLAIN_SECRET,
                        LEGACY_CATALOG_TITLE,
                        LEGACY_CATALOG_FIRST,
                    ):
                        assert marker.encode("utf-8") not in data, (path.name, marker)
        for suffix in ("", "-wal", "-shm"):
            part = catalog_file.with_name(catalog_file.name + suffix)
            if part.exists():
                data = part.read_bytes()
                assert LEGACY_CATALOG_TITLE.encode("utf-8") not in data
                assert LEGACY_CATALOG_FIRST.encode("utf-8") not in data

        # Повторный apply идемпотентен: всё уже GRC2 -> skipped, файлы те же.
        after_first = _conversation_snapshot(conversations)
        again = migrate_space(
            root,
            user_id="u1",
            chat_codec=encryption.chat_codec,
            apply=True,
            environ=_environ(key),
        )
        assert again.ok is True
        conv2 = again.store("conversations")
        assert conv2 is not None
        assert conv2.status == "skipped"
        assert (conv2.migrated, conv2.pending) == (0, 0)
        catalog2 = again.store("catalog")
        assert catalog2 is not None and catalog2.status == "skipped"
        assert _conversation_snapshot(conversations) == after_first
    finally:
        encryption.close()


def test_apply_resumes_after_interrupted_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key()
    root = tmp_path / "u1"
    conversations = _legacy_space(root, key=key)
    encryption = _encryption(root, key)
    original = {
        name: (conversations / name).read_bytes()
        for name in ("ctx-grc1.grc", "ctx-plain.grc")
    }
    try:
        real_replace = cs.os.replace

        def crash_replace(src, dst):
            if str(src).endswith(".migrate.tmp"):
                raise OSError("simulated crash before replace")
            return real_replace(src, dst)

        with monkeypatch.context() as patch:
            patch.setattr(cs.os, "replace", crash_replace)
            interrupted = migrate_space(
                root,
                user_id="u1",
                chat_codec=encryption.chat_codec,
                apply=True,
                environ=_environ(key),
            )

        assert interrupted.ok is False
        conv = interrupted.store("conversations")
        assert conv is not None and conv.status == "error"
        assert conv.pending == 2
        # Исходники целы, временных файлов не осталось.
        for name, blob in original.items():
            assert (conversations / name).read_bytes() == blob
        assert not list(conversations.glob("*.migrate.tmp"))

        # Повторный запуск после «рестарта» доводит миграцию до конца.
        resumed = migrate_space(
            root,
            user_id="u1",
            chat_codec=encryption.chat_codec,
            apply=True,
            environ=_environ(key),
        )
        assert resumed.ok is True
        conv2 = resumed.store("conversations")
        assert conv2 is not None
        assert conv2.status == "migrated" and conv2.migrated == 2
        for context_id in ("ctx-grc1", "ctx-plain"):
            assert (conversations / f"{context_id}.grc").read_bytes()[:4] == b"GRC2"
    finally:
        encryption.close()


def test_protected_store_rejects_legacy_until_explicit_read_or_migration(
    tmp_path: Path,
) -> None:
    key = _key()
    root = tmp_path / "u1"
    conversations = _legacy_space(root, key=key)
    encryption = _encryption(root, key)
    try:
        strict = ConversationStore(
            conversations,
            envelope_codec=encryption.chat_codec,
            legacy_read=False,
        )
        try:
            with pytest.raises(DowngradeError):
                strict.read("ctx-plain")
            with pytest.raises(DowngradeError):
                strict.read("ctx-grc1")
        finally:
            strict.close()

        explicit = ConversationStore(
            conversations,
            ConversationCodec.from_secrets(key),
            envelope_codec=encryption.chat_codec,
            legacy_read=True,
        )
        try:
            assert LEGACY_PLAIN_SECRET in explicit.read("ctx-plain")
            assert LEGACY_GRC1_SECRET in explicit.read("ctx-grc1")
        finally:
            explicit.close()

        report = migrate_space(
            root,
            user_id="u1",
            chat_codec=encryption.chat_codec,
            apply=True,
            environ=_environ(key),
        )
        assert report.ok is True
        strict_after = ConversationStore(
            conversations,
            envelope_codec=encryption.chat_codec,
            legacy_read=False,
        )
        try:
            assert LEGACY_PLAIN_SECRET in strict_after.read("ctx-plain")
            assert LEGACY_GRC1_SECRET in strict_after.read("ctx-grc1")
        finally:
            strict_after.close()
    finally:
        encryption.close()


def test_cli_dry_run_apply_status_and_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = _key()
    root = tmp_path / "u1"
    conversations = _legacy_space(root, key=key)
    env = _environ(key)

    # Dry-run (по умолчанию) в JSON: pending есть, файлы не тронуты.
    rc = cli.main(
        ["migrate", "--root", str(root), "--user", "u1", "--json"], environ=env
    )
    assert rc == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["apply"] is False and payload["ok"] is True
    stores = {item["store"]: item for item in payload["stores"]}
    assert stores["conversations"]["status"] == "dry_run"
    assert stores["conversations"]["pending"] == 2
    assert stores["catalog"]["status"] == "dry_run"
    assert stores["timeline"]["status"] == "unsupported"
    assert (conversations / "ctx-plain.grc").read_bytes()[:4] != b"GRC2"

    # Apply: миграция выполнена.
    rc = cli.main(
        ["migrate", "--root", str(root), "--user", "u1", "--apply"], environ=env
    )
    assert rc == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "[APPLY]" in out and "conversations: migrated" in out
    assert (conversations / "ctx-plain.grc").read_bytes()[:4] == b"GRC2"

    # Повторный apply: skipped, код 0.
    rc = cli.main(
        ["migrate", "--root", str(root), "--user", "u1", "--apply", "--json"],
        environ=env,
    )
    assert rc == cli.EXIT_OK
    again = json.loads(capsys.readouterr().out)
    stores = {item["store"]: item for item in again["stores"]}
    assert stores["conversations"]["status"] == "skipped"
    assert stores["catalog"]["status"] == "skipped"

    # Ограничение набора хранилищ.
    rc = cli.main(
        ["migrate", "--root", str(root), "--user", "u1", "--stores", "conversations"],
        environ=env,
    )
    assert rc == cli.EXIT_OK
    assert "catalog:" not in capsys.readouterr().out
    rc = cli.main(
        ["migrate", "--root", str(root), "--user", "u1", "--stores", "bogus"],
        environ=env,
    )
    assert rc == cli.EXIT_USAGE
    assert "unknown store" in capsys.readouterr().err

    # Нет ROOT -> fail-closed, код 3; нет каталога -> код 2.
    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    rc = cli.main(
        ["migrate", "--root", str(empty_root), "--user", "u1"],
        environ=_environ(None),
    )
    assert rc == cli.EXIT_UNAVAILABLE
    assert "protected mode unavailable" in capsys.readouterr().err
    rc = cli.main(
        ["migrate", "--root", str(tmp_path / "absent"), "--user", "u1"], environ=env
    )
    assert rc == cli.EXIT_USAGE
    capsys.readouterr()

    # status: доступность protected-режима.
    rc = cli.main(["status", "--root", str(root), "--user", "u1", "--json"], environ=env)
    assert rc == cli.EXIT_OK
    status = json.loads(capsys.readouterr().out)
    assert status["protected_available"] is True
    assert status["encryption_mode"] == "protected"
    rc = cli.main(
        ["status", "--root", str(empty_root), "--user", "u1"], environ=_environ(None)
    )
    assert rc == cli.EXIT_UNAVAILABLE
    capsys.readouterr()


def test_cli_single_user_uses_secrets_key_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "single"
    conversations = root / "conversations"
    conversations.mkdir(parents=True)
    # В single-user без GRID_SECRETS_KEY прежние чаты были plaintext.
    (conversations / "ctx-plain.grc").write_bytes(
        pack(
            json.dumps({"messages": [{"role": "user", "content": LEGACY_PLAIN_SECRET}]}),
            "ctx-plain",
            None,
        )
    )
    (conversations / "manifest.json").write_text(
        json.dumps({"version": 1, "active_context_id": None}), encoding="utf-8"
    )
    key = _key()
    secrets_key = root / "secrets.key"
    secrets_key.write_text(key, encoding="utf-8")
    secrets_key.chmod(0o600)
    env = {"GRID_ENCRYPTION_MODE": "protected"}

    rc = cli.main(
        ["migrate", "--root", str(root), "--user", "local", "--apply", "--json"],
        environ=env,
    )
    assert rc == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    stores = {item["store"]: item for item in payload["stores"]}
    assert stores["conversations"]["status"] == "migrated"
    assert (conversations / "ctx-plain.grc").read_bytes()[:4] == b"GRC2"

    encryption = build_space_encryption(user_id="local", root=root, environ=env)
    assert encryption is not None
    try:
        blob = (conversations / "ctx-plain.grc").read_bytes()
        assert LEGACY_PLAIN_SECRET in unpack_grc2(blob, "ctx-plain", encryption.chat_codec)
    finally:
        encryption.close()

    # Все известные хранилища перечислены в отчёте (включая unsupported).
    assert set(item["store"] for item in payload["stores"]) == set(KNOWN_STORES)


def test_corrupt_conversation_is_per_store_error_and_catalog_still_migrates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = _key()
    root = tmp_path / "u1"
    conversations = _legacy_space(root, key=key)
    (conversations / "broken.grc").write_bytes(b"GRC1-not-a-valid-conversation")
    encryption = _encryption(root, key)
    try:
        report = migrate_space(
            root,
            user_id="u1",
            chat_codec=encryption.chat_codec,
            apply=True,
            environ=_environ(key),
        )
        assert report.ok is False
        conversation_result = report.store("conversations")
        assert conversation_result is not None
        assert conversation_result.status == "error"
        assert conversation_result.detail
        catalog_result = report.store("catalog")
        assert catalog_result is not None
        assert catalog_result.status == "migrated"
        # Повреждённый источник не удалён и не выдаётся за успешно мигрированный.
        assert (conversations / "broken.grc").read_bytes() == b"GRC1-not-a-valid-conversation"
    finally:
        encryption.close()

    # CLI возвращает управляемый код ошибки, а не падает с traceback.
    keyring = _encryption(root, key)
    try:
        rc = cli.main(
            ["migrate", "--root", str(root), "--user", "u1", "--apply", "--json"],
            environ=_environ(key),
        )
        assert rc == cli.EXIT_ERROR
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert {item["store"]: item["status"] for item in payload["stores"]}["conversations"] == "error"
    finally:
        keyring.close()


def test_cli_single_user_migrates_sealed_grc1_from_secrets_key(
    tmp_path: Path,
) -> None:
    """CLI использует secrets.key так же, как runtime legacy_read."""
    import os

    key = _key()
    root = tmp_path / "single-user"
    conversations = _legacy_space(root, key=key)
    secrets_path = root / "secrets.key"
    secrets_path.write_text(key, encoding="utf-8")
    os.chmod(secrets_path, 0o600)
    env = {"GRID_ENCRYPTION_MODE": "protected"}

    rc = cli.main(
        [
            "migrate", "--root", str(root), "--user", "u1",
            "--stores", "conversations,catalog", "--apply", "--json",
        ],
        environ=env,
    )
    assert rc == cli.EXIT_OK
    for context_id, secret in (
        ("ctx-grc1", LEGACY_GRC1_SECRET),
        ("ctx-plain", LEGACY_PLAIN_SECRET),
    ):
        blob = (conversations / f"{context_id}.grc").read_bytes()
        assert blob[:4] == b"GRC2"
        # Проверяем не только формат, но и доступность содержимого после CLI.
        encryption = build_space_encryption(
            user_id="u1", root=root, environ=env
        )
        try:
            assert secret in unpack_grc2(blob, context_id, encryption.chat_codec)
        finally:
            encryption.close()
