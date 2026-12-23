"""Узкий редактор цепочек моделей: общий каталог, CAS, права не-админа.

Все пути — во временной папке теста, HOME и GRID_CONFIG_DIR изолированы,
env очищен от ключей провайдеров и чужих файлов реестра: к прод-данным
тесты не обращаются. Комментарии по-русски — по правилам задачи.
"""

import pytest
import yaml
from fastapi.testclient import TestClient

from core.model_registry import ensure_model_keys_resolvable
from pathlib import Path

from web_chat.identity import User
from web_chat.server import WebChatServer
from web_chat.space import SpaceLayout, UserSpace
from web_chat.spaces import SpacePool
from web_chat.system_activity import SystemActivity

SAME_SITE = {"Origin": "http://testserver"}
ROOT = {"X-Test-User": "root"}
ALICE = {"X-Test-User": "alice"}


MODELS = {
    "m1": {"name": "model-one", "provider": "openrouter"},
    "m2": {"name": "model-two", "provider": "openrouter"},
    "m3": {"name": "model-three", "provider": "openrouter"},
    "m4": {"name": "model-four", "provider": "opencode-user"},
    "r": {"name": "router-model", "provider": "openrouter"},
    "secret-op": {"name": "operator-model", "provider": "operator-prov"},
}

PROVIDERS = {
    "openrouter": {"name": "openrouter", "base_url": "https://example.com/v1", "api_key": "test-key"},
    "opencode-user": {"name": "opencode-user", "base_url": "https://example.com/v1", "api_key": "test-key"},
    "operator-prov": {
        "name": "operator-prov", "base_url": "https://example.com/v1", "api_key": "test-key",
        "operator_only": True,
    },
}

# Комментарий в первой строке обязан пережить запись цепочки.
BASE_TEXT = """\
# комментарий развертывания: запись цепочки его не теряет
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
models_file: ../catalog/models.yaml
providers_file: ../catalog/providers.yaml
models:
  use: [m1, m2]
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
"""

ROUTING_TEXT = """\
settings:
  default_agent: helper
models_file: catalog/models.yaml
providers_file: catalog/providers.yaml
routing:
  model: r
  systems_dir: systems
  default_system: base
  systems:
    base:
      config: base/config.yaml
      description: General work
personal_agents:
  enabled: true
  templates:
    base: [helper, coordinator]
  models: [m2]
  max_systems: 2
  max_system_members: 3
  max_instructions_chars: 200
"""


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    """Очищенное окружение и изолированный HOME на каждый тест."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GRID_CONFIG_DIR", str(home / ".grid" / "config"))
    for name in (
        "GRID_MODELS_FILE", "GRID_PROVIDERS_FILE", "GRID_HOME",
        "OPENROUTER_API_KEY", "OPENCODE_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    try:
        from utils.grid_paths import get_grid_home

        get_grid_home.cache_clear()
    except Exception:
        pass
    yield
    try:
        from utils.grid_paths import get_grid_home

        get_grid_home.cache_clear()
    except Exception:
        pass


@pytest.fixture
def deployment(tmp_path):
    from web_chat.deployment import Deployment

    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog" / "models.yaml").write_text(
        yaml.safe_dump({"models": MODELS}, sort_keys=False), encoding="utf-8"
    )
    (tmp_path / "catalog" / "providers.yaml").write_text(
        yaml.safe_dump({"providers": PROVIDERS}, sort_keys=False), encoding="utf-8"
    )
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "config.yaml").write_text(BASE_TEXT, encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(ROUTING_TEXT, encoding="utf-8")
    return Deployment(routing_path=str(tmp_path / "routing.yaml"))


def space_of(deployment, user_id, *, admin=False, activity=None):
    root = Path(deployment.routing_path).parent / "users" / user_id
    return UserSpace(
        deployment, user_id=user_id, layout=SpaceLayout.under(root), admin=admin, activity=activity,
    )


def client_for(deployment, tmp_path):
    activity = SystemActivity(tmp_path / "activity.json")
    roles = {"root": "admin", "alice": "user", "bob": "user"}

    async def identify(connection):
        name = connection.headers["X-Test-User"]
        return User(id=name, username=name, role=roles[name])

    server = WebChatServer(
        deployment,
        SpacePool(
            lambda user_id: space_of(
                deployment, user_id, admin=roles[user_id] == "admin", activity=activity
            )
        ),
        identify=identify,
        warm_user=None,
        activity=activity,
        submissions_dir=tmp_path / "submissions",
        trusted_hosts=("testserver",),
    )
    return TestClient(server.app, headers=SAME_SITE)


# --- Чистая функция технического разрешения ссылок ---


def test_ensure_adds_only_missing_registry_keys():
    document = {"models": {"use": ["m1"]}}
    assert ensure_model_keys_resolvable(document, ["m2", "m1", "m3"], registry_keys={"m1", "m2", "m3"})
    assert document["models"]["use"] == ["m1", "m2", "m3"]


def test_ensure_never_narrows_wildcard_or_whole_registry():
    wildcard = {"models": {"use": "*"}}
    assert not ensure_model_keys_resolvable(wildcard, ["m9"], registry_keys={"m9"})
    assert wildcard == {"models": {"use": "*"}}
    whole = {"models_file": "catalog/models.yaml", "models": {}}
    assert not ensure_model_keys_resolvable(whole, ["m9"], registry_keys={"m9"})
    assert whole == {"models_file": "catalog/models.yaml", "models": {}}


def test_ensure_creates_use_only_for_keys_outside_inline_and_refine():
    document = {"models": {"m1": {"provider": "openrouter"}, "refine": {"m2": {}}}}
    assert ensure_model_keys_resolvable(document, ["m1", "m2", "m3"], registry_keys={"m1", "m2", "m3"})
    assert document["models"]["use"] == ["m3"]


def test_ensure_ignores_keys_absent_from_the_registry():
    document = {"models": {"use": ["m1"]}}
    assert not ensure_model_keys_resolvable(document, ["ghost"], registry_keys={"m1"})
    assert document["models"]["use"] == ["m1"]


# --- Администратор: чтение каталога и CAS-запись ---


def test_admin_catalog_is_the_common_registry_not_models_use(deployment):
    chain = deployment.model_chain("base", "coordinator")
    assert chain["model_keys"] == ["m1", "m2"]
    # m3/m4/secret-op в models.use системы не входят, но в общем реестре есть.
    assert {"m1", "m2", "m3", "m4", "secret-op", "r"} == set(chain["catalog"])
    assert len(chain["revision"]) == 64
    with pytest.raises(KeyError):
        deployment.model_chain("base", "ghost-agent")
    with pytest.raises(ValueError):
        deployment.model_chain("__catalog__", "helper")


def test_admin_save_chain_preserves_everything_else(deployment, tmp_path):
    from web_chat.deployment import ModelChainConflict

    revision = deployment.model_chain("base", "helper")["revision"]
    new_revision = deployment.save_model_chain("base", "helper", ["m3", "m1"], revision=revision)
    assert new_revision != revision
    text = (tmp_path / "base" / "config.yaml").read_text(encoding="utf-8")
    assert "# комментарий развертывания" in text
    document = yaml.safe_load(text)
    assert document["agents"]["helper"]["model"] == ["m3", "m1"]
    assert document["agents"]["helper"]["description"] == "Does the work"
    assert document["agents"]["helper"]["tools"] == ["grid_systems_catalog"]
    assert document["agents"]["coordinator"]["model"] == ["m1", "m2"]
    assert document["settings"] == yaml.safe_load(BASE_TEXT)["settings"]
    assert document["prompt_templates"] == yaml.safe_load(BASE_TEXT)["prompt_templates"]
    # Технический use дополнен только недостающим ключом, ничего не сужено.
    assert document["models"]["use"] == ["m1", "m2", "m3"]
    # И устаревшая ревизия, и битые цепочки не пишут ничего.
    with pytest.raises(ModelChainConflict):
        deployment.save_model_chain("base", "helper", ["m2"], revision=revision)
    fresh = deployment.model_chain("base", "helper")["revision"]
    for bad in ([], ["m1", "m1"], ["no-such-model"]):
        with pytest.raises(ValueError):
            deployment.save_model_chain("base", "helper", bad, revision=fresh)
    assert (tmp_path / "base" / "config.yaml").read_text(encoding="utf-8") == text


def test_http_admin_model_chain_roundtrip_and_conflicts(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    headers = ROOT
    got = client.get("/api/settings/model-chain?target=base&agent_key=helper", headers=headers)
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["model_keys"] == ["m1"]
    assert "secret-op" in body["catalog"]  # админ видит весь общий реестр
    assert "m3" in body["catalog"]
    saved = client.put(
        "/api/settings/model-chain", headers=headers,
        json={"target": "base", "agent_key": "helper", "model_keys": ["m3", "m2"], "revision": body["revision"]},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["model_keys"] == ["m3", "m2"]
    assert saved.json()["revision"] != body["revision"]
    stale = client.put(
        "/api/settings/model-chain", headers=headers,
        json={"target": "base", "agent_key": "helper", "model_keys": ["m1"], "revision": body["revision"]},
    )
    assert stale.status_code == 409
    unknown_agent = client.put(
        "/api/settings/model-chain", headers=headers,
        json={"target": "base", "agent_key": "ghost", "model_keys": ["m1"], "revision": saved.json()["revision"]},
    )
    assert unknown_agent.status_code == 404
    bad_model = client.put(
        "/api/settings/model-chain", headers=headers,
        json={"target": "base", "agent_key": "helper", "model_keys": ["ghost"], "revision": saved.json()["revision"]},
    )
    assert bad_model.status_code == 400


# --- Аккаунт: каталог без operator-only, запись только в свою копию ---


def test_http_user_catalog_filters_operator_only_but_not_models_use(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    got = client.get("/api/settings/model-chain?target=base&agent_key=helper", headers=ALICE)
    assert got.status_code == 200, got.text
    catalog = got.json()["catalog"]
    assert "m3" in catalog and "m4" in catalog  # ключи общего реестра вне models.use пресета
    assert "secret-op" not in catalog  # operator-only провайдер аккаунту не предлагается
    payload = client.get("/api/settings?target=base", headers=ALICE).json()
    assert "m3" in payload["meta"]["model_keys"]
    assert "secret-op" not in payload["meta"]["model_keys"]


def test_http_user_save_chain_writes_only_own_copy(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    got = client.get("/api/settings/model-chain?target=base&agent_key=helper", headers=ALICE).json()
    saved = client.put(
        "/api/settings/model-chain", headers=ALICE,
        json={"target": "base", "agent_key": "helper", "model_keys": ["m3", "m1"], "revision": got["revision"]},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["model_keys"] == ["m3", "m1"]
    assert saved.json()["target"] == "base"
    # Файл оператора не тронут: изменился только документ копии аккаунта.
    operator_text = (tmp_path / "base" / "config.yaml").read_text(encoding="utf-8")
    assert operator_text == BASE_TEXT
    payload = client.get("/api/settings?target=base", headers=ALICE).json()
    assert payload["config"]["agents"]["helper"]["model"] == ["m3", "m1"]
    assert payload["config"]["agents"]["helper"]["description"] == "Does the work"
    assert payload["config"]["agents"]["coordinator"]["model"] == ["m1", "m2"]
    assert payload["config"]["models"]["use"] == ["m1", "m2", "m3"]
    # Повторная запись по старой ревизии — конфликт, а не молчаливая перезапись.
    stale = client.put(
        "/api/settings/model-chain", headers=ALICE,
        json={"target": "base", "agent_key": "helper", "model_keys": ["m2"], "revision": got["revision"]},
    )
    assert stale.status_code == 409


def test_http_user_cannot_choose_operator_only_or_unknown_model(deployment, tmp_path):
    client = client_for(deployment, tmp_path)
    got = client.get("/api/settings/model-chain?target=base&agent_key=helper", headers=ALICE).json()
    for keys in (["secret-op"], ["no-such-model"], ["m1", "m1"], []):
        refused = client.put(
            "/api/settings/model-chain", headers=ALICE,
            json={"target": "base", "agent_key": "helper", "model_keys": keys, "revision": got["revision"]},
        )
        assert refused.status_code in (400, 422), (keys, refused.status_code, refused.text)
    after = client.get("/api/settings/model-chain?target=base&agent_key=helper", headers=ALICE).json()
    assert after["model_keys"] == ["m1"]
    assert after["revision"] == got["revision"]


def test_store_write_config_cas_refuses_stale_expected(tmp_path):
    """Штатное хранилище: запись с чужим expected не трогает файл."""
    from core.system_store import SystemStore

    from core.system_store import SystemManifest

    store = SystemStore(tmp_path / "users" / "alice" / "systems")
    created = store.create(SystemManifest(key="mine", name="Mine"), "agents: {}\nsettings: {}\n")
    before = store.config_text(created.key)
    with pytest.raises(RuntimeError):
        store.write_config(created.key, "agents: {}\nsettings: {default_agent: x}\n", expected="stale")
    assert store.config_text(created.key) == before
