"""Безопасные ошибки криптоядра GRID.

Сообщения ошибок НЕ содержат открытый текст, ключи, DEK, nonce и прочий
ключевой материал: они безопасны для логов и ответов API.

Иерархия разделяет случаи, важные для fail-closed и адаптеров:
- ``KeyProviderError`` / ``RootKeyUnavailable`` — нет корневого ключа (ROOT);
- ``KeyMissing`` / ``KeyDestroyed`` — нет нужного DEK или он уничтожен;
- ``EnvelopeFormatError`` / ``UnsupportedVersion`` / ``UnsupportedSuite`` —
  неизвестный/повреждённый формат конверта;
- ``EnvelopeBindingError`` — конверт относится к другому контексту
  (пользователь/чат/запись/поле/стор);
- ``EnvelopeDecryptError`` — провал аутентификации AEAD (подмена или чужой ключ).
"""

from __future__ import annotations


class CryptoError(RuntimeError):
    """Базовый класс ошибок криптоядра."""


class TlvError(CryptoError):
    """Некорректная каноническая TLV-сериализация."""


class KeyProviderError(CryptoError):
    """Ошибка источника корневого ключа."""


class RootKeyUnavailable(KeyProviderError):
    """Корневой ключ (ROOT) не задан или недоступен — fail-closed."""


class KeyringError(CryptoError):
    """Ошибка хранилища ключей (keyring)."""


class KeyMissing(KeyringError):
    """Нужный ключ отсутствует в keyring."""


class KeyDestroyed(KeyMissing):
    """Ключ уничтожен (crypto-shred): расшифровка запрещена."""


class KeyringDecryptError(KeyringError):
    """Не удалось развернуть DEK: не тот ROOT или повреждённая запись keyring."""


class EnvelopeError(CryptoError):
    """Ошибка конверта GRC2."""


class EnvelopeFormatError(EnvelopeError):
    """Повреждённый или недопустимый заголовок/конверт."""


class UnsupportedVersion(EnvelopeFormatError):
    """Неизвестная версия формата конверта."""


class UnsupportedSuite(EnvelopeFormatError):
    """Неизвестный или запрещённый набор алгоритмов (suite_id)."""


class EnvelopeBindingError(EnvelopeError):
    """Заголовок конверта не совпадает с ожидаемым контекстом чтения."""


class EnvelopeDecryptError(EnvelopeError):
    """Провал аутентификации AES-256-GCM: подмена или неверный ключ."""
