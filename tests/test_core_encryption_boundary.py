"""Граница шифрования: общие настройки в core без зависимости от web_chat.

Проверяем, что перенесённая часть (настройки protected-режима и timeline
guard) импортируется без ``web_chat``, а прежний API ``web_chat.encryption``
остаётся совместимым (те же объекты и поведение).
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.crypto import settings as crypto_settings
from core.crypto.settings import EncryptionSettings, EncryptionUnavailable


def test_core_crypto_settings_imports_without_web_chat(tmp_path):
    """Модуль настроек ядра работает при заблокированном пакете web_chat."""
    code = (
        "import sys\n"
        "class BlockWebChat:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'web_chat' or fullname.startswith('web_chat.'):\n"
        "            raise ImportError('web_chat blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, BlockWebChat())\n"
        "from core.crypto.settings import (\n"
        "    EncryptionSettings, PLAINTEXT_BY_DESIGN, timeline_plaintext_allowed,\n"
        ")\n"
        "assert EncryptionSettings.from_env({'GRID_ENCRYPTION_MODE': 'protected'}).protected\n"
        "assert timeline_plaintext_allowed({'GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE': '1'})\n"
        "assert PLAINTEXT_BY_DESIGN\n"
        "print('ok')\n"
    )
    env = dict(os.environ)
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("ok")


def test_core_has_no_web_chat_imports_including_lazy_ones():
    """Ядро не импортирует web_chat даже внутри функций (tracing, agent_factory)."""
    core_root = Path(__file__).resolve().parents[1] / "src" / "grid" / "core"
    offenders = []
    for path in sorted(core_root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "web_chat":
                offenders.append(f"{path.relative_to(core_root)}:{node.lineno}")
            elif isinstance(node, ast.Import):
                if any(alias.name.split(".")[0] == "web_chat" for alias in node.names):
                    offenders.append(f"{path.relative_to(core_root)}:{node.lineno}")
    assert offenders == []


def test_settings_env_parsing_and_validation():
    settings = EncryptionSettings.from_env({})
    assert not settings.protected
    assert settings.mode == crypto_settings.LEGACY
    assert settings.required is False
    assert settings.legacy_read is False
    assert settings.keyring_path is None

    settings = EncryptionSettings.from_env(
        {
            "GRID_ENCRYPTION_MODE": " PROtected ",
            "GRID_ENCRYPTION_REQUIRED": "yes",
            "GRID_ENCRYPTION_LEGACY_READ": "1",
            "GRID_ENCRYPTION_KEYRING": "/tmp/keys.sqlite",
        }
    )
    assert settings.protected
    assert settings.required
    assert settings.legacy_read
    assert settings.keyring_path == Path("/tmp/keys.sqlite")
    settings.validate()

    with pytest.raises(EncryptionUnavailable):
        EncryptionSettings(required=True).validate()


def test_timeline_guard_and_legacy_artifacts(tmp_path):
    assert not crypto_settings.timeline_plaintext_allowed({})
    assert crypto_settings.timeline_plaintext_allowed(
        {"GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE": "true"}
    )

    conversations = tmp_path / "conversations.json"
    conversations.write_text("[]", encoding="utf-8")
    migrated = tmp_path / "conversations.json.migrated-1"
    migrated.write_text("[]", encoding="utf-8")
    (tmp_path / "conversations.json.migrating").write_text("", encoding="utf-8")
    assert crypto_settings.legacy_plaintext_artifacts(conversations) == [
        conversations,
        migrated,
        tmp_path / "conversations.json.migrating",
    ]


def test_web_chat_encryption_reexports_old_api():
    from web_chat import encryption

    assert encryption.EncryptionSettings is crypto_settings.EncryptionSettings
    assert encryption.EncryptionUnavailable is crypto_settings.EncryptionUnavailable
    assert encryption.timeline_plaintext_allowed is crypto_settings.timeline_plaintext_allowed
    assert encryption.legacy_plaintext_artifacts is crypto_settings.legacy_plaintext_artifacts
    assert encryption.PLAINTEXT_BY_DESIGN == crypto_settings.PLAINTEXT_BY_DESIGN
    assert encryption.MODE_ENV == crypto_settings.MODE_ENV
    assert encryption.REQUIRED_ENV == crypto_settings.REQUIRED_ENV
    assert encryption.LEGACY_READ_ENV == crypto_settings.LEGACY_READ_ENV
    assert encryption.KEYRING_ENV == crypto_settings.KEYRING_ENV
    assert encryption.ALLOW_TIMELINE_ENV == crypto_settings.ALLOW_TIMELINE_ENV
    assert encryption.PROTECTED == crypto_settings.PROTECTED
    assert encryption.LEGACY == crypto_settings.LEGACY
