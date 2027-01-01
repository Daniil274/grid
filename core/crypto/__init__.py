"""Криптоядро GRID: единый ROOT-провайдер, keyring, строгий GRC2 и кодек.

Публичный API для адаптеров:

    from core.crypto import (
        resolve_key_provider, Keyring, EnvelopeCodec, StoreType,
        EnvKeyProvider, FileKeyProvider, StaticKeyProvider,
    )

    provider = resolve_key_provider(environ=os.environ, secrets_path=...)
    keyring = Keyring(space_dir / "keys.sqlite", provider)
    codec = EnvelopeCodec(keyring, user_id=user_id, scope="chat")
    blob = codec.seal(store_type=StoreType.GRC, scope_id=chat_id,
                      record_id=None, field=None, plaintext=data, rev=rev)
    data = codec.open(blob, store_type=StoreType.GRC, scope_id=chat_id,
                      record_id=None, field=None)

Гарантии:
- все параметры расшифровки внутри заголовка GRC2 = канонический AAD
  (внешний ledger не нужен);
- привязка к user_id / scope_id / record_id / field / epoch / rev / store_type;
- неизвестные magic/version/suite/flags/key_kind — отказ;
- без ROOT или ключа — fail-closed (исключение, не plaintext);
- crypto-shred через ``Keyring.destroy`` блокирует чтение.

PQ CMS (backupcms) в этот этап не входит.
"""

from .codec import EnvelopeCodec
from .envelope import (
    AAD_VERSION,
    EXPERIMENTAL_SUITE_MAX,
    EXPERIMENTAL_SUITE_MIN,
    FLAG_NONE,
    KEY_KIND_DEK,
    MAGIC,
    NONCE_BYTES,
    SUITE_AES_256_GCM,
    VERSION,
    Header,
    StoreType,
    canon_aad,
    decode_text,
    derive_key_id,
    derive_record_key,
    encode_text,
    open_envelope,
    parse_header,
    seal_envelope,
    serialize_header,
    verify_binding,
)
from .errors import (
    CryptoError,
    EnvelopeBindingError,
    EnvelopeDecryptError,
    EnvelopeError,
    EnvelopeFormatError,
    KeyDestroyed,
    KeyMissing,
    KeyProviderError,
    KeyringDecryptError,
    KeyringError,
    RootKeyUnavailable,
    TlvError,
    UnsupportedSuite,
    UnsupportedVersion,
)
from .keyprovider import (
    ROOT_FP_BYTES,
    ROOT_KEY_BYTES,
    SECRETS_KEY_ENV,
    USER_KEK_BYTES,
    EnvKeyProvider,
    FileKeyProvider,
    KeyProvider,
    StaticKeyProvider,
    derive_user_kek,
    resolve_key_provider,
    root_fingerprint,
)
from .keyring import (
    SCOPE_CHAT,
    SCOPE_STORE,
    STATE_ACTIVE,
    STATE_DESTROYED,
    STATE_RETIRED,
    WRAP_SUITE_AES_256_GCM_KEK_V2,
    DekRecord,
    Keyring,
    wrap_aad,
)
from .settings import (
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
from .tlv import canon_tlv, parse_tlv

__all__ = [
    # ошибки
    "CryptoError",
    "TlvError",
    "KeyProviderError",
    "RootKeyUnavailable",
    "KeyringError",
    "KeyMissing",
    "KeyDestroyed",
    "KeyringDecryptError",
    "EnvelopeError",
    "EnvelopeFormatError",
    "UnsupportedVersion",
    "UnsupportedSuite",
    "EnvelopeBindingError",
    "EnvelopeDecryptError",
    # провайдеры ключей
    "KeyProvider",
    "EnvKeyProvider",
    "FileKeyProvider",
    "StaticKeyProvider",
    "resolve_key_provider",
    "root_fingerprint",
    "derive_user_kek",
    "SECRETS_KEY_ENV",
    "ROOT_KEY_BYTES",
    "ROOT_FP_BYTES",
    "USER_KEK_BYTES",
    # keyring
    "Keyring",
    "DekRecord",
    "wrap_aad",
    "SCOPE_CHAT",
    "SCOPE_STORE",
    "STATE_ACTIVE",
    "STATE_RETIRED",
    "STATE_DESTROYED",
    "WRAP_SUITE_AES_256_GCM_KEK_V2",
    # конверт
    "Header",
    "StoreType",
    "MAGIC",
    "VERSION",
    "AAD_VERSION",
    "SUITE_AES_256_GCM",
    "EXPERIMENTAL_SUITE_MIN",
    "EXPERIMENTAL_SUITE_MAX",
    "KEY_KIND_DEK",
    "FLAG_NONE",
    "NONCE_BYTES",
    "parse_header",
    "serialize_header",
    "canon_aad",
    "derive_key_id",
    "derive_record_key",
    "verify_binding",
    "seal_envelope",
    "open_envelope",
    "encode_text",
    "decode_text",
    # TLV и кодек
    "canon_tlv",
    "parse_tlv",
    "EnvelopeCodec",
    # настройки защищённого режима и guard-функции
    "MODE_ENV",
    "REQUIRED_ENV",
    "LEGACY_READ_ENV",
    "KEYRING_ENV",
    "ALLOW_TIMELINE_ENV",
    "PROTECTED",
    "LEGACY",
    "EncryptionSettings",
    "EncryptionUnavailable",
    "PLAINTEXT_BY_DESIGN",
    "timeline_plaintext_allowed",
    "legacy_plaintext_artifacts",
]
