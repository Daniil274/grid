"""KeyProvider: единый ROOT, отпечаток, per-user KEK, fail-closed."""

import base64
import os
import stat

import pytest

from core.crypto import (
    EnvKeyProvider,
    FileKeyProvider,
    KeyProviderError,
    RootKeyUnavailable,
    StaticKeyProvider,
    derive_user_kek,
    resolve_key_provider,
    root_fingerprint,
)


def test_env_provider_derives_deterministic_32_byte_roots():
    secret = base64.urlsafe_b64encode(os.urandom(32)).decode()
    provider = EnvKeyProvider({"GRID_SECRETS_KEY": secret})
    assert provider.available is True
    roots = provider.root_keys()
    assert len(roots) == 1 and len(roots[0]) == 32
    # Тот же секрет -> тот же ROOT и отпечаток.
    again = EnvKeyProvider({"GRID_SECRETS_KEY": secret})
    assert again.root_key == provider.root_key
    assert again.fingerprint == provider.fingerprint
    assert len(provider.fingerprint) == 16


def test_env_provider_rotation_list_first_is_active():
    first = base64.urlsafe_b64encode(os.urandom(32)).decode()
    second = base64.urlsafe_b64encode(os.urandom(32)).decode()
    provider = EnvKeyProvider({"GRID_SECRETS_KEY": f"{second},{first}"})
    roots = provider.root_keys()
    assert len(roots) == 2
    assert roots[0] == EnvKeyProvider({"GRID_SECRETS_KEY": second}).root_key
    assert roots[1] == EnvKeyProvider({"GRID_SECRETS_KEY": first}).root_key
    assert provider.root_key == roots[0]


def test_env_provider_missing_or_blank_is_fail_closed():
    for env in ({}, {"GRID_SECRETS_KEY": ""}, {"GRID_SECRETS_KEY": " , "}):
        provider = EnvKeyProvider(env)
        assert provider.available is False
        with pytest.raises(RootKeyUnavailable):
            provider.root_keys()
        with pytest.raises(RootKeyUnavailable):
            _ = provider.root_key


def test_file_provider_creates_owner_only_file_and_reopens_same_root(tmp_path):
    path = tmp_path / "records" / "secrets.key"
    provider = FileKeyProvider(path, create=True)
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    root = provider.root_key
    assert len(root) == 32
    # Повторное открытие (без create) даёт тот же ROOT.
    reopened = FileKeyProvider(path)
    assert reopened.root_key == root
    assert reopened.fingerprint == provider.fingerprint


def test_file_provider_missing_or_empty_is_fail_closed(tmp_path):
    missing = FileKeyProvider(tmp_path / "nope.key")
    assert missing.available is False
    with pytest.raises(RootKeyUnavailable):
        missing.root_keys()
    empty = tmp_path / "empty.key"
    empty.write_text("")
    assert FileKeyProvider(empty).available is False


def test_static_provider_and_root_validation():
    provider = StaticKeyProvider.generate(2)
    assert len(provider.root_keys()) == 2
    assert all(len(k) == 32 for k in provider.root_keys())
    with pytest.raises(KeyProviderError):
        StaticKeyProvider(b"short")
    with pytest.raises(KeyProviderError):
        StaticKeyProvider()


def test_root_fingerprint_and_user_kek_are_separated():
    provider = StaticKeyProvider.generate()
    root = provider.root_key
    assert len(root_fingerprint(root)) == 16
    kek_a = derive_user_kek(root, "alice")
    kek_b = derive_user_kek(root, "bob")
    assert len(kek_a) == 32 and len(kek_b) == 32
    assert kek_a != kek_b
    assert kek_a == derive_user_kek(root, "alice")
    with pytest.raises(ValueError):
        derive_user_kek(root, "")
    with pytest.raises(KeyProviderError):
        derive_user_kek(b"short", "alice")


def test_resolve_key_provider_prefers_env_then_file_then_unavailable(tmp_path):
    secret = base64.urlsafe_b64encode(os.urandom(32)).decode()
    file_path = tmp_path / "secrets.key"
    FileKeyProvider(file_path, create=True)

    env_provider = resolve_key_provider({"GRID_SECRETS_KEY": secret}, file_path)
    assert isinstance(env_provider, EnvKeyProvider)
    assert env_provider.available

    file_provider = resolve_key_provider({}, file_path)
    assert isinstance(file_provider, FileKeyProvider)
    assert file_provider.available

    unavailable = resolve_key_provider({}, tmp_path / "missing.key")
    assert unavailable.available is False
    with pytest.raises(RootKeyUnavailable):
        unavailable.root_keys()
