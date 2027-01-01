"""Единый источник дефолтов: зеркало, deploy-каталог, .env.example и overrides."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
import yaml

from core import user_config
from core.config import sources
from core.config.config import Config

ROOT = Path(__file__).resolve().parents[1]


def test_mirror_grid_config_matches_canonical_sources():
    checks = {item["check"]: item for item in sources.check(ROOT)}
    assert checks["mirror.canonical"]["ok"], checks["mirror.canonical"]["detail"]
    # Зеркало уже синхронизировано: повторная сборка ничего не меняет.
    assert sources.sync_mirror(ROOT) == []


def test_deploy_routing_is_derived_from_main_with_host_only_removed():
    checks = {item["check"]: item for item in sources.check(ROOT)}
    assert checks["deploy.routing"]["ok"], checks["deploy.routing"]["detail"]

    main = yaml.safe_load((ROOT / "routing.yaml").read_text(encoding="utf-8"))
    derived = sources.derive_deploy_document(main)
    assert set(derived["routing"]["systems"]) == set(main["routing"]["systems"]) - sources.HOST_ONLY_SYSTEMS
    assert derived["providers_file"] == "../catalog/providers.yaml"
    assert derived["routing"]["systems"]["engineering"]["config"] == "../examples/coder/config.yaml"


def test_env_example_declares_every_provider_key():
    checks = {item["check"]: item for item in sources.check(ROOT)}
    assert checks["env.example"]["ok"], checks["env.example"]["detail"]

    providers = yaml.safe_load((ROOT / "catalog" / "providers.yaml").read_text(encoding="utf-8"))
    declared = sources.env_example_assignments((ROOT / ".env.example").read_text(encoding="utf-8"))
    for key in sources.provider_env_keys(providers):
        assert key in declared


@pytest.fixture
def fake_checkout(tmp_path, monkeypatch):
    """Временный checkout с дефолтами и отдельным слоем оператора."""
    repo = tmp_path / "repo"
    (repo / "catalog").mkdir(parents=True)
    (repo / "examples" / "main").mkdir(parents=True)
    (repo / "catalog" / "providers.yaml").write_text(textwrap.dedent("""
        version: 1
        providers:
          opencode:
            name: opencode
            base_url: https://opencode.example/v1
            api_key_env: OPENCODE_API_KEY
          alt:
            name: alt
            base_url: https://alt.example/v1
            api_key_env: ALT_API_KEY
    """), encoding="utf-8")
    (repo / "catalog" / "models.yaml").write_text(textwrap.dedent("""
        models:
          main-model:
            name: model-a
            provider: opencode
          alt-model:
            name: model-b
            provider: alt
    """), encoding="utf-8")
    (repo / "examples" / "main" / "config.yaml").write_text(textwrap.dedent("""
        providers:
          use: [opencode]
        models:
          use: [main-model]
        agents:
          main:
            name: Main
            model: main-model
            description: default
    """), encoding="utf-8")

    monkeypatch.setattr(user_config, "PROJECT_ROOT", repo)
    monkeypatch.setenv(user_config.ENV_DIR, str(tmp_path / "layer"))
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_test")
    monkeypatch.setenv("ALT_API_KEY", "alt_test")
    return repo


def test_user_layer_overrides_checkout_default(fake_checkout):
    config_path = fake_checkout / "examples" / "main" / "config.yaml"
    user_config.write_text(config_path, textwrap.dedent("""
        providers:
          use: [alt]
        models:
          use: [alt-model]
        agents:
          main:
            name: Main
            model: alt-model
            description: layer
    """))
    config = Config(str(config_path))
    assert config.config.agents["main"].description == "layer"
    assert "alt-model" in config.config.models
    assert "main-model" not in config.config.models


def test_explicit_registry_file_wins_over_environment_and_discovery(fake_checkout, tmp_path, monkeypatch):
    explicit = tmp_path / "explicit-providers.yaml"
    explicit.write_text(textwrap.dedent("""
        providers:
          opencode:
            name: opencode
            base_url: https://explicit.example/v1
            api_key_env: OPENCODE_API_KEY
    """), encoding="utf-8")
    env_file = tmp_path / "env-providers.yaml"
    env_file.write_text(textwrap.dedent("""
        providers:
          opencode:
            name: opencode
            base_url: https://env.example/v1
            api_key_env: OPENCODE_API_KEY
    """), encoding="utf-8")
    monkeypatch.setenv("GRID_PROVIDERS_FILE", str(env_file))

    config_path = fake_checkout / "examples" / "main" / "explicit.yaml"
    config_path.write_text(textwrap.dedent(f"""
        providers_file: {explicit}
        models_file: {fake_checkout / 'catalog' / 'models.yaml'}
        providers:
          use: [opencode]
        models:
          use: [main-model]
        agents:
          main:
            name: Main
            model: main-model
            description: explicit
    """), encoding="utf-8")
    config = Config(str(config_path))
    assert config.config.providers["opencode"].base_url == "https://explicit.example/v1"
