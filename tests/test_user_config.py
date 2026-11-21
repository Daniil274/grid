"""The operator's configuration layer: it outlives whatever git does to the checkout."""

from __future__ import annotations

import textwrap

import pytest
import yaml

from core import user_config
from core.config.config import Config


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A fake checkout whose files are the shipped defaults, and its user layer beside it."""
    root = tmp_path / "repo"
    (root / "catalog").mkdir(parents=True)
    (root / "catalog" / "providers.yaml").write_text(
        textwrap.dedent(
            """
            version: 1
            providers:
              opencode:
                name: opencode
                base_url: https://opencode.example/v1
                api_key_env: OPENCODE_API_KEY
            """
        ),
        encoding="utf-8",
    )
    (root / "catalog" / "models.yaml").write_text(
        textwrap.dedent(
            """
            models:
              glm-flash:
                name: glm-5.3-flash
                provider: opencode
            """
        ),
        encoding="utf-8",
    )
    (root / "config.yaml").write_text(
        textwrap.dedent(
            """
            providers_file: catalog/providers.yaml
            models_file: catalog/models.yaml
            providers:
              use: [opencode]
            models:
              use: [glm-flash]
            agents:
              main:
                name: Main
                model: glm-flash
                description: hello
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(user_config, "PROJECT_ROOT", root)
    monkeypatch.setenv(user_config.ENV_DIR, str(tmp_path / "user"))
    monkeypatch.setenv("OPENCODE_API_KEY", "oc_sk_test")
    return root


def test_a_repository_path_maps_to_the_user_layer(project):
    user_config.adopt(project / "catalog" / "providers.yaml")
    overlay = user_config.overlay_for(project / "catalog" / "providers.yaml")
    assert overlay is not None
    assert overlay.relative_to(user_config.user_config_dir()).as_posix() == "catalog/providers.yaml"


def test_a_config_outside_the_checkout_is_already_the_operators(tmp_path, monkeypatch):
    monkeypatch.setattr(user_config, "PROJECT_ROOT", tmp_path / "repo")
    assert user_config.overlay_for(tmp_path / "elsewhere" / "config.yaml") is None


def test_the_user_layer_wins_and_a_rollback_of_the_default_cannot_reach_it(project):
    user_config.adopt(project / "catalog" / "providers.yaml")
    # `git stash` / `git checkout <old commit>`: the shipped default loses the provider.
    (project / "catalog" / "providers.yaml").write_text("providers: {}\n", encoding="utf-8")

    providers = user_config.load_document(project / "catalog" / "providers.yaml")["providers"]
    assert "opencode" in providers
    config = Config(str(project / "config.yaml"))
    assert "opencode" in config.config.providers
    assert "glm-flash" in config.config.models


def test_mappings_merge_and_lists_replace(project):
    user_config.write_text(
        project / "catalog" / "providers.yaml",
        textwrap.dedent(
            """
            providers:
              opencode:
                timeout: 120
                api_keys:
                  - api_key_env: OPENCODE_API_KEY
                  - api_key_env: OPENCODE_RESERVE_API_KEY
            """
        ),
    )
    document = user_config.load_document(project / "catalog" / "providers.yaml")
    provider = document["providers"]["opencode"]
    # A shipped default's field survives, the user's keys replace as a list.
    assert provider["base_url"] == "https://opencode.example/v1"
    assert provider["timeout"] == 120
    assert [entry["api_key_env"] for entry in provider["api_keys"]] == [
        "OPENCODE_API_KEY",
        "OPENCODE_RESERVE_API_KEY",
    ]


def test_an_edit_goes_to_the_user_layer_and_leaves_the_checkout_alone(project):
    base = project / "config.yaml"
    original = base.read_text(encoding="utf-8")
    edited = original.replace("description: hello", "description: hello there")
    target = user_config.write_text(base, edited, expected=original)

    assert target != base
    assert base.read_text(encoding="utf-8") == original
    assert "hello there" in user_config.current_text(base)


def test_a_concurrent_edit_is_refused(project):
    base = project / "config.yaml"
    with pytest.raises(RuntimeError):
        user_config.write_text(base, "agents: {}\n", expected="something else entirely")


def test_discard_returns_the_file_to_the_shipped_default(project):
    base = project / "catalog" / "providers.yaml"
    user_config.adopt(base)
    assert user_config.adopted(base)
    assert user_config.discard(base) is True
    assert not user_config.adopted(base)
    assert user_config.discard(base) is False


def test_discover_follows_the_files_the_catalog_names(project):
    (project / "policies").mkdir()
    (project / "policies" / "action-policy.yaml").write_text("rules: []\n", encoding="utf-8")
    (project / "routing.yaml").write_text(
        textwrap.dedent(
            """
            settings:
              action_policy:
                policy_file: policies/action-policy.yaml
            providers_file: catalog/providers.yaml
            models_file: catalog/models.yaml
            routing:
              default_system: main
              systems:
                main:
                  config: config.yaml
            """
        ),
        encoding="utf-8",
    )
    found = {path.relative_to(project).as_posix() for path in user_config.discover(project)}
    assert found == {
        "routing.yaml",
        "catalog/models.yaml",
        "catalog/providers.yaml",
        "policies/action-policy.yaml",
        "config.yaml",
    }


def test_an_invalid_user_file_is_refused_not_half_read(project):
    base = project / "catalog" / "providers.yaml"
    overlay = user_config.overlay_for(base)
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text("- just a list\n", encoding="utf-8")
    with pytest.raises(user_config.OverlayError):
        user_config.load_document(base)


def test_the_user_layer_is_where_the_web_chat_writes(project, tmp_path):
    """An edit through the config page is not the checkout's business."""
    from web_chat.deployment import Deployment

    deployment = Deployment(config_path=str(project / "config.yaml"), routing_path=None)
    text = deployment.config_yaml()
    assert "hello" in text
    deployment.save_yaml_config(text.replace("description: hello", "description: from the page"))
    assert "from the page" in user_config.current_text(project / "config.yaml")
    assert "description: hello\n" in (project / "config.yaml").read_text(encoding="utf-8")


def test_an_edit_of_the_user_layer_reaches_the_next_turn(project):
    """A config edit is picked up without a restart, and a git operation is not an edit."""
    base = project / "config.yaml"
    user_config.adopt(base)
    config = Config(str(base))
    assert config.maybe_reload() is False

    text = user_config.current_text(base).replace("description: hello", "description: edited")
    user_config.write_text(base, text)
    assert config.maybe_reload() is True
    assert config.config.agents["main"].description == "edited"
