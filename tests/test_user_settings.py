"""The settings drawer for an account: the presets it is offered, as its own version.

An admin edits the server's config files where they live (tests/test_web_settings.py).
An account opens the same drawer, but what it saves is its own version of a
preset, kept under its own directory and routed only in its own space.
"""

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from web_chat.deployment import Deployment
from web_chat.identity import User
from web_chat.server import WebChatServer
from web_chat.space import SpaceLayout, UserSpace
from web_chat.spaces import SpacePool
from web_chat.system_activity import SystemActivity

SAME_SITE = {"Origin": "http://testserver"}

PROVIDERS = """
models:
  m1: {name: model-one, provider: openrouter}
  m2: {name: model-two, provider: openrouter}
  m3: {name: model-three, provider: openrouter}
  r: {name: router-model, provider: openrouter}
providers:
  openrouter:
    name: openrouter
    base_url: https://example.com/v1
    api_key: sk-secret-value
"""

BASE = """
settings:
  default_agent: helper
  working_directory: .
  allow_path_override: true
  mcp_enabled: false
isolation:
  enabled: false
prompt_templates:
  base: You are a careful assistant.
tools:
  grid_systems_catalog: {type: function, description: List systems}
agents:
  helper:
    name: Helper
    description: Does the work
    model: m1
    tools: [grid_systems_catalog]
  coordinator:
    name: Coordinator
    description: Hands out work
    model: [m1, m2]
    tools: [grid_systems_catalog]
""" + PROVIDERS

CATALOG = """
settings:
  default_agent: helper
routing:
  model: r
  systems_dir: systems
  default_system: base
  systems:
    base:
      config: base/config.yaml
      description: General work on code and questions
personal_agents:
  enabled: true
  templates:
    base: [helper, coordinator]
  models: [m2]
  max_systems: 2
  max_system_members: 3
  max_instructions_chars: 200
""" + PROVIDERS


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "config.yaml").write_text(BASE, encoding="utf-8")
    # The catalog in force, where a private copy's models resolve.
    registry = yaml.safe_load(PROVIDERS)
    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog" / "models.yaml").write_text(
        yaml.safe_dump({"models": registry["models"]}), encoding="utf-8")
    (tmp_path / "catalog" / "providers.yaml").write_text(
        yaml.safe_dump({"providers": registry["providers"]}), encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(CATALOG, encoding="utf-8")
    return Deployment(routing_path=str(tmp_path / "routing.yaml"))


def space_of(deployment, user_id: str, *, admin=False, activity=None) -> UserSpace:
    root = Path(deployment.routing_path).parent / "users" / user_id
    return UserSpace(deployment, user_id=user_id, layout=SpaceLayout.under(root), admin=admin, activity=activity)


def client_for(deployment, tmp_path):
    activity = SystemActivity(tmp_path / "activity.json")
    roles = {"root": "admin", "alice": "user", "bob": "user"}

    async def identify(connection):
        name = connection.headers["X-Test-User"]
        return User(id=name, username=name, role=roles[name])

    server = WebChatServer(
        deployment,
        SpacePool(lambda user_id: space_of(deployment, user_id, admin=roles[user_id] == "admin", activity=activity)),
        identify=identify,
        warm_user=None,
        activity=activity,
        submissions_dir=tmp_path / "submissions",
        trusted_hosts=("testserver",),
    )
    return TestClient(server.app, headers=SAME_SITE)


ROOT, ALICE, BOB = {"X-Test-User": "root"}, {"X-Test-User": "alice"}, {"X-Test-User": "bob"}


# -- reading ---------------------------------------------------------------------
def test_a_user_opens_the_drawer_on_a_preset(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    payload = client.get("/api/settings", headers=ALICE).json()

    assert payload["is_admin"] is False and payload["kind"] == "system"
    assert payload["target"] == "base"
    # Only the systems offered to accounts, never the catalog or the registries.
    assert [file["key"] for file in payload["files"]] == ["base"]
    assert payload["files"][0]["path"] == ""
    # The preset's own document - the structure every form is drawn from.
    assert payload["config"]["agents"]["helper"]["model"] == "m1"
    assert payload["config"]["prompt_templates"]["base"]
    assert payload["raw_yaml"] and "models_file" not in payload["config"]
    assert payload["customized"] is False and payload["reset"] is False
    # The models and providers the server offers, without the operator's secrets.
    assert {"m1", "m2", "m3"} <= set(payload["model_catalog"])
    assert payload["provider_catalog"]["openrouter"]["api_key"] != "sk-secret-value"
    assert payload["schema"]["properties"]["agents"]


def test_an_admin_still_edits_the_server_files(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    payload = client.get("/api/settings", headers=ROOT).json()
    assert payload["is_admin"] is True
    assert {"__catalog__", "base"} <= {file["key"] for file in payload["files"]}


# -- saving ----------------------------------------------------------------------
def test_a_user_edit_becomes_its_own_version_of_the_preset(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    payload = client.get("/api/settings?target=base", headers=ALICE).json()
    config = payload["config"]
    config["agents"]["helper"]["model"] = ["m2", "m1"]
    config["agents"]["helper"]["description"] = "Does the work my way"
    config["prompt_templates"]["base"] = "You answer briefly."

    saved = client.put(
        "/api/settings/structured",
        headers=ALICE,
        json={"config": config, "target": "base", "revision": payload["revision"]},
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["customized"] is True and body["reset"] is True
    # The next read shows this account's edit, in the preset's own shape.
    again = client.get("/api/settings?target=base", headers=ALICE).json()
    assert again["config"]["agents"]["helper"]["model"] == ["m2", "m1"]
    assert again["config"]["prompt_templates"]["base"] == "You answer briefly."

    # Under the account's own directory: the edited document (with the comments
    # it had) and the standalone copy the space routes with.
    overlay = Path(deployment.routing_path).parent / "users" / "alice" / "preset_configs" / "base.yaml"
    assert "models_file" not in overlay.read_text()
    alice = space_of(deployment, "alice")
    manifest = alice.built_systems.get("base")
    assert manifest.override_of == "base" and manifest.status == "published"
    copy = yaml.safe_load(alice.built_systems.config_text("base"))
    assert copy["agents"]["helper"]["description"] == "Does the work my way"
    assert copy["agents"]["helper"]["model"] == ["m2", "m1"]
    # The copy names no provider; the one it runs on is the server's.
    assert "providers" not in copy
    assert "openrouter" in space_of(deployment, "alice")._builder_access().load("base").config.providers

    # Only alice's space routes it; the preset file and bob are untouched.
    assert "base" not in alice.registry.keys()
    assert "base" in space_of(deployment, "bob").registry.keys()
    preset_file = Path(deployment.routing_path).parent / "base" / "config.yaml"
    assert "Does the work my way" not in preset_file.read_text()
    assert client.get("/api/settings?target=base", headers=BOB).json()["customized"] is False


def test_a_repeated_fallback_model_is_dropped_not_refused(deployment, tmp_path):
    """The drawer once wrote a missing value back next to itself; the chain must survive it."""
    client = client_for(deployment, tmp_path)
    payload = client.get("/api/settings?target=base", headers=ALICE).json()
    config = payload["config"]
    config["agents"]["coordinator"]["model"] = ["m1", "m2", "m1", "m2"]

    saved = client.put(
        "/api/settings/structured",
        headers=ALICE,
        json={"config": config, "target": "base"},
    )
    assert saved.status_code == 200, saved.text
    alice = space_of(deployment, "alice")
    copy = yaml.safe_load(alice.built_systems.config_text("base"))
    assert copy["agents"]["coordinator"]["model"] == ["m1", "m2"]


def test_the_operator_settings_are_refused(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    base = client.get("/api/settings?target=base", headers=ALICE).json()

    for section, value in [
        ("routing", {"model": "r"}),
        ("providers_file", "elsewhere.yaml"),
        ("models_file", "elsewhere.yaml"),
    ]:
        config = dict(base["config"])
        config[section] = value
        refused = client.put("/api/settings/structured", headers=ALICE, json={"config": config, "target": "base"})
        assert refused.status_code == 400, section
        assert "server" in refused.json()["detail"].lower()

    config = dict(base["config"])
    config["settings"] = {**config["settings"], "logs_directory": "/tmp/logs"}
    refused = client.put("/api/settings/structured", headers=ALICE, json={"config": config, "target": "base"})
    assert refused.status_code == 400 and "logs_directory" in refused.json()["detail"]

    config = dict(base["config"])
    config["settings"] = {**config["settings"], "working_directory": "/"}
    refused = client.put("/api/settings/structured", headers=ALICE, json={"config": config, "target": "base"})
    assert refused.status_code == 400 and "working_directory" in refused.json()["detail"]

    config = dict(base["config"])
    config["tools"] = {**config["tools"], "remote": {"type": "mcp", "server_command": ["sh", "-c", "id"]}}
    refused = client.put("/api/settings/structured", headers=ALICE, json={"config": config, "target": "base"})
    assert refused.status_code == 400 and "server" in refused.json()["detail"].lower()


def test_a_stale_revision_is_refused(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    payload = client.get("/api/settings?target=base", headers=ALICE).json()
    refused = client.put(
        "/api/settings/structured",
        headers=ALICE,
        json={"config": payload["config"], "target": "base", "revision": "not-the-revision"},
    )
    assert refused.status_code == 400 and "reload" in refused.json()["detail"].lower()


def test_the_yaml_tab_saves_too(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    payload = client.get("/api/settings?target=base", headers=ALICE).json()
    document = yaml.safe_load(payload["raw_yaml"])
    document["settings"]["max_turns"] = 7
    saved = client.put(
        "/api/settings/yaml",
        headers=ALICE,
        json={"yaml_content": yaml.safe_dump(document), "target": "base", "revision": payload["revision"]},
    )
    assert saved.status_code == 200, saved.text
    alice = space_of(deployment, "alice")
    assert yaml.safe_load(alice.built_systems.config_text("base"))["settings"]["max_turns"] == 7


# -- reset -----------------------------------------------------------------------
def test_reset_brings_the_preset_back(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    payload = client.get("/api/settings?target=base", headers=ALICE).json()
    config = payload["config"]
    config["agents"]["helper"]["description"] = "Mine"
    client.put("/api/settings/structured", headers=ALICE, json={"config": config, "target": "base"})
    assert client.get("/api/settings?target=base", headers=ALICE).json()["customized"] is True

    reset = client.post("/api/settings/reset?target=base", headers=ALICE)
    assert reset.status_code == 200, reset.text
    assert reset.json()["customized"] is False
    alice = space_of(deployment, "alice")
    assert alice.built_systems.list() == []
    overlay = Path(deployment.routing_path).parent / "users" / "alice" / "preset_configs" / "base.yaml"
    assert not overlay.exists()
    assert "base" in alice.registry.keys()
    # Nothing left to reset; and an admin has no personal version at all.
    assert client.post("/api/settings/reset?target=base", headers=ALICE).status_code == 404
    assert client.post("/api/settings/reset?target=base", headers=ROOT).status_code == 400


# -- a system the account built itself -------------------------------------------
def test_a_users_own_system_is_editable_in_the_drawer(deployment, tmp_path):
    alice = space_of(deployment, "alice")
    access = alice._builder_access()
    access.copy_into_store("base", "my-team", "My team", publish=True)
    client = client_for(deployment, tmp_path)

    files = client.get("/api/settings", headers=ALICE).json()["files"]
    assert {"key": "my-team", "name": "My team", "kind": "system", "path": ""} in files
    payload = client.get("/api/settings?target=my-team", headers=ALICE).json()
    config = payload["config"]
    config["settings"]["max_turns"] = 3
    saved = client.put(
        "/api/settings/structured",
        headers=ALICE,
        json={"config": config, "target": "my-team", "revision": payload["revision"]},
    )
    assert saved.status_code == 200, saved.text
    assert yaml.safe_load(alice.built_systems.config_text("my-team"))["settings"]["max_turns"] == 3
    # It is its own system, not a copy of a preset: there is nothing to reset to.
    assert saved.json()["reset"] is False


def test_a_target_that_is_not_offered_is_not_found(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    assert client.get("/api/settings?target=catalog", headers=ALICE).status_code == 404
    assert client.get("/api/settings?target=missing", headers=ALICE).status_code == 404
