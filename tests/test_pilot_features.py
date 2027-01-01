"""Пилот: знакомство, оценки, админские границы и Usage для не-админа."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from web_chat.deployment import Deployment
from web_chat.identity import User
from web_chat.personal_agents import PersonalAgentError, PersonalAgentSpec
from web_chat.pilot import PilotStore, SLIDES
from web_chat.server import WebChatServer
from web_chat.space import SpaceLayout, UserSpace
from web_chat.spaces import SpacePool

SAME_SITE = {"Origin": "http://testserver"}

CONFIG = """
settings:
  default_agent: helper
  working_directory: .
  allow_path_override: true
  mcp_enabled: false
isolation:
  enabled: false
personal_agents:
  enabled: true
  templates:
    solo: [helper]
  models: [m1]
  max_agents: 2
  max_instructions_chars: 200
prompt_templates:
  base: You are a careful assistant.
tools:
  file_read:
    type: function
    description: Read a file
  bash_tool:
    type: function
    description: Run a command
agents:
  helper:
    name: Helper
    model: m1
    tools: [file_read, bash_tool]
models:
  m1:
    name: model-one
    provider: openrouter
providers:
  openrouter:
    name: openrouter
    base_url: https://example.com/v1
    api_key_env: TEST_OPENROUTER_KEY
"""


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    system = tmp_path / "solo"
    system.mkdir()
    (system / "config.yaml").write_text(CONFIG, encoding="utf-8")
    return Deployment(config_path=str(system / "config.yaml"), routing_path=None)


def space_of(deployment: Deployment, user_id: str) -> UserSpace:
    root = Path(deployment.config_path).parent.parent / "users" / user_id
    return UserSpace(deployment, user_id=user_id, layout=SpaceLayout.under(root))


def two_role_client(deployment: Deployment, pilot: PilotStore | None = None) -> TestClient:
    async def identify(connection):
        name = connection.headers["X-Test-User"]
        role = connection.headers.get("X-Test-Role", "user")
        return User(id=name, username=name, role=role)

    server = WebChatServer(
        deployment,
        SpacePool(lambda user_id: space_of(deployment, user_id)),
        identify=identify,
        warm_user=None,
        trusted_hosts=("testserver",),
        pilot=pilot or PilotStore(),
    )
    return TestClient(server.app, headers=SAME_SITE)


# -- PilotStore --------------------------------------------------------------------


def test_store_seen_opened_and_summary(tmp_path):
    store = PilotStore(tmp_path / "pilot.sqlite")
    assert store.seen("u1") is False
    store.mark_opened("u1")
    assert store.seen("u1") is False
    store.mark_seen("u1")
    assert store.seen("u1") is True
    store.mark_opened("u1")
    summary = store.summary()
    assert summary["tour"]["seen_users"] == 1
    assert summary["tour"]["opens"] == 2
    assert summary["tour"]["opened_users"] == 1
    store.close()

    # Переживает перезапуск: база на диске.
    again = PilotStore(tmp_path / "pilot.sqlite")
    assert again.seen("u1") is True
    again.close()


def test_store_rating_toggles_and_clears(tmp_path):
    store = PilotStore(tmp_path / "pilot.sqlite")
    assert store.rate("u1", "c1", "m1", 1) == 1
    assert store.rating_of("u1", "c1", "m1") == 1
    assert store.rate("u1", "c1", "m1", -1) == -1
    assert store.ratings_for("u1", "c1") == {"m1": -1}
    assert store.ratings_for("u2", "c1") == {}
    assert store.rate("u1", "c1", "m1", 0) == 0
    assert store.ratings_for("u1", "c1") == {}
    with pytest.raises(Exception):
        store.rate("u1", "c1", "m1", 2)
    store.close()


# -- HTTP: знакомство, оценки, сводка ----------------------------------------------


def test_pilot_state_tour_and_ratings_over_http(deployment):
    client = two_role_client(deployment)
    alice = {"X-Test-User": "alice"}
    admin = {"X-Test-User": "boss", "X-Test-Role": "admin"}

    state = client.get("/api/pilot", headers=alice).json()
    assert state["seen"] is False
    assert [slide["id"] for slide in state["slides"]] == [slide["id"] for slide in SLIDES]
    assert len(state["slides"]) == 5
    assert state["is_admin"] is False

    assert client.post("/api/pilot/tour/opened", headers=alice).json()["ok"] is True
    assert client.get("/api/pilot", headers=alice).json()["seen"] is False
    assert client.post("/api/pilot/seen", headers=alice).json()["seen"] is True
    assert client.get("/api/pilot", headers=alice).json()["seen"] is True

    # Оценка +1, переключение на -1 и снятие — без отчётов, только значение.
    resp = client.post("/api/pilot/rating", headers=alice,
                       json={"contextId": "chat-1", "messageId": "msg-1", "value": 1})
    assert resp.status_code == 200 and resp.json()["value"] == 1
    assert "report" not in json.dumps(resp.json()).lower()
    assert client.post("/api/pilot/rating", headers=alice,
                       json={"contextId": "chat-1", "messageId": "msg-1", "value": -1}).json()["value"] == -1
    assert client.get("/api/pilot/ratings?context_id=chat-1", headers=alice).json()["ratings"] == {"msg-1": -1}
    assert client.post("/api/pilot/rating", headers=alice,
                       json={"contextId": "chat-1", "messageId": "msg-1", "value": 0}).json()["value"] == 0
    assert client.get("/api/pilot/ratings?context_id=chat-1", headers=alice).json()["ratings"] == {}

    # Сводка — только админу.
    assert client.get("/api/pilot/summary", headers=alice).status_code == 403
    client.post("/api/pilot/rating", headers=alice,
                json={"contextId": "chat-1", "messageId": "msg-2", "value": 1})
    summary = client.get("/api/pilot/summary", headers=admin)
    assert summary.status_code == 200
    body = summary.json()
    assert body["ratings"]["up"] == 1
    assert body["tour"]["seen_users"] == 1


# -- Админские границы --------------------------------------------------------------


def test_non_admin_cannot_open_tasks_map_or_agents(deployment):
    client = two_role_client(deployment)
    user = {"X-Test-User": "alice"}
    admin = {"X-Test-User": "boss", "X-Test-Role": "admin"}

    assert client.get("/api/agents", headers=user).status_code == 403
    assert client.post("/api/agents", headers=user, json={}).status_code == 403
    assert client.get("/api/tasks", headers=user).status_code == 403
    assert client.post("/api/tasks", headers=user, json={}).status_code == 403
    assert client.get("/api/projects/p1/map", headers=user).status_code == 403

    for path in ("/tasks", "/map"):
        response = client.get(path, headers=user, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/"
        assert client.get(path, headers=admin).status_code == 200


def test_bootstrap_marks_admin_and_limits_personal_agents(deployment):
    client = two_role_client(deployment)
    user = {"X-Test-User": "alice"}
    admin = {"X-Test-User": "boss", "X-Test-Role": "admin"}

    assert client.get("/api/chat/bootstrap", headers=user).json()["is_admin"] is False
    assert client.get("/api/chat/bootstrap", headers=user).json()["personal_agents"] is False
    assert client.get("/api/chat/bootstrap", headers=admin).json()["is_admin"] is True


def test_personal_agents_are_hidden_and_removed_for_non_admin(deployment):
    space = space_of(deployment, "alice")
    spec = PersonalAgentSpec(name="Mine", system="solo", template="helper", instructions="Be brief.")
    agent = space.change_personal_agents(lambda agents: agents.create(spec, space.registry.config))
    assert agent.key.startswith("my_")
    assert agent.key in space.registry.agents("solo")

    # Переключение роли на обычного пользователя убирает my_* из реестра и API.
    assert space.personal_agents.set_admin(False) is True
    space.change_personal_agents(lambda agents: None)
    assert space.personal_agents.list() == []
    assert space.personal_agents.keys() == set()
    assert agent.key not in space.registry.agents("solo")
    with pytest.raises(PersonalAgentError, match="admins only"):
        space.personal_agents.create(spec, space.registry.config)
    space.personal_agents.apply("solo", space.registry.config("solo"))
    assert agent.key not in space.registry.config("solo").config.agents
    with pytest.raises(PersonalAgentError, match="admins only"):
        space.personal_agents.update(agent.key, spec, space.registry.config)


def test_same_user_loses_personal_agents_when_not_admin_anymore(deployment):
    client = two_role_client(deployment)
    admin = {"X-Test-User": "alice", "X-Test-Role": "admin"}
    user = {"X-Test-User": "alice", "X-Test-Role": "user"}
    spec = PersonalAgentSpec(name="Mine", system="solo", template="helper", instructions="Be brief.").model_dump()

    created = client.post("/api/agents", headers=admin, json=spec)
    assert created.status_code == 201
    key = created.json()["key"]

    # Тот же пользователь после понижения прав: my_* больше не в списке и не запускается.
    assert client.get("/api/agents", headers=user).status_code == 403
    boot = client.get("/api/chat/bootstrap", headers=user).json()
    assert boot["personal_agents"] is False
    keys = [agent["key"] for system in boot["systems"] for agent in system.get("agents", [])]
    assert key not in keys


def test_pilot_ui_files_cover_five_svg_slides_and_dynamic_css():
    js = Path(__file__).resolve().parent.parent / "apps" / "web_chat" / "js" / "ui" / "pilot.js"
    css = Path(__file__).resolve().parent.parent / "apps" / "web_chat" / "styles" / "pilot.css"
    text = js.read_text(encoding="utf-8")
    assert text.count("<svg viewBox") >= 5
    for topic in ("Проекты и инструкции", "Системы и субагенты", "/workspace", "Ноды", "Модели и размышления"):
        assert topic in text
    assert "grid:profile-ready" in text
    assert "/static/styles/pilot.css" in text
    assert "pilot.css" in css.name
    # index.html не правится: стили подключаются из JS, новый индикатор не нужен.
    index = (Path(__file__).resolve().parent.parent / "apps" / "web_chat" / "index.html").read_text(encoding="utf-8")
    assert "pilot.css" not in index


def test_usage_filters_to_connected_personal_providers_for_non_admin():
    root = Path(__file__).resolve().parent.parent / "apps" / "web_chat" / "js" / "usage"
    quotas = (root / "quotas.js").read_text(encoding="utf-8")
    page = (root / "page.js").read_text(encoding="utf-8")
    assert "personalOnly" in quotas and 'source.kind !== "server"' in quotas
    assert "source.connected === true" in quotas
    assert "personalOnly: report !== null && !report.can_view_all" in page
