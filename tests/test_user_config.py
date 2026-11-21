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


def test_an_adopted_file_is_the_whole_document(project):
    """The default is not merged in: what the operator wrote is what runs."""
    user_config.write_text(
        project / "catalog" / "providers.yaml",
        textwrap.dedent(
            """
            providers:
              opencode:
                name: opencode
                api_keys:
                  - api_key_env: OPENCODE_API_KEY
                  - api_key_env: OPENCODE_RESERVE_API_KEY
            """
        ),
    )
    document = user_config.load_document(project / "catalog" / "providers.yaml")
    assert document["providers"]["opencode"] == {
        "name": "opencode",
        "api_keys": [
            {"api_key_env": "OPENCODE_API_KEY"},
            {"api_key_env": "OPENCODE_RESERVE_API_KEY"},
        ],
    }


def test_a_default_that_gains_a_key_does_not_reach_the_operator(project):
    """`git pull` adds a provider to the shipped catalog; the adopted file stays as it is."""
    user_config.adopt(project / "catalog" / "providers.yaml")
    (project / "catalog" / "providers.yaml").write_text(
        textwrap.dedent(
            """
            providers:
              opencode: {name: opencode, api_key_env: OPENCODE_API_KEY}
              newcomer: {name: newcomer, api_key_env: NEWCOMER_API_KEY}
            """
        ),
        encoding="utf-8",
    )
    providers = user_config.load_document(project / "catalog" / "providers.yaml")["providers"]
    assert set(providers) == {"opencode"}


def test_a_deleted_default_is_still_served_from_the_layer(project):
    """The checkout loses the file; the server keeps running on the operator's copy."""
    user_config.adopt(project / "catalog" / "providers.yaml")
    (project / "catalog" / "providers.yaml").unlink()

    assert user_config.readable(project / "catalog" / "providers.yaml")
    assert user_config.live_file(project / "catalog" / "providers.yaml") == user_config.overlay_for(
        project / "catalog" / "providers.yaml"
    )
    config = Config(str(project / "config.yaml"))
    assert "opencode" in config.config.providers
    assert "glm-flash" in config.config.models


def test_the_env_file_belongs_to_the_machine_not_to_the_checkout(project):
    assert user_config.user_env_file() == user_config.user_config_dir().parent / ".env"


def test_a_created_system_config_is_written_to_the_layer(project):
    """A system made on the site keeps its config with the rest of the live config."""
    from core.system_store import SystemManifest, SystemStore

    store = SystemStore(project / "systems")
    text = (project / "config.yaml").read_text(encoding="utf-8")
    store.create(SystemManifest(key="demo", name="Demo"), text)

    assert user_config.adopted(store.config_path("demo"))
    assert not store.config_path("demo").is_file()
    assert store.config_text("demo") == text

    store.delete("demo")
    assert not user_config.adopted(store.config_path("demo"))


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


def test_the_first_start_takes_the_live_configuration_over(project):
    """Without an adopted layer the server reads the checkout, and the next stash rewrites it."""
    taken = user_config.ensure_layer()
    assert taken
    assert {path.relative_to(user_config.user_config_dir()).as_posix() for path in taken} == {
        "catalog/models.yaml",
        "catalog/providers.yaml",
    }

    # A checkout of an older commit drops the provider from the shipped catalog.
    shipped = (project / "catalog" / "providers.yaml").read_text(encoding="utf-8")
    (project / "catalog" / "providers.yaml").write_text("version: 1\nproviders: {}\n", encoding="utf-8")

    config = Config(str(project / "config.yaml"))
    assert "opencode" in config.config.providers
    assert config.config.models["glm-flash"].provider == "opencode"
    assert shipped  # the default is still the checkout's business


def test_the_layer_is_taken_over_once(project):
    """A partly adopted layer is the operator's choice, not something to fill up behind them."""
    user_config.adopt(project / "catalog" / "models.yaml")
    assert user_config.ensure_layer() == []
    assert {path.as_posix() for path in user_config.adopted_files()} == {"catalog/models.yaml"}


def test_the_page_revision_is_the_file_in_force(project):
    """The page shows the layer, so its revision must be the layer's - not the checkout's.

    Hashing the checkout made a correct edit fail as "changed since it was loaded"
    for as long as the operator had a file of their own.
    """
    import hashlib

    from web_chat.deployment import Deployment

    deployment = Deployment(config_path=str(project / "config.yaml"), routing_path=None)
    layer_text = user_config.current_text(project / "config.yaml")
    assert deployment.config_revision() == hashlib.sha256(layer_text.encode("utf-8")).hexdigest()

    user_config.adopt(project / "config.yaml")
    (project / "config.yaml").write_text(
        layer_text.replace("description: hello", "description: from the checkout"), encoding="utf-8"
    )
    assert deployment.config_revision() == hashlib.sha256(layer_text.encode("utf-8")).hexdigest()
    assert deployment.config_yaml() == layer_text


def test_a_save_after_adoption_is_not_refused_as_stale(project):
    """A git operation under an adopted layer is not a concurrent edit by the user."""
    from web_chat.deployment import Deployment

    deployment = Deployment(config_path=str(project / "config.yaml"), routing_path=None)
    user_config.adopt(project / "config.yaml")
    (project / "config.yaml").write_text("providers: {}\n", encoding="utf-8")  # as a checkout would

    text = deployment.config_yaml().replace("description: hello", "description: saved from the page")
    deployment.save_yaml_config(text, None)
    assert "description: saved from the page" in user_config.current_text(project / "config.yaml")
    assert "providers: {}" in (project / "config.yaml").read_text(encoding="utf-8")
