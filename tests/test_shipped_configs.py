"""Every shipped config loads: a bad model key cannot be committed again.

``glm-opencode`` reached ``main`` in a commit even though no catalog ever
defined it, and nothing noticed until the next server start: the config was
valid YAML, just not a valid system. These tests are that notice - they run in
the suite, not on the operator's machine at 9 a.m.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def shipped_systems():
    return sorted((ROOT / "examples").glob("*/config.yaml"))


@pytest.mark.parametrize("path", shipped_systems(), ids=lambda path: path.parent.name)
def test_a_shipped_system_config_loads(path):
    from core.config.config import Config

    config = Config(str(path))
    assert config.config.agents, f"{path} names no agent"
    for key, model in config.config.models.items():
        assert model.provider in config.config.providers, (
            f"{path}: model '{key}' runs on unknown provider '{model.provider}'"
        )


@pytest.mark.parametrize("name", ["routing.yaml", "deploy/routing.yaml"])
def test_a_shipped_catalog_loads(name):
    from core.config.config import Config

    path = ROOT / name
    if not path.is_file():  # pragma: no cover - a checkout without the deploy catalog
        pytest.skip(f"{name} is not part of this checkout")
    config = Config(str(path))
    systems = config.config.routing.systems or {}
    default = config.config.routing.default_system
    assert default in systems, f"{name}: default system '{default}' is not in the catalog"
    for key, system in systems.items():
        config_path = Path(system.config)
        if not config_path.is_absolute():
            config_path = path.parent / config_path
        assert config_path.is_file(), f"{name}: system '{key}' points at a missing config"
