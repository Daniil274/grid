"""Защищённый (GRC2) режим хранения: настройки и композиция на пространство.

Модуль — единственное место, где читаются env-флаги protected-режима и где
создаётся единый ``KeyProvider``/``Keyring``/``EnvelopeCodec`` для одного
пользовательского пространства (``web_chat.space.UserSpace`` и
``core.crypto.migrate``/``cli``).

Env:
- ``GRID_ENCRYPTION_MODE=protected`` — включить GRC2 (иначе legacy-режим,
  совместимый с прежним поведением).
- ``GRID_ENCRYPTION_REQUIRED=1`` — требовать защищённый режим: запуск без
  ROOT или в legacy-режиме отклоняется (fail-closed).
- ``GRID_ENCRYPTION_LEGACY_READ=1`` — явное окно чтения legacy (GRC1/plaintext)
  на время миграции. По умолчанию legacy-файлы в protected-режиме читать
  нельзя (``DowngradeError`` у разговоров).
- ``GRID_ENCRYPTION_KEYRING`` — путь к ``keys.sqlite`` (по умолчанию
  ``<root>/keys.sqlite`` рядом с разговорами пространства).

Корень ключа (ROOT):
- multi-user: ``GRID_SECRETS_KEY`` (EnvKeyProvider);
- single-user: ``records/secrets.key`` (FileKeyProvider, 0600), создаётся
  ``web_chat.vault.local_vault``.

Без ROOT protected-режим fail-closed: ``build_space_encryption`` бросает
``EncryptionUnavailable``, а адаптеры отказываются писать plaintext.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from core.crypto import EnvelopeCodec, KeyProvider, Keyring, resolve_key_provider

MODE_ENV = "GRID_ENCRYPTION_MODE"
REQUIRED_ENV = "GRID_ENCRYPTION_REQUIRED"
LEGACY_READ_ENV = "GRID_ENCRYPTION_LEGACY_READ"
KEYRING_ENV = "GRID_ENCRYPTION_KEYRING"
ALLOW_TIMELINE_ENV = "GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE"

PROTECTED = "protected"
LEGACY = "legacy"

_TRUTHY = {"1", "true", "yes", "on"}


class EncryptionUnavailable(RuntimeError):
    """Protected-режим затребован, но не может быть обеспечен (нет ROOT)."""


#: Полный перечень runtime-путей, которые остаются plaintext-by-design и в
#: protected-режиме. Любой путь вне этого списка обязан быть зашифрован;
#: неподдерживаемое не выдаётся за защищённое (см. docs/ru/maintenance.md#шифрование-и-ключи).
PLAINTEXT_BY_DESIGN = (
    ("timeline", "глобальный ExecutionTracer не привязан к владельцу; в required-режиме "
                 f"не подключается без {ALLOW_TIMELINE_ENV}=1"),
    ("checkpoints", "shadow-git снимки рабочей папки; холодные архивы только opt-in"),
    ("trash", "удалённые chat/project spaces хранятся в trash до TRASH_SECONDS"),
    ("exports", "явная выгрузка чата/проекта в ответе API и файлах экспорта"),
    ("workspace_uploads", "живая рабочая папка и uploads; ColdBlobStore/ChunkedBlobCodec opt-in"),
    ("agents", "agents.json — личные агенты пользователя (конфигурация, не переписка)"),
    ("systems", "systems.json и built_systems — пользовательские системы"),
    ("projects", "projects.json и tracker проектов"),
    ("logs", "logs/ — журналы ходов и agent_sessions.db вне codec-полей"),
    ("legacy_rows", "legacy-строки memory/trace/sessions читаются явно, in-place миграции нет"),
    ("shares", "protected ShareStore мигрирует legacy-файлы при открытии; отдельного CLI нет"),
    ("search", "производный индекс: protected-профиль перестраивается, in-place миграции нет"),
)


def timeline_plaintext_allowed(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Разрешён ли plaintext timeline в protected+required режиме (явный opt-in)."""
    env = os.environ if environ is None else environ
    return _flag(env.get(ALLOW_TIMELINE_ENV))


def legacy_plaintext_artifacts(conversations_path: Path) -> list[Path]:
    """Legacy single-file plaintext артефакты рядом с conversations_path.

    ``conversations.json`` и его хвосты (``*.migrated-*``, ``*.migrating``)
    содержат переписку открытым текстом; в required-режиме они должны быть
    обработаны миграцией до старта, а не тихо переноситься на живых данных.
    """
    persist = Path(conversations_path)
    found: list[Path] = []
    if persist.is_file() and not persist.is_symlink():
        found.append(persist)
    for pattern in (persist.name + ".migrated-*", persist.name + ".migrating"):
        found.extend(
            path for path in sorted(persist.parent.glob(pattern))
            if path.is_file() and not path.is_symlink()
        )
    return found


def _flag(value: object) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


@dataclass(frozen=True)
class EncryptionSettings:
    """Флаги защищённого режима, прочитанные из окружения."""

    mode: str = LEGACY
    required: bool = False
    legacy_read: bool = False
    keyring_path: Optional[Path] = None

    @property
    def protected(self) -> bool:
        return self.mode == PROTECTED

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "EncryptionSettings":
        env = os.environ if environ is None else environ
        raw_mode = str(env.get(MODE_ENV, "")).strip().lower()
        mode = PROTECTED if raw_mode == PROTECTED else LEGACY
        keyring_raw = str(env.get(KEYRING_ENV, "")).strip()
        keyring_path = Path(keyring_raw) if keyring_raw else None
        return cls(
            mode=mode,
            required=_flag(env.get(REQUIRED_ENV)),
            legacy_read=_flag(env.get(LEGACY_READ_ENV)),
            keyring_path=keyring_path,
        )

    def validate(self) -> None:
        """Fail-closed проверка согласованности флагов."""
        if self.required and not self.protected:
            raise EncryptionUnavailable(
                f"{REQUIRED_ENV}=1 requires {MODE_ENV}={PROTECTED}"
            )


@dataclass
class SpaceEncryption:
    """Единый набор ключей/кодеков одного пользовательского пространства."""

    user_id: str
    root: Path
    settings: EncryptionSettings
    provider: KeyProvider
    keyring: Keyring
    chat_codec: EnvelopeCodec
    store_codec: EnvelopeCodec

    def close(self) -> None:
        try:
            self.keyring.close()
        except Exception:  # noqa: BLE001 - закрытие не должно ронять сервер
            pass


def build_space_encryption(
    *,
    user_id: str,
    root: Path,
    environ: Optional[Mapping[str, str]] = None,
    settings: Optional[EncryptionSettings] = None,
    secrets_path: Optional[Path] = None,
) -> Optional[SpaceEncryption]:
    """Создать единый KeyProvider/Keyring/EnvelopeCodec для пространства.

    Возвращает ``None`` в legacy-режиме (поведение по умолчанию прежнее).
    В protected-режиме без ROOT — ``EncryptionUnavailable`` (fail-closed).
    """
    env = os.environ if environ is None else environ
    resolved = settings or EncryptionSettings.from_env(env)
    resolved.validate()
    if not resolved.protected:
        return None

    root = Path(root)
    # Файл ROOT single-user создаёт local_vault в каталоге записей
    # (settings.logs_directory), поэтому путь передаётся явно и не обязан
    # совпадать с каталогом разговоров.
    key_file = Path(secrets_path) if secrets_path is not None else (root / "secrets.key")
    provider = resolve_key_provider(env, key_file, create_file=False)
    if not provider.available:
        raise EncryptionUnavailable(
            "Protected mode requires a root key: set GRID_SECRETS_KEY or "
            f"provide {key_file}"
        )
    keyring_path = resolved.keyring_path or (root / "keys.sqlite")
    keyring = Keyring(keyring_path, provider)
    return SpaceEncryption(
        user_id=user_id,
        root=root,
        settings=resolved,
        provider=provider,
        keyring=keyring,
        chat_codec=EnvelopeCodec(keyring, user_id=user_id, scope="chat"),
        store_codec=EnvelopeCodec(keyring, user_id=user_id, scope="store"),
    )
