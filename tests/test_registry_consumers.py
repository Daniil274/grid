"""Registry configs work in the builder, copied systems and usage cards."""

import pytest
import yaml

from core.config import Config
from core.system_store import BuilderAccess, StoreError, SystemStore, canonicalize_config
from web_chat.deployment import Deployment
from web_chat.personal_agents import PersonalAgentSpec
from web_chat.system_hub import _validate, blank_config, copy_config


@pytest.fixture
def registry_config(tmp_path):
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    (catalog / "providers.yaml").write_text(yaml.safe_dump({"providers": {"p": {
        "base_url": "https://example.com/v1", "api_key_env": "TEST_PROVIDER_KEY",
        "default_headers": {"Authorization": "Bearer secret"},
        "usage": {"mode": "metered", "note": "Initial usage policy"},
    }}}))
    (catalog / "models.yaml").write_text(yaml.safe_dump({"models": {"m": {
        "name": "model", "provider": "p",
    }}}))
    source = tmp_path / "base" / "config.yaml"
    source.parent.mkdir()
    source.write_text(yaml.safe_dump({
        "providers_file": "../catalog/providers.yaml",
        "models_file": ["../catalog/models.yaml"],
        "providers": {"use": ["p"]}, "models": {"use": ["m"]},
        "settings": {"default_agent": "main"},
        "agents": {"main": {"name": "Main", "model": "m", "tools": []}},
    }))
    return source


def _access(source, *, shared=True):
    return BuilderAccess(
        store=SystemStore(source.parent.parent / "systems"), catalog=None,
        base_config=Config(str(source)), user_id="owner", image="grid-agent:latest",
        record=lambda *_: None, changed=lambda: None, shared=shared,
    )


def test_builder_catalog_expands_and_redacts_registry_providers(registry_config):
    providers = _access(registry_config).providers()
    assert set(providers) == {"p"}
    assert providers["p"]["usage"]["mode"] == "metered"
    assert providers["p"]["default_headers"]["Authorization"] == "<hidden>"
    # Reading an example's directives must not treat its use list as a provider.
    assert BuilderAccess.redact_providers({"use": ["p"]}) == {"use": ["p"]}
    refined = BuilderAccess.redact_providers({"refine": {"p": {"api_key": "secret"}}})
    assert refined["refine"]["p"]["api_key"] == "<hidden: use api_key_env>"


def test_blank_system_from_registry_config_is_standalone(registry_config, tmp_path):
    text = blank_config(Config(str(registry_config)))
    document = yaml.safe_load(text)
    assert document["models"]["m"]["name"] == "model"
    assert document["providers"]["p"]["base_url"] == "https://example.com/v1"
    path = tmp_path / "blank.yaml"
    path.write_text(text)
    assert Config(str(path)).get_model("m").provider == "p"


def test_copied_config_keeps_registry_paths_at_a_different_depth(registry_config, tmp_path):
    target = tmp_path / "nested" / "systems" / "copy" / "config.yaml"
    text = copy_config(registry_config, target.parent, None)
    _validate(text, target)
    document = yaml.safe_load(text)
    assert (target.parent / document["providers_file"]).resolve() == tmp_path / "catalog" / "providers.yaml"
    assert (target.parent / document["models_file"][0]).resolve() == tmp_path / "catalog" / "models.yaml"
    target.parent.mkdir(parents=True)
    target.write_text(text)
    assert Config(str(target)).get_model("m").name == "model"


def test_builder_validates_shared_registry_configs_and_reports_bad_keys(registry_config):
    access = _access(registry_config)
    path = access.store.config_path("draft")
    text = copy_config(registry_config, path.parent, None)
    canonical = canonicalize_config(text, path)
    assert yaml.safe_load(canonical)["models"] == {"use": ["m"]}
    access.validate(canonical, "draft")
    broken = yaml.safe_load(canonical)
    broken["models"]["use"] = ["missing"]
    with pytest.raises(StoreError, match="Unknown model"):
        canonicalize_config(yaml.safe_dump(broken), path)
    with pytest.raises(StoreError, match="Unknown model"):
        _validate(yaml.safe_dump(broken), path)


def test_private_system_cannot_reference_arbitrary_registry_files(registry_config):
    # Providers are the server's: no registry file and no provider section at
    # all, so a copy cannot point the server at a catalog of its own.
    with pytest.raises(StoreError, match="Providers are the server's"):
        _access(registry_config, shared=False).validate(registry_config.read_text(), "draft")


def test_usage_reloads_registry_when_only_the_provider_file_changes(registry_config):
    deployment = Deployment(config_path=str(registry_config))
    assert deployment.usage_config().providers["p"].usage.note == "Initial usage policy"
    path = registry_config.parent.parent / "catalog" / "providers.yaml"
    document = yaml.safe_load(path.read_text())
    document["providers"]["p"]["usage"]["note"] = "Changed usage policy"
    path.write_text(yaml.safe_dump(document))
    assert deployment.usage_config().providers["p"].usage.note == "Changed usage policy"


def test_a_users_own_version_of_a_preset_stands_in_for_it(tmp_path, monkeypatch):
    """The router and the picker of a space offer its own copy instead of the preset it was made from."""
    from tests.test_system_hub import BASE, CATALOG, space_of, write_catalog
    from web_chat.deployment import Deployment

    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    for key in ("base", "other"):
        (tmp_path / key).mkdir()
        (tmp_path / key / "config.yaml").write_text(BASE, encoding="utf-8")
    write_catalog(tmp_path)
    catalog = yaml.safe_load(CATALOG)
    catalog["routing"]["systems"]["other"] = {"config": "other/config.yaml", "description": "Other work"}
    (tmp_path / "routing.yaml").write_text(yaml.safe_dump(catalog), encoding="utf-8")
    deployment = Deployment(routing_path=str(tmp_path / "routing.yaml"))

    alice = space_of(deployment, "alice")
    copy = alice._builder_access().copy_into_store("base", "base", override=True)
    chat_key = alice._builder_access().system_key("base")
    # A draft copy is still only a private system: the preset keeps its place.
    assert copy.override_of == "base"
    assert "base" in alice.registry.keys() and alice.registry.default_key() == "base"

    alice.built_systems.set_status("base", "published")
    alice.registry.refresh_extras()
    assert "base" not in alice.registry.keys()
    assert chat_key in alice.registry.keys()
    candidates = alice.registry.route_candidates()
    assert "base" not in candidates
    assert candidates[chat_key] == "General work on code and questions"
    # The default system of the space is the copy, not the preset it replaced.
    assert alice.registry.default_key() == chat_key
    assert alice.registry.config(chat_key).get_default_agent() == "helper"
    assert alice.registry.systems()[-1].badge == "customized"

    # Another account keeps the preset: the copy is Alice's alone.
    bob = space_of(deployment, "bob")
    assert "base" in bob.registry.keys() and bob.registry.default_key() == "base"
    assert chat_key not in bob.registry.keys()
    assert "base" in bob.registry.route_candidates()

    # Reset (a deleted copy) puts the preset back.
    alice.built_systems.set_status("base", "draft")
    alice.built_systems.delete("base")
    alice.registry.refresh_extras()
    assert "base" in alice.registry.keys() and alice.registry.default_key() == "base"
    assert chat_key not in alice.registry.keys()


def test_a_presets_own_agents_follow_it_into_a_users_copy(tmp_path, monkeypatch):
    """A copy is customized under the preset's key, which is the key its agents name."""
    from tests.test_system_hub import BASE, CATALOG, space_of, write_catalog

    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "config.yaml").write_text(BASE, encoding="utf-8")
    write_catalog(tmp_path)
    (tmp_path / "routing.yaml").write_text(CATALOG, encoding="utf-8")
    deployment = Deployment(routing_path=str(tmp_path / "routing.yaml"))

    alice = space_of(deployment, "alice")
    agent = alice.change_personal_agents(
        lambda agents: agents.create(
            PersonalAgentSpec(name="Mine", system="base", template="helper", instructions="Be brief."),
            alice.registry.config,
        )
    )
    # The preset carries the space's agent, under the preset's key.
    assert agent.key in alice.registry.config("base").config.agents

    alice._builder_access().copy_into_store("base", "base", override=True, publish=True)
    alice.registry.refresh_extras()
    chat_key = alice._builder_access().system_key("base")
    assert chat_key != "base" and "base" not in alice.registry.keys()

    # The private copy is customized under the preset's key, so the agent is still
    # there - a copy's own key would find no agents of the user's and drop them.
    config = alice.registry.config(chat_key)
    assert agent.key in config.config.agents
    assert config.config.agents[agent.key].custom_prompt.endswith("Be brief.")
    assert set(config.config.agents) == {"helper", "writer", agent.key}
