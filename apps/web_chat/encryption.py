"""Защищённый (GRC2) режим хранения: настройки и композиция на пространство.

Модуль — точка входа хоста для protected-режима: здесь создаётся единый
``KeyProvider``/``Keyring``/``EnvelopeCodec`` для одного пользовательского
пространства (``web_chat.space.UserSpace`` и ``core.crypto.migrate``/``cli``).

Общие настройки и guard-функции живут в ``core.crypto.settings`` (чтобы ядро
не зависело от ``web_chat``); имена реэкспортированы здесь для совместимости
прежнего API.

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
from core.crypto.settings import (
    ALLOW_TIMELINE_ENV,
    KEYRING_ENV,
    LEGACY,
    LEGACY_READ_ENV,
    MODE_ENV,
    PLAINTEXT_BY_DESIGN,
    PROTECTED,
    REQUIRED_ENV,
    EncryptionSettings,
    EncryptionUnavailable,
    legacy_plaintext_artifacts,
    timeline_plaintext_allowed,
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
