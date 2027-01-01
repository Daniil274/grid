"""Настройки защищённого (GRC2) режима и общие guard-функции.

Общая часть, которую используют и ядро (``core.tracing.config``,
``core.agent_factory``), и хост (``web_chat.encryption``). Не зависит от
``web_chat``; ``web_chat.encryption`` реэкспортирует эти имена для
совместимости прежнего API.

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
- ``GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE=1`` — явный opt-in на plaintext
  timeline в protected+required режиме.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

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
