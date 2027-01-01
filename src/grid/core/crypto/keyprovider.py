"""Единый источник корневого ключа (ROOT) и производных KEK.

Провайдеры:
- ``EnvKeyProvider`` — ``GRID_SECRETS_KEY`` (список ключей через запятую,
  первый активный, остальные для чтения после ротации);
- ``FileKeyProvider`` — файл ключа single-user (``records/secrets.key``, 0600);
- ``StaticKeyProvider`` — явный ключ/ключи (тесты, адаптер к KMS/HSM).

ROOT всегда 256 бит. Из него через HKDF-SHA256 выводятся:
- отпечаток ``root_fingerprint`` (16 байт) — проверка «тот ли ROOT»;
- per-user KEK ``derive_user_kek(ROOT, user_id)`` — обёртка DEK.

Без доступного ROOT провайдер не отдаёт ключ: ``root_keys()`` бросает
``RootKeyUnavailable`` (fail-closed). Никаких «тихих» деградаций до plaintext.
"""

from __future__ import annotations

import base64
import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Mapping, Optional, Sequence, Tuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .errors import KeyProviderError, RootKeyUnavailable

SECRETS_KEY_ENV = "GRID_SECRETS_KEY"

ROOT_KEY_BYTES = 32
ROOT_FP_BYTES = 16
USER_KEK_BYTES = 32

_ROOT_INFO = b"grid:root:v2"
_ROOT_FP_INFO = b"grid:root-fp:v2"
_USER_KEK_INFO = b"grid:user-keks/v2"


def _validate_root(key: bytes) -> bytes:
    if not isinstance(key, (bytes, bytearray, memoryview)):
        raise KeyProviderError("root key must be bytes")
    raw = bytes(key)
    if len(raw) != ROOT_KEY_BYTES:
        raise KeyProviderError("root key must be 32 bytes")
    return raw


def _secret_material(secret: str) -> bytes:
    """Сырые байты секрета: base64url (как Fernet-ключ) либо буквальный UTF-8."""
    if not isinstance(secret, str):
        raise KeyProviderError("secret must be a string")
    try:
        return base64.b64decode(secret.encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeEncodeError):
        return secret.encode("utf-8")


def _derive_root(secret: str) -> bytes:
    material = _secret_material(secret)
    return HKDF(algorithm=hashes.SHA256(), length=ROOT_KEY_BYTES, salt=None, info=_ROOT_INFO).derive(material)


def root_fingerprint(root_key: bytes) -> bytes:
    """16-байтный отпечаток ROOT для проверки совместимости keyring/бэкапа."""
    raw = _validate_root(root_key)
    return HKDF(algorithm=hashes.SHA256(), length=ROOT_FP_BYTES, salt=None, info=_ROOT_FP_INFO).derive(raw)


def derive_user_kek(root_key: bytes, user_id: str) -> bytes:
    """Per-user KEK из ROOT и ``user_id`` (HKDF-SHA256, salt=user_id)."""
    raw = _validate_root(root_key)
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id must be a non-empty string")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=USER_KEK_BYTES,
        salt=user_id.encode("utf-8"),
        info=_USER_KEK_INFO,
    ).derive(raw)


class KeyProvider(ABC):
    """Абстрактный источник ROOT-ключей (активный первым)."""

    @abstractmethod
    def root_keys(self) -> Tuple[bytes, ...]:
        """Вернуть корневые ключи (активный первым) или бросить ``RootKeyUnavailable``."""

    @property
    def available(self) -> bool:
        try:
            return bool(self.root_keys())
        except RootKeyUnavailable:
            return False

    @property
    def root_key(self) -> bytes:
        keys = self.root_keys()
        if not keys:
            raise RootKeyUnavailable("no root key available")
        return keys[0]

    @property
    def fingerprint(self) -> bytes:
        return root_fingerprint(self.root_key)


class EnvKeyProvider(KeyProvider):
    """ROOT из переменной окружения (по умолчанию ``GRID_SECRETS_KEY``)."""

    def __init__(self, environ: Optional[Mapping[str, str]] = None, var: str = SECRETS_KEY_ENV) -> None:
        self._environ = environ
        self._var = var

    def root_keys(self) -> Tuple[bytes, ...]:
        source = self._environ if self._environ is not None else os.environ
        raw = source.get(self._var, "")
        secrets = [part.strip() for part in raw.split(",") if part.strip()]
        if not secrets:
            raise RootKeyUnavailable(f"{self._var} is not set")
        return tuple(_derive_root(secret) for secret in secrets)


class StaticKeyProvider(KeyProvider):
    """Явные ROOT-ключи (32 байта каждый, первый активный)."""

    def __init__(self, *keys: bytes) -> None:
        if not keys:
            raise KeyProviderError("at least one root key is required")
        self._keys = tuple(_validate_root(key) for key in keys)

    @classmethod
    def generate(cls, count: int = 1) -> "StaticKeyProvider":
        if count < 1:
            raise ValueError("count must be >= 1")
        return cls(*(os.urandom(ROOT_KEY_BYTES) for _ in range(count)))

    def root_keys(self) -> Tuple[bytes, ...]:
        return self._keys


class FileKeyProvider(KeyProvider):
    """ROOT из файла (single-user ``records/secrets.key``).

    Файл содержит один ключ (base64url) либо список через запятую: первый
    активный, остальные — для чтения после ротации. Если ``create=True`` и
    файла нет, он создаётся с правами 0600 и случайным 256-бит ключом.
    """

    def __init__(self, path: Path, *, create: bool = False) -> None:
        self.path = Path(path)
        if create and not self.path.exists():
            self._create_file()

    def _create_file(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        key = base64.urlsafe_b64encode(os.urandom(ROOT_KEY_BYTES)).decode("ascii")
        with os.fdopen(descriptor, "w", encoding="utf-8") as out:
            out.write(key)

    def root_keys(self) -> Tuple[bytes, ...]:
        if not self.path.is_file():
            raise RootKeyUnavailable(f"root key file is missing: {self.path.name}")
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RootKeyUnavailable("root key file cannot be read") from exc
        secrets = [part.strip() for part in raw.split(",") if part.strip()]
        if not secrets:
            raise RootKeyUnavailable("root key file is empty")
        return tuple(_derive_root(secret) for secret in secrets)


def resolve_key_provider(
    environ: Optional[Mapping[str, str]] = None,
    secrets_path: Optional[Path] = None,
    *,
    create_file: bool = False,
) -> KeyProvider:
    """Выбрать провайдер: env, иначе файл; если оба недоступны — вернуть
    недоступный ``EnvKeyProvider`` (операция шифрования упадёт fail-closed).
    """
    env = EnvKeyProvider(environ)
    if env.available:
        return env
    if secrets_path is not None:
        file_provider = FileKeyProvider(secrets_path, create=create_file)
        if file_provider.available:
            return file_provider
    return env
