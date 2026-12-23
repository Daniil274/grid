"""Перенос GRC2-пространства на другой сервер/новый absolute path.

Проверяем реальный ``UserSpace`` до и после переноса:
- single-user: ROOT ``secrets.key`` (0600) переносится отдельно и в данные не
  входит; чат открывается на новом root, содержимое совпадает, старый
  абсолютный путь в метаданных не делает чат нечитаемым;
- multi-user: ``GRID_SECRETS_KEY`` со всеми старыми ключами; без старого
  ключа preflight/verify отказывают fail-closed;
- отсутствие/неверный ROOT-файл и отсутствие ключа — fail-closed;
- SQLite с активным WAL копируется через online backup, а не ``cp``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from core.crypto.cli import main as crypto_cli_main
from core.crypto.keyprovider import FileKeyProvider
from core.crypto.keyring import Keyring
from core.crypto.transfer import (
    TransferError,
    TransferPreflightError,
    TransferRootUnavailable,
    TransferVerifyError,
    preflight_transfer,
    snapshot_sqlite,
    transfer_space,
    verify_transfer,
)
from tests.test_web_space import MINIMAL_CONFIG
from web_chat.deployment import Deployment
from web_chat.encryption import EncryptionUnavailable
from web_chat.space import SpaceLayout, UserSpace

CHAT_SECRET = "transferchatplaintext9f3a"
CHAT_SECRET_2 = "transferchatplaintextsecond7c2"
TITLE_SECRET = "transfertitleplaintext1122"
TITLE_SECRET_2 = "transfertitleplaintext3344"


def _deployment(tmp_path: Path) -> Deployment:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(MINIMAL_CONFIG, encoding="utf-8")
    return Deployment(config_path=str(config_file), routing_path=None)


def _protected_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    monkeypatch.setenv("GRID_ENCRYPTION_MODE", "protected")
    monkeypatch.setenv("GRID_ENCRYPTION_REQUIRED", "1")
    monkeypatch.delenv("GRID_ENCRYPTION_LEGACY_READ", raising=False)
    monkeypatch.delenv("GRID_ENCRYPTION_KEYRING", raising=False)


def _write_chat(
    space: UserSpace,
    *,
    text: str,
    title: str,
    metadata: dict | None = None,
) -> str:
    manager = space.context_manager()
    context_id = manager.start_new_context()
    manager.append_message_to(context_id, "user", text)
    if metadata:
        manager.update_context_metadata(context_id, metadata)
    manager.update_context_metadata(context_id, {"title": title})
    manager.save(strict=True)
    return context_id


def test_single_user_transfer_to_new_root_reopens_chat_and_fails_without_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _protected_env(monkeypatch)
    monkeypatch.delenv("GRID_SECRETS_KEY", raising=False)
    deployment = _deployment(tmp_path)
    source = tmp_path / "old" / "space"
    source.mkdir(parents=True)
    FileKeyProvider(source / "secrets.key", create=True)
    old_workspace = str(source / "workspace")

    space = UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(source))
    try:
        assert space.encryption is not None
        context_id = _write_chat(
            space,
            text=CHAT_SECRET,
            title=TITLE_SECRET,
            # Старый absolute path в метаданных: после переноса он не должен
            # мешать чтению чата (в AAD конверта путь не входит).
            metadata={
                "workspace": old_workspace,
                "execution_workdir": old_workspace,
            },
        )
        conversation_file = source / "conversations" / f"{context_id}.grc"
        assert conversation_file.read_bytes()[:4] == b"GRC2"
    finally:
        asyncio.run(space.close())
    assert (source / "secrets.key").is_file()
    assert stat.S_IMODE((source / "secrets.key").stat().st_mode) == 0o600
    assert (source / "keys.sqlite").is_file()

    target = tmp_path / "new" / "space"
    preflight = preflight_transfer(
        source,
        mode="single-user",
        user_id="u1",
        target_root=target,
    )
    assert preflight.ok
    assert preflight.conversation_count == 1
    assert preflight.keyring_entries >= 1
    assert preflight.root_key_count == 1
    assert "secrets.key" in preflight.excluded_root_files
    workspace_refs = [item for item in preflight.absolute_paths if item["value"] == old_workspace]
    assert workspace_refs
    assert any(item["suggested_target"] == str(target / "workspace") for item in workspace_refs)

    # Слишком открытые права ROOT-файла — отказ preflight.
    os.chmod(source / "secrets.key", 0o644)
    with pytest.raises(TransferPreflightError, match="permissions"):
        preflight_transfer(source, mode="single-user", user_id="u1")
    os.chmod(source / "secrets.key", 0o600)

    root_out = tmp_path / "offline" / "secrets.key"
    report = transfer_space(
        source,
        target,
        mode="single-user",
        user_id="u1",
        root_out=root_out,
    )
    assert report.verified
    assert report.root_export == str(root_out)
    assert stat.S_IMODE(root_out.stat().st_mode) == 0o600
    assert root_out.read_bytes() == (source / "secrets.key").read_bytes()
    # ROOT не попал в data-root и не перечислен в data-manifest.
    assert not (target / "secrets.key").exists()
    manifest = json.loads(Path(report.manifest_path).read_text(encoding="utf-8"))
    assert manifest["mode"] == "single-user"
    assert manifest["root_key_count"] == 1
    assert all(entry["path"] != "secrets.key" for entry in manifest["files"])
    assert "secrets.key" in manifest["excluded"]
    assert any(item["path"] == "keys.sqlite" for item in manifest["files"])
    assert any(item["path"].startswith("conversations/") for item in manifest["files"])

    # Нет ROOT-файла на новом месте — verify отказывает fail-closed.
    with pytest.raises(TransferRootUnavailable):
        verify_transfer(
            target,
            mode="single-user",
            user_id="u1",
            manifest_path=report.manifest_path,
            root_file=target / "secrets.key",
        )

    # Неверный ROOT-файл — отказ по отпечатку ROOT.
    wrong_root = FileKeyProvider(target / "secrets.key", create=True)
    assert wrong_root.available
    os.chmod(target / "secrets.key", 0o600)
    with pytest.raises(TransferVerifyError, match="root"):
        verify_transfer(
            target,
            mode="single-user",
            user_id="u1",
            manifest_path=report.manifest_path,
            root_file=target / "secrets.key",
        )
    (target / "secrets.key").unlink()

    # ROOT переносится отдельно: кладём экспортированный файл рядом с новым root.
    shutil.copyfile(root_out, target / "secrets.key")
    os.chmod(target / "secrets.key", 0o600)
    verified = verify_transfer(
        target,
        mode="single-user",
        user_id="u1",
        manifest_path=report.manifest_path,
        root_file=target / "secrets.key",
    )
    assert verified.ok
    assert verified.chats_read == 1
    assert verified.catalog_rows == 1
    assert any(item["value"] == old_workspace for item in verified.absolute_paths)

    # Новый absolute path: реальный UserSpace открывает тот же чат и содержимое.
    space = UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(target))
    try:
        assert space.encryption is not None
        view = space.context_manager().conversation_view(context_id)
        assert view is not None
        assert view["messages"][0].content == CHAT_SECRET
        assert view["metadata"]["title"] == TITLE_SECRET
        # Старый absolute path сохранился в метаданных, но чтение работает.
        assert view["metadata"]["workspace"] == old_workspace
    finally:
        asyncio.run(space.close())

    # Потеря ROOT-файла после переноса — fail-closed и в workflow, и в UserSpace.
    (target / "secrets.key").unlink()
    with pytest.raises(TransferRootUnavailable):
        verify_transfer(
            target,
            mode="single-user",
            user_id="u1",
            manifest_path=report.manifest_path,
            root_file=target / "secrets.key",
        )
    with pytest.raises(EncryptionUnavailable):
        UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(target))


def test_multi_user_transfer_requires_all_old_roots_and_reopens_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _protected_env(monkeypatch)
    key_a = Fernet.generate_key().decode()
    key_b = Fernet.generate_key().decode()
    monkeypatch.setenv("GRID_SECRETS_KEY", key_a)
    deployment = _deployment(tmp_path)
    source = tmp_path / "old" / "space"

    space = UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(source))
    try:
        assert space.encryption is not None
        chat_old = _write_chat(space, text=CHAT_SECRET, title=TITLE_SECRET)
    finally:
        asyncio.run(space.close())

    # Ротация: активный ROOT теперь B, старый A остаётся для чтения истории.
    monkeypatch.setenv("GRID_SECRETS_KEY", f"{key_b},{key_a}")
    space = UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(source))
    try:
        assert space.encryption is not None
        space.encryption.keyring.rotate("u1", "chat", chat_old)
        chat_new = _write_chat(space, text=CHAT_SECRET_2, title=TITLE_SECRET_2)
    finally:
        asyncio.run(space.close())
    assert not (source / "secrets.key").exists()

    full_env = {"GRID_SECRETS_KEY": f"{key_b},{key_a}"}
    target = tmp_path / "new" / "space"
    preflight = preflight_transfer(
        source,
        mode="multi-user",
        user_id="u1",
        target_root=target,
        environ=full_env,
    )
    assert preflight.ok
    assert preflight.root_key_count == 2
    assert preflight.conversation_count == 2
    assert preflight.keyring_retired >= 1

    # Без старого ключа A ни preflight, ни перенос не проходят.
    only_new = {"GRID_SECRETS_KEY": key_b}
    with pytest.raises(TransferPreflightError):
        preflight_transfer(
            source,
            mode="multi-user",
            user_id="u1",
            environ=only_new,
        )
    failed_target = tmp_path / "bad-target"
    with pytest.raises(TransferPreflightError):
        transfer_space(
            source,
            failed_target,
            mode="multi-user",
            user_id="u1",
            environ=only_new,
        )
    assert not failed_target.exists()

    # Нет ROOT вообще (пустое окружение) — fail-closed.
    with pytest.raises(TransferRootUnavailable):
        preflight_transfer(source, mode="multi-user", user_id="u1", environ={})

    report = transfer_space(
        source,
        target,
        mode="multi-user",
        user_id="u1",
        environ=full_env,
    )
    assert report.verified
    assert report.root_export is None
    assert not (target / "secrets.key").exists()
    manifest = json.loads(Path(report.manifest_path).read_text(encoding="utf-8"))
    assert manifest["mode"] == "multi-user"
    assert manifest["root_key_count"] == 2
    assert len(manifest["root_fingerprints"]) == 2
    assert all(entry["path"] != "secrets.key" for entry in manifest["files"])

    verified = verify_transfer(
        target,
        mode="multi-user",
        user_id="u1",
        manifest_path=report.manifest_path,
        environ=full_env,
    )
    assert verified.ok
    assert verified.chats_read == 2
    assert verified.catalog_rows == 2
    assert verified.keyring_retired >= 1

    # Только новый ключ B: verify отказывает — не хватает старого ключа A.
    with pytest.raises(TransferVerifyError, match="root"):
        verify_transfer(
            target,
            mode="multi-user",
            user_id="u1",
            manifest_path=report.manifest_path,
            environ=only_new,
        )

    # Новый absolute path: оба чата открываются с полным набором старых ключей.
    monkeypatch.setenv("GRID_SECRETS_KEY", f"{key_b},{key_a}")
    space = UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(target))
    try:
        manager = space.context_manager()
        view_old = manager.conversation_view(chat_old)
        view_new = manager.conversation_view(chat_new)
        assert view_old is not None and view_new is not None
        assert view_old["messages"][0].content == CHAT_SECRET
        assert view_old["metadata"]["title"] == TITLE_SECRET
        assert view_new["messages"][0].content == CHAT_SECRET_2
        assert view_new["metadata"]["title"] == TITLE_SECRET_2
    finally:
        asyncio.run(space.close())

    # Потерянный старый ключ: UserSpace не читает старый чат (fail-closed).
    monkeypatch.setenv("GRID_SECRETS_KEY", key_b)
    broken = UserSpace(deployment, user_id="u1", layout=SpaceLayout.under(target))
    try:
        unavailable = broken.context_manager().conversation_view(chat_old)
        # Хранилище не подменяет ciphertext plaintext и сохраняет нечитаемый файл.
        assert not unavailable or not unavailable.get("messages")
        assert (target / "conversations" / f"{chat_old}.grc.unreadable").is_file()
    finally:
        asyncio.run(broken.close())


def test_preflight_requires_mandatory_keys_and_conversations_manifest(tmp_path: Path) -> None:
    source = tmp_path / "space"
    source.mkdir()
    FileKeyProvider(source / "secrets.key", create=True)

    with pytest.raises(TransferPreflightError, match="keys.sqlite"):
        preflight_transfer(source, mode="single-user", user_id="u1")

    keyring = Keyring(source / "keys.sqlite", FileKeyProvider(source / "secrets.key"))
    keyring.close()

    # Каталог разговоров без manifest.json не загрузится ConversationStore —
    # preflight обязан отказать до переноса.
    (source / "conversations").mkdir()
    with pytest.raises(TransferPreflightError, match="manifest"):
        preflight_transfer(source, mode="single-user", user_id="u1")


def test_sqlite_online_backup_captures_wal_without_copying_sidecars(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    destination_dir = tmp_path / "destination"
    source_dir.mkdir()
    destination_dir.mkdir()
    database = source_dir / "live.sqlite"

    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE items (value TEXT NOT NULL)")
        connection.execute("INSERT INTO items (value) VALUES ('committed-in-wal')")
        connection.commit()
        wal_path = Path(str(database) + "-wal")
        assert wal_path.is_file() and wal_path.stat().st_size > 0
        # Сырой cp основного файла потерял бы строку: она ещё только в WAL.
        assert b"committed-in-wal" not in database.read_bytes()

        snapshot = destination_dir / "live.sqlite"
        snapshot_sqlite(database, snapshot)

        check = sqlite3.connect(snapshot)
        try:
            rows = check.execute("SELECT value FROM items").fetchall()
            integrity = check.execute("PRAGMA integrity_check").fetchone()
        finally:
            check.close()
        assert rows == [("committed-in-wal",)]
        assert integrity == ("ok",)
        assert not Path(str(snapshot) + "-wal").exists()
        assert not Path(str(snapshot) + "-shm").exists()
    finally:
        connection.close()


def test_cli_preflight_without_root_fails_closed_with_exit_code_3(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "space"
    source.mkdir()
    FileKeyProvider(source / "secrets.key", create=True)
    Keyring(source / "keys.sqlite", FileKeyProvider(source / "secrets.key")).close()
    # При валидном keyring отсутствие отдельно переданного ROOT должно дать
    # именно код недоступности ключа, а не общую ошибку повреждённых данных.
    code = crypto_cli_main(
        [
            "preflight",
            "--source",
            str(source),
            "--mode",
            "single-user",
            "--user",
            "u1",
            "--root-file",
            str(tmp_path / "missing-secrets.key"),
        ],
        environ={},
    )
    captured = capsys.readouterr()
    assert code == 3
    assert "root" in captured.err.lower()


def test_transfer_aborts_if_source_changes_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Даже online SQLite backup не даёт права смешать разные моменты записи."""
    import core.crypto.transfer as transfer_module

    source = tmp_path / "source"
    source.mkdir()
    FileKeyProvider(source / "secrets.key", create=True)
    Keyring(source / "keys.sqlite", FileKeyProvider(source / "secrets.key")).close()
    (source / "conversations").mkdir()
    (source / "conversations" / "manifest.json").write_text("{}", encoding="utf-8")
    (source / "note.txt").write_text("before", encoding="utf-8")

    real_verify = transfer_module._verify_target_content

    def verify_then_change_source(*args, **kwargs):
        result = real_verify(*args, **kwargs)
        (source / "note.txt").write_text("after", encoding="utf-8")
        return result

    monkeypatch.setattr(transfer_module, "_verify_target_content", verify_then_change_source)
    target = tmp_path / "target"
    root_out = tmp_path / "offline" / "secrets.key"
    with pytest.raises(TransferError, match="source changed"):
        transfer_space(
            source,
            target,
            mode="single-user",
            user_id="u1",
            root_out=root_out,
        )
    assert not target.exists()
    assert not root_out.exists()
    assert not Path(f"{target}.transfer-manifest.json").exists()
    # Источник не откатывается и не повреждается: это новая запись пользователя.
    assert (source / "note.txt").read_text(encoding="utf-8") == "after"
