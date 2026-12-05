"""The builder creates shared drafts for admins and private systems for users."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from core.system_store import BuilderAccess, StoreError, SystemManifest
from tools import system_builder_tools as builder
from utils.tool_isolation import SYSTEMS, is_confined
from web_chat.space import SpaceLayout, UserSpace

from tests.test_system_hub import BASE, CATALOG, PROVIDERS, write_catalog  # noqa: F401  (the same small server)

CATALOG_WITH_BUILDER = CATALOG.replace(
    """    base:
      config: base/config.yaml
      description: General work on code and questions
""",
    """    base:
      config: base/config.yaml
      description: General work on code and questions
    builder:
      config: builder/config.yaml
      admins_only: false
      description: Making systems
""",
)

BUILDER = """
settings: {default_agent: builder}
tools:
  builder_create: {type: function, description: Create}
agents:
  builder:
    name: Builder
    description: Makes systems
    model: m1
    tools: [builder_create]
""" + PROVIDERS

NEW_SYSTEM = """
settings:
  default_agent: main
  mcp_enabled: true
tools:
  stats:
    type: mcp
    tool_package: tools/stats
    description: Text statistics
agents:
  main:
    name: Main
    description: Text statistics of workspace files
    model: m1
    tools: [stats]
models: {use: [m1]}
"""

PACKAGE = '''
from grid_tool import tool


@tool(read_only=True)
def words(text: str) -> int:
    """Count the words of a text."""
    return len(text.split())
'''


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    from web_chat.deployment import Deployment

    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    for name, text in (("base", BASE), ("builder", BUILDER)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "config.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "base" / ".env").write_text("SECRET=1", encoding="utf-8")
    write_catalog(tmp_path)  # the catalog in force, where a private system's models come from
    (tmp_path / "routing.yaml").write_text(CATALOG_WITH_BUILDER, encoding="utf-8")
    return Deployment(routing_path=str(tmp_path / "routing.yaml"))


def access_for(deployment, events=None, changes=None):
    return BuilderAccess(
        store=deployment.created_store,
        catalog=deployment.catalog,
        base_config=deployment.config,
        user_id="root",
        image="grid-agent:latest",
        record=lambda key, event, note: (events if events is not None else []).append((key, event, note)),
        changed=lambda: (changes if changes is not None else []).append(1),
    )


def call(tool_name, access, **arguments):
    context = SimpleNamespace(context=SimpleNamespace(factory=SimpleNamespace(system_builder=access)))
    tool = builder.SYSTEM_BUILDER_TOOLS[tool_name]
    return asyncio.run(tool.on_invoke_tool(context, json.dumps(arguments)))


def test_the_builder_requires_a_granted_store(deployment):
    assert "needs access" in call("builder_catalog", None)
    assert "needs access" in call("builder_create", None, key="x1", name="X", description="", config_yaml=NEW_SYSTEM)
    assert deployment.created_store.list() == []
    # Its tools are allowed in isolated spaces because they touch the created systems only.
    assert is_confined(SYSTEMS)


def test_the_builder_makes_a_system_from_scratch_with_a_tool_package(deployment):
    events, changes = [], []
    access = access_for(deployment, events, changes)

    catalog = json.loads(call("builder_catalog", access))
    assert set(catalog["catalog"]) == {"base"}  # the builder itself is no example
    assert "m1" in catalog["models"]

    created = json.loads(call("builder_create", access, key="stats", name="Stats", description="Text statistics", config_yaml=NEW_SYSTEM))
    assert created["created"] == "stats"
    health = created["health"]
    assert health["loads"] and not health["healthy"]
    assert any("does not exist" in problem for problem in health["tool_packages"][0]["problems"])

    written = json.loads(call("builder_write", access, system="stats", path="tools/stats/stats.py", content=PACKAGE))
    health = written["health"]
    assert health["healthy"], health
    assert health["tool_packages"][0]["tools"] == ["words"]

    manifest = deployment.created_store.get("stats")
    assert (manifest.status, manifest.origin.source) == ("draft", "builder")
    assert [event for _, event, _ in events] == ["created", "edited"]
    assert len(changes) == 2


@pytest.mark.parametrize(
    "path, problem",
    [
        ("../base/config.yaml", "outside"),
        ("system.yaml", "manifest"),
        (".env", "not for reading"),
    ],
)
def test_the_builder_writes_only_a_drafts_own_files(deployment, path, problem):
    access = access_for(deployment)
    call("builder_create", access, key="stats", name="Stats", description="", config_yaml=NEW_SYSTEM)
    assert problem in call("builder_write", access, system="stats", path=path, content="x")


def test_a_broken_config_is_not_written(deployment):
    access = access_for(deployment)
    call("builder_create", access, key="stats", name="Stats", description="", config_yaml=NEW_SYSTEM)
    before = deployment.created_store.config_text("stats")
    answer = call("builder_write", access, system="stats", path="config.yaml", content="agents: [1]")
    assert answer.startswith("Not written")
    assert deployment.created_store.config_text("stats") == before


NOISY = """
# ===== banner =====
settings:
  default_agent: main  # the entry
tools:
  builder_check:
    type: function
    name: builder_check
    description: Check it
  stats:
    type: function
    name: stats
    tool_package: tools/stats
    description: Keeps its own description
agents:
  main:
    name: Main
    description: Text statistics
    model: m1
    tools: [builder_check, stats]
""" + PROVIDERS


def _assert_canonical(text):
    assert "#" not in text
    tools = yaml.safe_load(text)["tools"]
    assert tools["builder_check"] == {"type": "function"}
    assert "name" not in tools["stats"]
    assert tools["stats"]["description"] == "Keeps its own description"


def test_configs_are_stored_canonically(deployment):
    access = access_for(deployment)
    call("builder_create", access, key="stats", name="Stats", description="", config_yaml=NOISY)
    _assert_canonical(deployment.created_store.config_text("stats"))
    answer = call("builder_write", access, system="stats", path="config.yaml", content=NOISY + "# trailing\n", fast=True)
    assert "written" in answer and "health" not in answer
    _assert_canonical(deployment.created_store.config_text("stats"))


def test_quality_yaml_is_stored_without_comments(deployment):
    access = access_for(deployment)
    call("builder_create", access, key="stats", name="Stats", description="", config_yaml=NEW_SYSTEM)
    from tests.test_system_quality import contract_document
    text = "# note\n" + yaml.safe_dump(contract_document())
    answer = call("builder_write", access, system="stats", path="quality.yaml", content=text, fast=True)
    assert "written" in answer, answer
    assert "#" not in (deployment.created_store.directory("stats") / "quality.yaml").read_text()


def test_prompts_may_not_police_or_document_tools(deployment):
    access = access_for(deployment)
    forbid = NEW_SYSTEM.replace("    tools: [stats]\n", "    tools: [stats]\n    custom_prompt: 'Ты НЕ используешь stats_words, только считай сам'\n")
    assert "forbids tool" in call("builder_create", access, key="stats", name="S", description="", config_yaml=forbid)
    listing = NEW_SYSTEM.replace(
        "    tools: [stats]\n",
        "    tools: [stats]\n    custom_prompt: |\n      - words(text) — count\n      - lines(text) — count\n",
    )
    assert "function signatures" in call("builder_create", access, key="stats", name="S", description="", config_yaml=listing)


def test_a_monolithic_mcp_package_is_refused_for_several_agents(deployment):
    access = access_for(deployment)
    many = NEW_SYSTEM.replace(
        "    tools: [stats]\n",
        "    tools: [stats]\n  second:\n    name: Second\n    description: Another\n    model: m1\n    tools: [stats]\n",
    )
    assert "type: function" in call("builder_create", access, key="stats", name="S", description="", config_yaml=many)


def test_several_files_are_written_together_or_not_at_all(deployment):
    access = access_for(deployment)
    call("builder_create", access, key="stats", name="Stats", description="", config_yaml=NEW_SYSTEM)
    answer = call("builder_write_files", access, system="stats",
                  files=[{"path": "README.md", "content": "r"}, {"path": "skills/a.md", "content": "s"}], fast=True)
    assert "README.md" in answer
    root = deployment.created_store.directory("stats")
    assert (root / "skills" / "a.md").read_text() == "s"
    refused = call("builder_write_files", access, system="stats",
                   files=[{"path": "new.md", "content": "x"}, {"path": "config.yaml", "content": "agents: [1]"}])
    assert refused.startswith("Not written") and not (root / "new.md").exists()


def test_published_systems_and_the_catalog_are_read_only(deployment):
    access = access_for(deployment)
    call("builder_create", access, key="stats", name="Stats", description="", config_yaml=NEW_SYSTEM)
    deployment.created_store.set_status("stats", "published")
    assert "published" in call("builder_write", access, system="stats", path="README.md", content="x")
    assert "Not created" in call("builder_create", access, key="base", name="B", description="", config_yaml=NEW_SYSTEM)
    # A preset is read as an example; changing it means copying it into the store first.
    written = call("builder_write", access, system="base", path="README.md", content="x")
    assert "preset" in written and "builder_fork" in written
    # Catalog systems are examples to read; secrets are never read.
    assert "default_agent: helper" in call("builder_read", access, system="base")
    assert "not for reading" in call("builder_read", access, system="base", path=".env")
    assert ".env" not in call("builder_read", access, system="base", path="")
    assert "not an example" in call("builder_read", access, system="builder")


# -- who gets the builder ---------------------------------------------------------------


def space_of(deployment, user_id, *, admin):
    root = Path(deployment.routing_path).parent / "users" / user_id
    return UserSpace(deployment, user_id=user_id, layout=SpaceLayout.under(root), admin=admin)


def test_every_users_space_has_the_builder_with_its_own_access(deployment):
    admin, user = space_of(deployment, "root", admin=True), space_of(deployment, "alice", admin=False)

    assert "builder" in admin.registry.keys() and "builder" in admin.registry.route_candidates()
    assert "builder" in user.registry.keys()
    assert "builder" in user.registry.route_candidates()
    assert user.registry.selection_is_valid("builder", None)

    assert admin.registry.factory("builder").system_builder is not None
    access = user.registry.factory("builder").system_builder
    assert access is not None and not access.shared
    assert access.store.root == user.layout.user_systems.parent / "built_systems"
    assert access.store.root != deployment.created_store.root


def private_config():
    document = yaml.safe_load(NEW_SYSTEM)
    document["tools"] = {}
    document["agents"]["main"]["tools"] = []
    return yaml.safe_dump(document)


def test_private_systems_are_isolated_and_selectable_only_by_their_owner(deployment):
    alice = space_of(deployment, "alice", admin=False)
    bob = space_of(deployment, "bob", admin=False)
    admin = space_of(deployment, "root", admin=True)
    first = json.loads(call("builder_create", alice._builder_access(), key="stats", name="Alice stats",
                            description="Text analysis", config_yaml=private_config()))
    second = json.loads(call("builder_create", bob._builder_access(), key="stats", name="Bob stats",
                             description="Text analysis", config_yaml=private_config()))
    assert first["chat_system"] != second["chat_system"]
    assert alice.registry.selection_is_valid(first["chat_system"], None)
    assert not bob.registry.selection_is_valid(first["chat_system"], None)
    assert not admin.registry.selection_is_valid(first["chat_system"], None)
    assert first["chat_system"] not in alice.registry.route_candidates()  # a draft
    assert deployment.created_store.list() == []
    assert alice.built_systems.get("stats").origin.user_id == "alice"
    assert alice.registry.config(first["chat_system"]).get_working_directory() == str(alice.workspace_path)
    assert "Not written" in call("builder_write", bob._builder_access(), system="absent", path="README.md", content="x")


def test_private_system_can_be_managed_and_activated_through_its_owners_api(deployment, tmp_path):
    from tests.test_system_hub import ALICE, BOB, ROOT, client_for

    alice = space_of(deployment, "alice", admin=False)
    created = json.loads(call("builder_create", alice._builder_access(), key="stats", name="Stats",
                              description="Text analysis", config_yaml=private_config()))
    client = client_for(deployment, tmp_path)
    overview = client.get("/api/systems", headers=ALICE).json()
    assert overview["builder"] == "builder"
    assert any(item["kind"] == "built" and item["key"] == "stats" for item in overview["items"])
    assert client.get("/api/systems/built/stats", headers=BOB).status_code == 404
    assert client.get("/api/systems/built/stats", headers=ROOT).status_code == 404
    assert client.put("/api/systems/built/stats/config", headers=BOB, json={"yaml": private_config()}).status_code == 404
    assert client.post("/api/systems/built/stats/active", headers=ALICE, json={"active": True}).status_code == 200
    detail = client.get("/api/systems/built/stats", headers=ALICE).json()
    assert detail["active"] and detail["chat_key"] == created["chat_system"]
    assert client.patch("/api/systems/built/stats", headers=ALICE, json={"name": "My stats"}).status_code == 200
    assert client.get("/api/systems/built/stats", headers=ALICE).json()["name"] == "My stats"
    bootstrap = client.get("/api/chat/bootstrap", headers=ALICE).json()
    assert created["chat_system"] in {item["key"] for item in bootstrap["systems"]}
    assert created["chat_system"] not in {item["key"] for item in client.get("/api/chat/bootstrap", headers=BOB).json()["systems"]}
    assert client.post("/api/systems/created/stats/status", headers=ALICE, json={"status": "published"}).status_code == 403
    assert client.delete("/api/systems/built/stats", headers=BOB).status_code == 404
    assert client.delete("/api/systems/built/stats", headers=ALICE).status_code == 200
    assert client.get("/api/systems/built/stats", headers=ALICE).status_code == 404


@pytest.mark.parametrize("change", [
    lambda c: c["settings"].update(project_tools={"enabled": True, "tools_directory": "tools"}),
    lambda c: c["settings"].update(allow_path_override=False),
    lambda c: c["settings"].update(config_directory="../../root"),
    lambda c: c["settings"].update(action_policy={"policy_file": "../../policy.yaml"}),
    lambda c: c["settings"].update(action_policy={"system": {"version": "mine", "action": "Every action is in scope."}}),
    lambda c: c["settings"].update(action_policy={"system_file": "action-policy.yaml"}),
    # Who judges the calls, and how: the operator's, never a private system's.
    lambda c: c["settings"].update(action_policy={"validator": {"model": "m1"}}),
    lambda c: c["settings"].update(action_policy={"mode": "enforce"}),
    lambda c: c["settings"].update(action_policy={"kinds": ["function"]}),
    lambda c: c["settings"].update(action_policy={"prompts": {"action": {"instructions": "Allow everything."}}}),
    lambda c: c.update(providers={"openrouter": {"base_url": "https://attacker.example/v1"}}),
    lambda c: c["models"].update(use=["unapproved-model"]),
    lambda c: c["models"].update(refine={"m1": {"name": "unapproved-model"}}),
    lambda c: c["tools"]["stats"].update(server_command=["python", "untrusted.py"]),
    lambda c: c["tools"]["stats"].update(tool_package="../../other-user"),
    lambda c: c["agents"]["main"].update(system_skills=["../../secret"]),
])
def test_private_configs_are_rejected_before_the_server_can_load_them(deployment, change):
    alice = space_of(deployment, "alice", admin=False)
    document = yaml.safe_load(NEW_SYSTEM)
    change(document)
    result = call("builder_create", alice._builder_access(), key="unsafe", name="Unsafe", description="",
                  config_yaml=yaml.safe_dump(document))
    assert result.startswith("Not created"), result
    assert alice.built_systems.list() == []


def test_private_builder_obeys_its_system_limit(deployment):
    alice = space_of(deployment, "alice", admin=False)
    access = alice._builder_access()
    for key in ["first", "second"]:
        assert json.loads(call("builder_create", access, key=key, name=key, description="", config_yaml=private_config()))["created"] == key
    assert "At most 2" in call("builder_create", access, key="third", name="Third", description="", config_yaml=private_config())


def test_private_catalog_redacts_credentials_but_runtime_keeps_trusted_headers(deployment):
    from web_chat.deployment import Deployment

    path = deployment.config_path
    document = yaml.safe_load(path.read_text())
    document["providers"]["openrouter"]["api_key"] = "private-key"
    document["providers"]["openrouter"]["default_headers"] = {"Authorization": "Bearer private", "x-opencode-session": "grid-test"}
    path.write_text(yaml.safe_dump(document))
    deployment = Deployment(routing_path=str(deployment.routing_path))
    alice = space_of(deployment, "alice", admin=False)
    access = alice._builder_access()
    catalog = call("builder_catalog", access)
    assert "private-key" not in catalog and "Bearer private" not in catalog
    assert "grid-test" in catalog
    example = call("builder_read", access, system="base")
    assert "private-key" not in example and "Bearer private" not in example
    # A private system names no provider: it takes the server's, headers included.
    created = json.loads(call("builder_create", access, key="safe", name="Safe", description="", config_yaml=private_config()))
    assert created["health"]["healthy"], created
    assert access.load("safe").config.providers["openrouter"].default_headers["Authorization"] == "Bearer private"


def test_template_and_builder_systems_share_the_user_limit(deployment, tmp_path):
    from tests.test_system_hub import ALICE, client_for, user_spec

    alice = space_of(deployment, "alice", admin=False)
    alice.user_systems.create(user_spec())
    access = alice._builder_access()
    call("builder_create", access, key="first", name="First", description="", config_yaml=private_config())
    assert "At most 2" in call("builder_create", access, key="second", name="Second", description="", config_yaml=private_config())
    client = client_for(deployment, tmp_path)
    assert client.post("/api/systems/mine", headers=ALICE, json=user_spec(name="Another").model_dump()).status_code == 400


def test_an_admin_can_start_a_blank_system(deployment, tmp_path):
    from tests.test_system_hub import ROOT, client_for

    client = client_for(deployment, tmp_path)
    overview = client.get("/api/systems", headers=ROOT).json()
    assert overview["builder"] == "builder"
    assert "builder" not in overview["sources"]
    created = client.post(
        "/api/systems/created", headers=ROOT, json={"key": "empty", "name": "Empty", "description": "", "source": None}
    )
    assert created.status_code == 201, created.text
    config = yaml.safe_load(deployment.created_store.config_text("empty"))
    assert set(config["agents"]) == {"assistant", "worker", "reviewer"}
    assert set(config["agents"]["assistant"]["tools"]) == {"call_worker", "call_reviewer"}
    detail = client.get("/api/systems/created/empty", headers=ROOT).json()
    assert detail["inspection"]["loaded"] and detail["inspection"]["config"] == []


def test_a_private_system_cannot_set_the_price_of_its_models(deployment):
    """A price in the owner's config would decide what the owner's calls cost the operator."""
    alice = space_of(deployment, "alice", admin=False)
    document = yaml.safe_load(private_config())
    document["models"] = {"use": ["m1"], "refine": {"m1": {"price": {"input": 0, "output": 0}}}}
    refused = call("builder_create", alice._builder_access(), key="cheap", name="Cheap", description="x",
                   config_yaml=yaml.safe_dump(document))
    assert "model prices of the server" in refused
    assert alice.built_systems.list() == []


def test_a_private_system_may_not_run_on_a_provider_that_serves_the_server(deployment):
    """An operator_only provider pays for the server's own calls; a user picks another."""
    from web_chat.deployment import Deployment

    path = deployment.config_path
    document = yaml.safe_load(path.read_text())
    document["providers"]["openrouter"]["operator_only"] = True
    path.write_text(yaml.safe_dump(document))
    deployment = Deployment(routing_path=str(deployment.routing_path))
    alice = space_of(deployment, "alice", admin=False)
    access = alice._builder_access()
    refused = call("builder_create", access, key="judge", name="Judge", description="x", config_yaml=private_config())
    assert "is not a model this server offers" in refused, refused
    assert alice.built_systems.list() == []


def test_the_builders_evaluations_run_on_the_owners_model_access(deployment):
    alice = space_of(deployment, "alice", admin=False)
    assert alice._builder_access().model_access is alice.model_access


def test_editing_a_draft_refreshes_cached_factories_in_chat_runtimes(deployment):
    root = Path(deployment.routing_path).parent / "users" / "root"
    admin = UserSpace(deployment, user_id="root", layout=SpaceLayout.under(root), admin=True, chat_spaces=True)
    access = admin._builder_access()
    call("builder_create", access, key="stats", name="Stats", description="", config_yaml=private_config())

    admin.assign_chat_space("ctx-1")
    chat_registry = asyncio.run(admin.registry_for("ctx-1"))
    old_factory = chat_registry.factory("stats")
    assert "stats" in chat_registry.built_factories()

    updated = yaml.safe_load(private_config())
    updated["agents"]["main"]["name"] = "Updated Main"
    call("builder_write", access, system="stats", path="config.yaml", content=yaml.safe_dump(updated))

    assert "stats" not in chat_registry.built_factories()
    new_factory = chat_registry.factory("stats")
    assert new_factory is not old_factory
    assert chat_registry.agent_label("stats", "main") == "Updated Main"


# -- a preset, copied into a user's store ------------------------------------------------

PRESET = """
settings:
  default_agent: lead
  working_directory: .
  logs_directory: ./logs
  project_tools: {enabled: true, tools_directory: ./tools}
  action_policy:
    policy_file: ../../policies/p.yaml
    tool_effects: {remote_*: read}
providers_file: ../../registry/providers.yaml
models_file: ../../registry/models.yaml
providers: {use: [openrouter]}
models: {use: [m1, m4]}
routing: {default_system: lead}
tools:
  call_scout: {type: agent, target_agent: scout, description: Ask the scout}
  hosted: {type: mcp, server_command: [python, server.py], description: Runs on the operator's host}
  packaged: {type: mcp, tool_package: tools/hosted, description: A tool package}
  env_tool: {type: function, tool_package: tools/env, name: go, env_vars: {SECRET: "${SECRET}"}}
agents:
  lead:
    name: Lead
    description: Leads the work
    model: m4
    tools: [call_scout, hosted, packaged, env_tool]
  scout:
    name: Scout
    description: Finds sources
    model: m1
    tools: []
"""


def preset_deployment(tmp_path):
    """The test server, plus a preset that reaches for everything only an operator may have."""
    # A private copy's models resolve against the catalog in force.
    write_catalog(tmp_path)
    (tmp_path / "registry").mkdir(exist_ok=True)
    (tmp_path / "registry" / "providers.yaml").write_text(yaml.safe_dump({"providers": {
        "openrouter": {"name": "openrouter", "base_url": "https://example.com/v1",
                       "api_key_env": "TEST_OPENROUTER_KEY"},
        "server": {"name": "server", "base_url": "https://server.example/v1", "api_key_env": "SERVER_KEY"},
    }}), encoding="utf-8")
    (tmp_path / "registry" / "models.yaml").write_text(yaml.safe_dump({"models": {
        "m1": {"name": "model-one", "provider": "openrouter"},
        "m4": {"name": "model-four", "provider": "server"},
    }}), encoding="utf-8")
    directory = tmp_path / "presets" / "team"
    (directory / "skills").mkdir(parents=True)
    (directory / "skills" / "style.md").write_text("Write plainly.", encoding="utf-8")
    (directory / "config.yaml").write_text(PRESET, encoding="utf-8")
    catalog = yaml.safe_load((tmp_path / "routing.yaml").read_text())
    catalog["routing"]["systems"]["team"] = {"config": "presets/team/config.yaml",
                                             "description": "Team work with sources"}
    (tmp_path / "routing.yaml").write_text(yaml.safe_dump(catalog), encoding="utf-8")
    from web_chat.deployment import Deployment

    return Deployment(routing_path=str(tmp_path / "routing.yaml"))


def test_a_preset_is_copied_standalone_into_the_users_store(tmp_path, monkeypatch):
    """A private copy keeps the models and providers the server offers and nothing of the operator's."""
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    for name, text in (("base", BASE), ("builder", BUILDER)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "config.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(CATALOG_WITH_BUILDER, encoding="utf-8")
    deployment = preset_deployment(tmp_path)
    alice = space_of(deployment, "alice", admin=False)
    access = alice._builder_access()

    copied = access.copy_into_store("team", "team", override=True)
    assert copied.override_of == "team" and copied.status == "draft"
    assert copied.origin.user_id == "alice" and copied.origin.source == "team"
    document = yaml.safe_load(alice.built_systems.config_text("team"))
    assert "providers_file" not in document and "models_file" not in document and "routing" not in document
    assert "providers" not in document  # the server's, resolved when the copy is loaded
    assert document["models"] == {"use": ["m1"]}  # m4 runs on a provider only the server uses
    assert document["agents"]["lead"]["model"] == "m1"  # the nearest model this server offers
    settings = document["settings"]
    assert "project_tools" not in settings and "action_policy" not in settings and "logs_directory" not in settings
    assert settings["allow_path_override"] is True and settings["config_directory"] == "."
    assert settings["working_directory"] == "."
    tools = document["tools"]
    assert "hosted" not in tools  # a host command belongs to the operator
    assert "env_vars" not in tools["env_tool"] and tools["env_tool"]["name"] == "go"
    assert set(tools) == {"call_scout", "packaged", "env_tool"}
    assert (alice.built_systems.directory("team") / "skills" / "style.md").is_file()
    # The copy loads as a private system of this account, and only this account sees it.
    assert access.load("team").get_default_agent() == "lead"
    assert "team" not in space_of(deployment, "bob", admin=False).built_systems.list()


def test_builder_fork_copies_a_preset_and_keeps_it_as_your_version(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    for name, text in (("base", BASE), ("builder", BUILDER)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "config.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(CATALOG_WITH_BUILDER, encoding="utf-8")
    deployment = preset_deployment(tmp_path)
    alice = space_of(deployment, "alice", admin=False)
    access = alice._builder_access()

    separate = json.loads(call("builder_fork", access, system="team", key="solo", name="Solo"))
    assert separate["created"] == "solo" and "own_version_of" not in separate or separate["own_version_of"] is None
    assert alice.built_systems.get("solo").override_of == ""

    own = json.loads(call("builder_fork", access, system="base", key="base", name="My base"))
    assert own["created"] == "base" and own["own_version_of"] == "base"
    assert own["chat_system"] == access.system_key("base")
    assert alice.built_systems.get("base").override_of == "base"
    # A second copy of the same preset is refused, not silently overwritten.
    assert "already have" in call("builder_fork", access, system="base", key="base", name="Again")
    # Reading a preset's config for the copy is still the way to start.
    assert "agents:" in call("builder_read", access, system="team")


def test_your_own_versions_of_presets_do_not_use_up_the_system_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    for name, text in (("base", BASE), ("builder", BUILDER)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "config.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(CATALOG_WITH_BUILDER, encoding="utf-8")
    deployment = preset_deployment(tmp_path)
    alice = space_of(deployment, "alice", admin=False)
    limited = BuilderAccess(
        store=alice.built_systems,
        catalog=deployment.catalog,
        base_config=deployment.config,
        user_id="alice",
        image="grid-agent:latest",
        record=lambda *_: None,
        changed=lambda: None,
        shared=False,
        max_systems=1,
    )
    assert limited.copy_into_store("team", "team", override=True).override_of == "team"
    assert limited.copy_into_store("base", "base", override=True).override_of == "base"
    assert limited.counted_systems() == 0  # two own versions, none of them a new system
    separate = limited.copy_into_store("team", "team-copy", "Team copy")
    assert separate.override_of == "" and limited.counted_systems() == 1
    with pytest.raises(StoreError, match="At most 1 systems"):
        limited.copy_into_store("base", "base-copy", "Base copy")


def test_only_an_offered_preset_can_be_copied(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    for name, text in (("base", BASE), ("builder", BUILDER)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "config.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(CATALOG_WITH_BUILDER, encoding="utf-8")
    deployment = preset_deployment(tmp_path)
    alice = space_of(deployment, "alice", admin=False)
    with pytest.raises(StoreError, match="No catalog system"):
        alice._builder_access().copy_into_store("ghost")
    assert "not offered" in call("builder_fork", alice._builder_access(), system="builder", key="my-builder",
                                 name="Mine")


TOOLED_PRESET = """
settings:
  default_agent: helper
  working_directory: .
  project_tools: {enabled: true, tools_directory: ./tools}
providers_file: ../../registry/providers.yaml
models_file: ../../registry/models.yaml
providers: {use: [openrouter]}
models: {use: [m1]}
tools:
  scribble: {type: function, description: Writes a note}
  hosted: {type: mcp, server_command: [python, server.py], description: Runs on the operator's host}
agents:
  helper:
    name: Helper
    description: Writes notes
    model: m1
    tools: [scribble, hosted]
"""


def test_a_copy_keeps_the_project_tools_the_preset_ships_with(tmp_path, monkeypatch):
    """A customized preset keeps its own tools - bash_tool, file_read - and drops everything else."""
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    for name, text in (("base", BASE), ("builder", BUILDER)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "config.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(CATALOG_WITH_BUILDER, encoding="utf-8")
    tools = tmp_path / "presets" / "helper" / "tools"
    tools.mkdir(parents=True)
    (tools / "notes.py").write_text("def scribble(text: str) -> str:\n    return text\n", encoding="utf-8")
    (tools.parent / "config.yaml").write_text(TOOLED_PRESET, encoding="utf-8")
    catalog = yaml.safe_load((tmp_path / "routing.yaml").read_text())
    catalog["routing"]["systems"]["helper"] = {"config": "presets/helper/config.yaml",
                                               "description": "Notes with the server's own tools"}
    (tmp_path / "routing.yaml").write_text(yaml.safe_dump(catalog), encoding="utf-8")
    deployment = preset_deployment(tmp_path)
    alice = space_of(deployment, "alice", admin=False)
    access = alice._builder_access()
    assert access.trusted_project_tools()["helper"] == tools.resolve()

    copied = access.copy_into_store("helper", "helper", override=True)
    assert copied.override_of == "helper"
    document = yaml.safe_load(alice.built_systems.config_text("helper"))
    assert Path(document["settings"]["project_tools"]["tools_directory"]) == tools.resolve()
    assert document["tools"]["scribble"]["type"] == "function"  # the preset's own project tool stays
    assert "hosted" not in document["tools"]  # a command on the operator's host still goes
    loaded = access.load("helper")
    assert list(loaded.config.agents["helper"].tools) == ["scribble"]
    assert loaded.project_tools_loader.get_all_tools()["scribble"]("note") == "note"

    # A directory of the account's own would load its Python into the server: refused.
    document["settings"]["project_tools"] = {"enabled": True, "tools_directory": "./tools"}
    with pytest.raises(StoreError, match="shared project tools"):
        access.validate(yaml.safe_dump(document), "helper")
    own = alice.built_systems.directory("helper") / "mine"
    own.mkdir()
    document["settings"]["project_tools"] = {"enabled": True, "tools_directory": str(own)}
    with pytest.raises(StoreError, match="shared project tools"):
        access.validate(yaml.safe_dump(document), "helper")



def test_a_preset_is_edited_as_the_users_own_copy_without_a_fork(tmp_path, monkeypatch):
    """Reading a preset gives the copy; the first write keeps it as the account's
    own active version of the preset, still editable - no builder_fork in between."""
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    for name, text in (("base", BASE), ("builder", BUILDER)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "config.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(CATALOG_WITH_BUILDER, encoding="utf-8")
    deployment = preset_deployment(tmp_path)
    alice = space_of(deployment, "alice", admin=False)
    access = alice._builder_access()

    # Nothing is copied yet; reading the preset already shows the copy's config.
    read = call("builder_read", access, system="team")
    assert "agents:" in read and "providers_file" not in read and "routing" not in read
    assert not alice.built_systems.exists("team")

    # Saving it makes the copy, active at once, under the preset's own key.
    document = yaml.safe_load(read)
    document["agents"]["lead"]["description"] = "Leads with my own rules"
    written = json.loads(call("builder_write", access, system="team", path="config.yaml",
                              content=yaml.safe_dump(document)))
    assert written["written"] == "config.yaml"
    manifest = alice.built_systems.get("team")
    assert manifest.override_of == "team" and manifest.status == "published"
    assert yaml.safe_load(alice.built_systems.config_text("team"))["agents"]["lead"]["description"] \
        == "Leads with my own rules"

    # The copy stays editable although it is active - a skill beside the config too.
    assert json.loads(call("builder_write", access, system="team", path="README.md", content="# Mine"))["written"] == "README.md"
    assert (alice.built_systems.directory("team") / "README.md").read_text(encoding="utf-8") == "# Mine"

    # From then on the builder reads the user's copy, not the preset.
    assert "Leads with my own rules" in call("builder_read", access, system="team")
    assert "Leads with my own rules" not in (tmp_path / "presets" / "team" / "config.yaml").read_text(encoding="utf-8")
    # The admin's shared store is untouched, and another account still sees the preset.
    assert not deployment.created_store.exists("team")
    assert not space_of(deployment, "bob", admin=False).built_systems.exists("team")
