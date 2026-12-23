"""Предпочтения модели чата v2: карта per system/agent + orchestrate, снимок очереди, strict manual.

Изоляция по BASELINE: всё во временных папках, HOME/GIRD_CONFIG_DIR тестовые,
env провайдеров очищен autouse-фикстурой ниже; продовых путей тесты не трогают.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
import yaml

from web_chat import model_preference as mp


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GRID_CONFIG_DIR", str(home / ".grid" / "config"))
    for name in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "GRID_MODELS_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TEST_OPENAI_KEY", "test-key")


CATALOG = {
    "glm-high": {"name": "glm", "provider": "p", "reasoning": {"effort": "high"}},
    "glm-low": {"name": "glm", "provider": "p", "reasoning": {"effort": "low"}},
    "plain": {"name": "plain", "provider": "p"},
    "noreason": {"name": "nr", "provider": "p", "reasoning": {"enabled": False}},
}


# --- чистая карта предпочтений ----------------------------------------------


def test_map_roundtrip_and_missing_pair_is_auto():
    prefs = mp.ModelPreferences.from_dict(
        {
            "targets": {"base": {"helper": {"mode": "manual", "model_key": "glm-low", "effort": "low"}}},
            "orchestrate": {"mode": "manual", "model_key": "glm-high"},
        }
    )
    assert prefs.for_target("base", "helper").model_key == "glm-low"
    assert prefs.for_target("base", "other").mode == "auto"
    assert prefs.for_target(None, None).mode == "auto"
    assert prefs.orchestrate.model_key == "glm-high"
    assert mp.ModelPreferences.from_dict(prefs.to_dict()) == prefs


def test_map_rejects_bad_shapes():
    with pytest.raises(mp.ModelPreferenceError):
        mp.ModelPreferences.from_dict({"targets": {"base": {"helper": {"mode": "manual"}}}})
    with pytest.raises(mp.ModelPreferenceError):
        mp.ModelPreferences.from_dict({"targets": {"base": {"helper": {"mode": "auto", "model_key": "x"}}}})
    with pytest.raises(mp.ModelPreferenceError):
        mp.ModelPreferences.from_dict({"bogus": {}})
    with pytest.raises(mp.ModelPreferenceError):
        mp.ModelPreferences.from_dict({"orchestrate": {"mode": "manual", "model_key": "x", "effort": "turbo"}})
    with pytest.raises(mp.ModelPreferenceError):
        mp.stored_preferences({mp.KEY: {"targets": []}})


def test_with_target_auto_removes_entry_and_keeps_others():
    prefs = mp.default_preferences().with_target(
        "base", "helper", mp.TargetPreference("manual", "m1")
    ).with_target("base", "other", mp.TargetPreference("manual", "m2"))
    prefs = prefs.with_target("base", "helper", mp.TargetPreference())
    assert prefs.for_target("base", "helper").mode == "auto"
    assert prefs.for_target("base", "other").model_key == "m2"


def test_resolve_manual_variant_override_and_disabled():
    # effort совпал с вариантом каталога -> вариант-ключ
    assert mp.resolve_manual(CATALOG, mp.TargetPreference("manual", "glm-high", "low")) == ("glm-low", "low")
    # effort без варианта -> тот же ключ, усилие override-ом
    assert mp.resolve_manual(CATALOG, mp.TargetPreference("manual", "plain", "high")) == ("plain", "high")
    # effort=None -> каталожное усилие ключа
    assert mp.resolve_manual(CATALOG, mp.TargetPreference("manual", "glm-high")) == ("glm-high", "high")
    assert mp.resolve_manual(CATALOG, mp.TargetPreference("manual", "plain")) == ("plain", None)
    with pytest.raises(mp.ModelPreferenceError):
        mp.resolve_manual(CATALOG, mp.TargetPreference("manual", "noreason", "high"))
    with pytest.raises(mp.ModelPreferenceError):
        mp.resolve_manual(CATALOG, mp.TargetPreference("manual", "ghost"))
    assert mp.efforts_for(CATALOG, "glm-high") == ["low", "high"]
    assert mp.efforts_for(CATALOG, "noreason") == []


def test_snapshot_roundtrip_keeps_whole_map():
    prefs = mp.ModelPreferences.from_dict(
        {"targets": {"base": {"helper": {"mode": "manual", "model_key": "glm-low"}}}}
    )
    snap = mp.selection_snapshot(prefs, system_key="base", agent_key="helper")
    assert mp.snapshot_target(snap) == ("base", "helper")
    assert mp.preferences_from_snapshot(snap) == prefs
    assert mp.preferences_from_snapshot({"nope": 1}) is None
    assert mp.snapshot_target(None) == (None, None)


# --- снимок очереди ----------------------------------------------------------


class _StubManager:
    def __init__(self):
        self.metadata = {}

    def get_context_metadata(self, context_id):
        return dict(self.metadata)

    def update_context_metadata(self, context_id, patch):
        self.metadata.update(patch)


def test_queue_snapshot_survives_requeue_and_later_map_change():
    from web_chat.delivery import MessageQueue

    queue = MessageQueue(_StubManager(), "ctx")
    prefs_then = mp.ModelPreferences.from_dict(
        {"targets": {"base": {"helper": {"mode": "manual", "model_key": "glm-low", "effort": "low"}}}}
    )
    snap = mp.selection_snapshot(prefs_then, system_key="base", agent_key="helper")
    item = queue.add("hello", [], "after_turn", selection=snap)
    # Пользователь позже меняет настройки чата: снимок уже взят.
    prefs_now = mp.default_preferences()
    pub = queue.public()
    assert pub[0]["selection"] == snap
    assert mp.preferences_from_snapshot(pub[0]["selection"]) == prefs_then
    assert mp.preferences_from_snapshot(pub[0]["selection"]) != prefs_now
    # Перестановка (как при отказе preamble) сохраняет снимок.
    queue.remove(item["id"])
    queue.add("hello", [], "after_turn", front=True, selection=item.get("selection"))
    assert queue.public()[0]["selection"] == snap


# --- фабрика: strict manual ---------------------------------------------------


CONFIG = {
    "settings": {"default_agent": "test-agent"},
    "prompt_templates": {"base": "You are a careful assistant."},
    "providers": {
        "test-provider": {
            "name": "test-provider", "base_url": "https://example.com/v1",
            "api_key_env": "TEST_OPENAI_KEY",
        },
        "chatgpt-plan": {
            "name": "ChatGPT Plan", "base_url": "https://example.com/codex",
            "auth": "chatgpt",
        },
    },
    "models": {
        "model-a": {"name": "model-a", "provider": "test-provider", "reasoning": {"effort": "none"}},
        "model-b": {"name": "model-b", "provider": "test-provider", "reasoning": {"effort": "low"}},
        "plan-only": {"name": "plan-only", "provider": "chatgpt-plan"},
    },
    "agents": {
        "test-agent": {
            "name": "Test Agent", "description": "test",
            "model": ["model-a", "model-b"],
            "instructions": "You are a test agent.",
            "tools": [],
        }
    },
}


def _factory(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from core.agent_factory import AgentFactory
    from core.config import Config

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
    factory = AgentFactory(Config(str(path)))
    built_agents = []

    class FakeAgent:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.model = kwargs["model"]
            built_agents.append(self)

    monkeypatch.setattr("core.agent_factory.Agent", FakeAgent)
    monkeypatch.setattr(
        "core.factory.models.VisionChatCompletionsModel",
        lambda *a, **k: Mock(name="sdk-model"),
    )
    return factory, built_agents


def test_manual_override_builds_exactly_the_chosen_model(tmp_path, monkeypatch):
    from core.fallback_model import ModelOverride

    factory, built = _factory(tmp_path, monkeypatch)
    agent = asyncio.run(factory.create_agent("test-agent", model_override=ModelOverride("model-b", "high")))
    assert agent._grid_model_keys == ["model-b"]
    assert agent._grid_model_override == {"key": "model-b", "effort": "high"}
    candidate = agent.model.candidates[0]
    assert candidate.key == "model-b"
    assert candidate.settings.reasoning.effort == "high"  # override бьёт каталожное low
    assert len(agent.model.candidates) == 1  # цепочка model-a не участвует


def test_manual_override_unavailable_refuses_instead_of_fallback(tmp_path, monkeypatch):
    from core.agent_factory import AgentError
    from core.fallback_model import ModelOverride

    factory, built = _factory(tmp_path, monkeypatch)
    # plan-only: провайдер вне плана пользователя — раньше это давало skipped,
    # в strict-manual кандидатов не остаётся и build обязан отказать.
    with pytest.raises(AgentError):
        asyncio.run(factory.create_agent("test-agent", model_override=ModelOverride("plan-only")))
    assert built == []


def test_auto_agent_cache_is_not_polluted_by_manual(tmp_path, monkeypatch):
    from core.fallback_model import ModelOverride

    factory, built = _factory(tmp_path, monkeypatch)
    auto1 = asyncio.run(factory.create_agent("test-agent"))
    manual = asyncio.run(factory.create_agent("test-agent", model_override=ModelOverride("model-b")))
    auto2 = asyncio.run(factory.create_agent("test-agent"))
    assert auto1 is auto2 and manual is not auto1
    assert auto1._grid_model_keys == ["model-a", "model-b"]


# --- observer: фактическая атрибуция ------------------------------------------


def _raw(delta=""):
    from agents import RawResponsesStreamEvent

    return RawResponsesStreamEvent(data=SimpleNamespace(type="response.output_text.delta", delta=delta))


def test_observer_frame_and_answer_carry_actual_attribution():
    from core.fallback_model import ModelSelection, model_selection
    from web_chat.observer import WebStreamObserver
    from web_chat.trace import TraceRecorder

    frames = []
    selection = ModelSelection()
    observer = WebStreamObserver(
        TraceRecorder(lambda _e: None), emit_token=lambda _t: None,
        agent_label="Agent", emit_event=frames.append, events=None,
    )
    selection.selected("glm-low", provider="zai", label="user-key", effort="low")
    with model_selection(selection):
        observer.handle_event(_raw("hi"))
    assert frames == [
        {"type": "model", "key": "glm-low", "from": None, "provider": "zai", "label": "user-key", "effort": "low"}
    ]
    assert observer.answer_model() == {
        "key": "glm-low", "from": None, "provider": "zai", "label": "user-key", "effort": "low",
    }
    # skipped первого (главного) агента пишется один раз
    selection.note_skipped([("model-a", "refused")])
    selection.note_skipped([("other", "late")])
    assert selection.skipped_snapshot() == [{"key": "model-a", "reason": "refused"}]


def test_stored_model_selection_whitelist():
    from web_chat.server import stored_model_selection

    msg = SimpleNamespace(metadata={"model_selection": {
        "mode": "manual", "requested_key": "glm-low", "resolved_key": "glm-low",
        "chain": ["glm-low"], "skipped": [{"key": "x", "reason": "r"}, {"bogus": 1}],
        "chosen": "glm-low", "effort": "low", "provider": "zai", "label": "",
        "junk_free": "nope",
    }})
    out = stored_model_selection(msg)
    assert out == {
        "mode": "manual", "requested_key": "glm-low", "resolved_key": "glm-low",
        "chain": ["glm-low"], "skipped": [{"key": "x", "reason": "r"}],
        "chosen": "glm-low", "effort": "low", "provider": "zai",
    }
    assert stored_model_selection(SimpleNamespace(metadata={})) is None
    assert stored_model_selection(SimpleNamespace(metadata={"model_selection": {"mode": "auto"}})) is None


# --- сессия: send не меняет предпочтения; серверная карта решает -------------


class _Socket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = []

    async def accept(self):
        return None

    async def receive_text(self):
        return await self.incoming.get()

    async def send_json(self, payload):
        self.outgoing.append(payload)


def _session_space(manager, captured):
    from web_chat.turns import TurnBoard

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return "ok"

    config = SimpleNamespace(
        get_model=lambda key: object(),
        get_agent=lambda key: SimpleNamespace(model_keys=lambda: ["m-auto"]),
    )

    async def resolve(message, **kwargs):
        return SimpleNamespace(
            system=kwargs.get("system_key") or "base",
            agent=kwargs.get("agent_key") or "helper",
            config=config,
            factory=SimpleNamespace(run_agent=fake_run, request_stop=lambda _id: None),
            routed_system=False,
            routed_agent=kwargs.get("agent_key") is None,
            routed=True, warning="",
        )

    return SimpleNamespace(
        context_manager=lambda: manager,
        registry=SimpleNamespace(
            default_key=lambda: "base",
            selection_is_valid=lambda system, agent: True,
            agent_label=lambda system, agent: "Agent",
        ),
        resolve_turn=resolve,
        # Цепочный каталог пары в порядке, обратном конфигу фейка: снимок на
        # приёме обязан зафиксировать именно его порядок.
        model_chain_catalog=lambda _sys, _agent, context_id=None: {
            "m-b": {"name": "b", "provider": "p"},
            "m-a": {"name": "a", "provider": "p"},
            "glm-low": {"name": "glm", "provider": "p", "reasoning": {"effort": "low"}},
        },
        warm_agent=lambda *a, **k: _done_coro(),
        turns=TurnBoard(),
        user_id="u1",
        admit_turn=lambda _ctx: None,
        workspace_path=".",
        workspace_label_of=lambda _ctx: ".",
        registry_of=lambda _ctx: SimpleNamespace(agent_issues=lambda _s, _a: []),
        update_conversation_metadata=lambda *a, **k: None,
        get_conversation=lambda _ctx: {"title": "t"},
        agent_label=lambda *a, **k: "Agent",
        creation=dict,
    )


async def _done_coro():
    return None


async def _send_and_finish(session, socket, payload):
    await socket.incoming.put(json.dumps(payload))
    for _ in range(200):
        await asyncio.sleep(0.02)
        if any(frame.get("type") == "done" for frame in socket.outgoing):
            return
    raise AssertionError(f"no done frame; outgoing={socket.outgoing!r}")


@pytest.mark.asyncio
async def test_send_cannot_change_preferences_server_map_decides(tmp_path):
    from core.context import ContextManager
    from web_chat.session import ChatSession

    manager = ContextManager(persist_path=str(tmp_path / "conversations.json"))
    manager.ensure_context('ctx')
    captured = {}
    socket = _Socket()
    session = ChatSession(_session_space(manager, captured), socket, "ctx")
    serve = asyncio.create_task(session.serve())
    try:
        # Payload пытается вручить ручную модель — обязан быть проигнорирован.
        await _send_and_finish(session, socket, {
            "message": "hi",
            "model_preference": {"mode": "manual", "model_key": "evil", "effort": "high"},
            "system_key": "base", "agent_key": "helper",
        })
        assert "model_override" not in captured
        # Auto-ход: замороженный порядок цепочки уходит в фабрику как есть.
        assert captured["chain_override"] == ["m-b", "m-a", "glm-low"]
        assert manager.get_context_metadata("ctx").get(mp.KEY) is None

        # Серверная настройка чата: manual для пары base/helper.
        manager.update_context_metadata("ctx", {mp.KEY: {
            "targets": {"base": {"helper": {"mode": "manual", "model_key": "glm-low", "effort": "low"}}},
            "orchestrate": {"mode": "auto"},
        }})
        captured.clear()
        socket.outgoing.clear()
        # Payload пытается отменить настройку обратно в auto — тоже игнор.
        await _send_and_finish(session, socket, {
            "message": "again",
            "model_preference": {"mode": "auto"},
            "system_key": "base", "agent_key": "helper",
        })
        assert captured.get("model_override") is not None, (captured, socket.outgoing)
        assert captured["model_override"].key == "glm-low"
        assert captured["model_override"].effort == "low"

        # Отдельная запись orchestrate пробрасывается в фабрику хода.
        manager.update_context_metadata("ctx", {mp.KEY: {
            "targets": {},
            "orchestrate": {"mode": "manual", "model_key": "glm-high", "effort": "high"},
        }})
        captured.clear()
        socket.outgoing.clear()
        await _send_and_finish(session, socket, {
            "message": "third", "system_key": "base", "agent_key": "helper",
        })
        assert captured["orchestrate_override"].key == "glm-high"
        assert captured["orchestrate_override"].effort == "high"
        assert "model_override" not in captured
    finally:
        serve.cancel()
        with pytest.raises(asyncio.CancelledError):
            await serve


# --- HTTP: authoritative GET/PUT с CAS ----------------------------------------


MODELS = {
    "m1": {"name": "model-one", "provider": "openrouter"},
    "m2": {"name": "model-two", "provider": "openrouter"},
    "m3": {"name": "model-three", "provider": "openrouter"},
    "r": {"name": "router-model", "provider": "openrouter"},
}
PROVIDERS = {
    "openrouter": {"name": "openrouter", "base_url": "https://example.com/v1", "api_key": "test-key"},
}
BASE_TEXT = """\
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
OTHER_TEXT = """\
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
  use: [m3]
agents:
  helper:
    name: Helper
    description: Does the work
    model: m3
    tools: [grid_systems_catalog]
  coordinator:
    name: Coordinator
    description: Hands out work
    model: [m3]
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
    other:
      config: other/config.yaml
      description: Other work
personal_agents:
  enabled: true
  templates:
    base: [helper, coordinator]
  models: [m2]
  max_systems: 2
  max_system_members: 3
  max_instructions_chars: 200
"""


@pytest.fixture
def prefs_client(tmp_path):
    from fastapi.testclient import TestClient

    from web_chat.deployment import Deployment
    from web_chat.identity import User
    from web_chat.server import WebChatServer
    from web_chat.space import SpaceLayout, UserSpace
    from web_chat.spaces import SpacePool
    from web_chat.system_activity import SystemActivity

    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog" / "models.yaml").write_text(
        yaml.safe_dump({"models": MODELS}, sort_keys=False), encoding="utf-8")
    (tmp_path / "catalog" / "providers.yaml").write_text(
        yaml.safe_dump({"providers": PROVIDERS}, sort_keys=False), encoding="utf-8")
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "config.yaml").write_text(BASE_TEXT, encoding="utf-8")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "config.yaml").write_text(OTHER_TEXT, encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(ROUTING_TEXT, encoding="utf-8")
    deployment = Deployment(routing_path=str(tmp_path / "routing.yaml"))
    activity = SystemActivity(tmp_path / "activity.json")
    roles = {"root": "admin"}

    async def identify(connection):
        name = connection.headers["X-Test-User"]
        return User(id=name, username=name, role=roles[name])

    def space_of(user_id):
        root = tmp_path / "users" / user_id
        return UserSpace(deployment, user_id=user_id, layout=SpaceLayout.under(root),
                         admin=True, activity=activity)

    server = WebChatServer(
        deployment, SpacePool(space_of), identify=identify, warm_user=None,
        activity=activity, submissions_dir=tmp_path / "submissions",
        trusted_hosts=("testserver",),
    )
    return TestClient(server.app, headers={"Origin": "http://testserver", "X-Test-User": "root"})


def _new_conversation(client):
    r = client.post("/api/chat/conversations", json={})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def test_preferences_http_cas_validation_and_isolation(prefs_client):
    ctx = _new_conversation(prefs_client)
    other = _new_conversation(prefs_client)

    got = prefs_client.get(f"/api/chat/conversations/{ctx}/model-preferences")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["preferences"] == {"targets": {}, "orchestrate": {"systems": {}, "fallback": None}}
    assert set(body["catalog"]) == {"m1", "m2"}  # разрешены в системе, не весь реестр
    revision = body["revision"]

    put = prefs_client.put(
        f"/api/chat/conversations/{ctx}/model-preferences",
        json={
            "revision": revision,
            "targets": {"base": {"coordinator": {"mode": "manual", "model_key": "m2", "effort": "high"}}},
            "orchestrate": {"mode": "manual", "model_key": "m1"},
        },
    )
    assert put.status_code == 200, put.text
    saved = put.json()
    assert saved["preferences"]["targets"]["base"]["coordinator"]["model_key"] == "m2"
    # Легаси-синглтон в PUT читается как fallback (совместимость старой записи).
    assert saved["preferences"]["orchestrate"]["fallback"]["model_key"] == "m1"
    assert saved["revision"] != revision

    # Устаревшая ревизия — 409, запись не применена.
    stale = prefs_client.put(
        f"/api/chat/conversations/{ctx}/model-preferences",
        json={"revision": revision, "targets": {}, "orchestrate": None},
    )
    assert stale.status_code == 409

    # Модель вне полного каталога — 400. (m3 в общем реестре есть, хотя в use
    # системы base её нет: для Exact она теперь принимается PUT-слоем, см.
    # test_exact_catalog_includes_models_outside_chains_anywhere.)
    bad_model = prefs_client.put(
        f"/api/chat/conversations/{ctx}/model-preferences",
        json={
            "revision": saved["revision"],
            "targets": {"base": {"helper": {"mode": "manual", "model_key": "evil-key"}}},
        },
    )
    assert bad_model.status_code == 400

    # Неизвестная пара — 400; битая форма — 400.
    bad_pair = prefs_client.put(
        f"/api/chat/conversations/{ctx}/model-preferences",
        json={
            "revision": saved["revision"],
            "targets": {"base": {"ghost": {"mode": "manual", "model_key": "m1"}}},
        },
    )
    assert bad_pair.status_code == 400
    bad_shape = prefs_client.put(
        f"/api/chat/conversations/{ctx}/model-preferences",
        json={
            "revision": saved["revision"],
            "targets": {"base": {"helper": {"mode": "manual"}}},
        },
    )
    assert bad_shape.status_code == 400

    # Изоляция: второй чат карту не видит.
    other_got = prefs_client.get(f"/api/chat/conversations/{other}/model-preferences")
    assert other_got.json()["preferences"]["targets"] == {}

    # Неизвестный чат — 404.
    assert prefs_client.get("/api/chat/conversations/nope/model-preferences").status_code == 404


# --- регрессии QA aw: цепочка агента и область orchestrate ---------------------


def test_preferences_http_chain_scope_and_put_area(prefs_client):
    """P1-2+P2-2: catalog GET — цепочка пары; manual пары — exact-каталог; PUT — областью запроса."""
    ctx = _new_conversation(prefs_client)
    base = f"/api/chat/conversations/{ctx}/model-preferences"

    helper = prefs_client.get(base, params={"system_key": "base", "agent_key": "helper"})
    assert helper.status_code == 200, helper.text
    assert set(helper.json()["catalog"]) == {"m1"}  # цепочка helper — только m1
    assert helper.json()["system_key"] == "base" and helper.json()["agent_key"] == "helper"

    coord = prefs_client.get(base, params={"system_key": "base", "agent_key": "coordinator"})
    assert set(coord.json()["catalog"]) == {"m1", "m2"}  # цепочка coordinator — обе

    revision = helper.json()["revision"]
    # m2 есть в системе, но вне цепочки helper: для Exact допустимо (exact_catalog),
    # предельный отказ — только модель вне полного каталога.
    outside_chain = prefs_client.put(
        base,
        params={"system_key": "base", "agent_key": "helper"},
        json={
            "revision": revision,
            "targets": {"base": {"helper": {"mode": "manual", "model_key": "m2"}}},
        },
    )
    assert outside_chain.status_code == 200, outside_chain.text
    revision = outside_chain.json()["revision"]
    unknown_model = prefs_client.put(
        base,
        params={"system_key": "base", "agent_key": "helper"},
        json={
            "revision": revision,
            "targets": {"base": {"helper": {"mode": "manual", "model_key": "evil-key"}}},
        },
    )
    assert unknown_model.status_code == 400

    # В своей цепочке — можно; ответ PUT в запрошенной области (qa gap P2-2).
    inside = prefs_client.put(
        base,
        params={"system_key": "base", "agent_key": "coordinator"},
        json={
            "revision": revision,
            "targets": {"base": {"coordinator": {"mode": "manual", "model_key": "m2", "effort": "high"}}},
            "orchestrate": {"mode": "manual", "model_key": "m1"},
        },
    )
    assert inside.status_code == 200, inside.text
    body = inside.json()
    assert body["system_key"] == "base" and body["agent_key"] == "coordinator"
    assert set(body["catalog"]) == {"m1", "m2"}

    # Orchestrate при явной системе: неизвестная система — 400, не default-подмена.
    bad_scope = prefs_client.put(
        base,
        params={"system_key": "ghost"},
        json={"revision": body["revision"], "orchestrate": {"mode": "manual", "model_key": "m1"}},
    )
    assert bad_scope.status_code == 400


class _AccessStub:
    def __init__(self, refusals=()):
        self.calls = []
        self.refusals = set(refusals)

    def check_model(self, config, key):
        self.calls.append((config, key))
        if key in self.refusals:
            raise RuntimeError(f"Model '{key}' is not in the plan")


def _turn_with(prefs, space, access=None):
    from web_chat.session import AgentTurn

    turn = object.__new__(AgentTurn)
    turn._preferences = prefs
    turn._session = SimpleNamespace(space=space, context_id="ctx")
    turn._target_preference = None
    turn._turn_chain = []
    turn._resolved_model_key = None
    turn._applied_effort = None
    turn._turn_selection = None
    config = SimpleNamespace(
        get_agent=lambda agent: SimpleNamespace(model_keys=lambda: ["model-a", "model-b"]),
        get_model=lambda key: object(),
    )
    resolution = SimpleNamespace(
        system="base",
        agent="helper",
        config=config,
        factory=SimpleNamespace(models=SimpleNamespace(access=access)),
    )
    return turn, resolution


class _TwoSystemSpace:
    """FakeSpace из qa_repro: цепочный каталог пары + каталоги двух систем."""

    def model_chain_catalog(self, system_key, agent_key, context_id=None):
        return {"model-a": {"name": "a", "provider": "p"}}

    def orchestrate_model_catalog(self, system_key, context_id=None):
        if system_key == "routed":
            return {"m-routed": {"name": "r", "provider": "p"}}
        return {"d-only": {"name": "d", "provider": "p"}}

    def model_preference_catalog(self, system_key, context_id=None):
        return self.orchestrate_model_catalog(system_key, context_id)


def test_runtime_manual_outside_chain_refuses_and_rights_rechecked():
    """qa_repro B на runtime: plan-only вне цепочки [model-a, model-b] не проходит."""
    space = _TwoSystemSpace()
    prefs = mp.ModelPreferences.from_dict(
        {"targets": {"base": {"helper": {"mode": "manual", "model_key": "plan-only"}}}}
    )
    turn, resolution = _turn_with(prefs, space, _AccessStub())
    with pytest.raises(RuntimeError):
        turn._manual_override(resolution)

    # Своя модель цепочки проходит, права перепроверяются по разрешённому ключу.
    access = _AccessStub()
    prefs_ok = mp.ModelPreferences.from_dict(
        {"targets": {"base": {"helper": {"mode": "manual", "model_key": "model-a", "effort": "high"}}}}
    )
    turn_ok, res_ok = _turn_with(prefs_ok, space, access)
    override = turn_ok._manual_override(res_ok)
    assert override.key == "model-a" and override.effort == "high"
    assert [key for _cfg, key in access.calls] == ["model-a"]

    # Тарифный отказ по выбранной модели — ход отказывается, подмены нет.
    turn_no, res_no = _turn_with(prefs_ok, space, _AccessStub(refusals={"model-a"}))
    with pytest.raises(RuntimeError):
        turn_no._manual_override(res_no)


def test_runtime_orchestrate_routed_area_refuses_unresolved_key():
    """qa_repro A: ключ только default-системы при routed!=default не едет сырым override."""
    space = _TwoSystemSpace()
    prefs = mp.ModelPreferences.from_dict(
        {"orchestrate": {"mode": "manual", "model_key": "d-only", "effort": "high"}}
    )
    turn, resolution = _turn_with(prefs, space)
    resolution.system = "routed"
    refused = turn._orchestrate_override(resolution)
    assert refused.key == "d-only"
    assert refused.refused_reason  # шаг orchestrate откажет, а не подменит модель

    turn_default, res_default = _turn_with(prefs, space)
    res_default.system = "default"
    accepted = turn_default._orchestrate_override(res_default)
    assert accepted.key == "d-only" and not accepted.refused_reason


def test_snapshot_chain_order_and_skipped_preserved():
    """Снимок хода хранит порядок цепочки конфига и пропущенные модели."""
    from web_chat.session import AgentTurn

    turn = object.__new__(AgentTurn)
    turn._target_preference = mp.TargetPreference()
    turn._resolved_model_key = None
    turn._applied_effort = None
    turn._turn_chain = ["m2", "m1"]
    turn._turn_selection = SimpleNamespace(
        skipped_snapshot=lambda: [{"key": "m2", "reason": "no route"}]
    )
    snap = turn._model_selection_snapshot({"key": "m1", "provider": "p", "label": "k"})
    assert snap["chain"] == ["m2", "m1"]
    assert snap["skipped"] == [{"key": "m2", "reason": "no route"}]
    assert snap["chosen"] == "m1" and snap["mode"] == "auto"


# --- регрессии az/b0: per-system orchestrate, заморозка цепочки -----------------


def test_orchestrate_legacy_and_plain_map_compat():
    """Старая синглтон-запись — fallback; plain-карта — systems; своя запись главнее."""
    legacy = mp.ModelPreferences.from_dict(
        {"orchestrate": {"mode": "manual", "model_key": "glm-low", "effort": "low"}}
    )
    assert legacy.orchestrate_for("anything").model_key == "glm-low"
    assert legacy.orchestrate_fallback.model_key == "glm-low"

    plain = mp.ModelPreferences.from_dict(
        {"orchestrate": {"base": {"mode": "manual", "model_key": "m1"}}}
    )
    assert plain.orchestrate_for("base").model_key == "m1"
    assert plain.orchestrate_for("other").mode == "auto"

    mixed = mp.ModelPreferences.from_dict(
        {
            "orchestrate": {
                "systems": {"base": {"mode": "manual", "model_key": "m1"}},
                "fallback": {"mode": "manual", "model_key": "glm-low"},
            }
        }
    )
    assert mixed.orchestrate_for("base").model_key == "m1"
    assert mixed.orchestrate_for("other").model_key == "glm-low"
    assert mp.ModelPreferences.from_dict(mixed.to_dict()) == mixed

    # Запись одной системы не трогает fallback и прочие системы.
    updated = mixed.with_orchestrate(mp.TargetPreference("manual", "m3"), "other")
    assert updated.orchestrate_for("other").model_key == "m3"
    assert updated.orchestrate_for("base").model_key == "m1"
    assert updated.orchestrate_for("third").model_key == "glm-low"


def test_orchestrate_per_system_survives_a_b_a(prefs_client):
    """az P2-1: сохранение в B не теряет orchestrate системы A и не блокируется им."""
    ctx = _new_conversation(prefs_client)
    url = f"/api/chat/conversations/{ctx}/model-preferences"

    got = prefs_client.get(url, params={"system_key": "base"})
    assert got.status_code == 200, got.text
    rev = got.json()["revision"]
    put_a = prefs_client.put(
        url,
        params={"system_key": "base"},
        json={
            "revision": rev,
            "targets": {},
            "orchestrate": {
                "systems": {"base": {"mode": "manual", "model_key": "m1"}},
                "fallback": None,
            },
        },
    )
    assert put_a.status_code == 200, put_a.text

    got_a = prefs_client.get(url, params={"system_key": "other"}).json()
    orchestrate_b = got_a["preferences"]["orchestrate"]
    orchestrate_b["systems"]["other"] = {"mode": "manual", "model_key": "m3", "effort": None}
    put_b = prefs_client.put(
        url,
        params={"system_key": "other", "agent_key": "helper"},
        json={
            "revision": got_a["revision"],
            "targets": {"other": {"helper": {"mode": "manual", "model_key": "m3"}}},
            "orchestrate": orchestrate_b,
        },
    )
    assert put_b.status_code == 200, put_b.text

    back = prefs_client.get(url, params={"system_key": "base"}).json()
    systems = back["preferences"]["orchestrate"]["systems"]
    assert systems["base"]["model_key"] == "m1"  # настройка A пережила save в B
    assert systems["other"]["model_key"] == "m3"
    assert back["preferences"]["targets"]["other"]["helper"]["model_key"] == "m3"


def test_snapshot_chain_roundtrip_and_legacy():
    prefs = mp.default_preferences()
    snap = mp.selection_snapshot(prefs, system_key="base", agent_key="helper", chain=["m2", "m1"])
    assert snap["chain"] == ["m2", "m1"]
    assert mp.snapshot_chain(snap) == ["m2", "m1"]
    assert mp.snapshot_chain({"system_key": "base"}) is None
    assert mp.snapshot_chain(None) is None


def test_frozen_chain_order_membership_rechecked_at_delivery():
    """az P2-2: порядок снимка сохранён, отсутствующая в цепочке модель отсекается."""

    class ChainSpace:
        def model_chain_catalog(self, system_key, agent_key, context_id=None):
            return {
                "model-a": {"name": "a", "provider": "p"},
                "model-b": {"name": "b", "provider": "p"},
            }

    turn, resolution = _turn_with(mp.default_preferences(), ChainSpace(), _AccessStub())
    turn._chain_snapshot = ["model-b", "gone", "model-a"]
    assert turn._manual_override(resolution) is None
    assert turn._chain_override == ["model-b", "model-a"]
    assert turn._turn_chain == ["model-b", "model-a"]

    turn_empty, res_empty = _turn_with(mp.default_preferences(), ChainSpace(), _AccessStub())
    turn_empty._chain_snapshot = ["gone"]
    with pytest.raises(RuntimeError):
        turn_empty._manual_override(res_empty)


def test_factory_chain_override_order_and_cache(tmp_path, monkeypatch):
    """Замороженная цепочка строится в порядке снимка, кэш Auto не тронут."""
    factory, _built = _factory(tmp_path, monkeypatch)
    chained = asyncio.run(factory.create_agent("test-agent", chain_override=["model-b", "model-a"]))
    assert chained._grid_model_keys == ["model-b", "model-a"]
    assert [c.key for c in chained.model.candidates] == ["model-b", "model-a"]
    auto = asyncio.run(factory.create_agent("test-agent"))
    assert auto is not chained
    assert auto._grid_model_keys == ["model-a", "model-b"]


def test_exact_catalog_includes_models_outside_chains_anywhere(prefs_client):
    """m3: в общем реестре, но не в use/цепочках base — GET поле и PUT agent/orchestrate."""
    ctx = _new_conversation(prefs_client)
    got = prefs_client.get(f"/api/chat/conversations/{ctx}/model-preferences", params={"system_key": "base", "agent_key": "helper"})
    assert got.status_code == 200, got.text
    body = got.json()
    # Старые поля на месте; catalog пары — только цепочка helper ([m1]).
    assert set(body["catalog"]) == {"m1"}
    assert {"m1", "m2", "m3", "r"} == set(body["exact_catalog"])
    assert body["exact_catalog"]["m3"]["name"] == "model-three"

    ok = prefs_client.put(
        f"/api/chat/conversations/{ctx}/model-preferences",
        json={
            "revision": body["revision"],
            "targets": {"base": {"helper": {"mode": "manual", "model_key": "m3", "effort": "low"}}},
        },
    )
    assert ok.status_code == 200, ok.text
    revision = ok.json()["revision"]

    # Orchestrate-система base: m3 вне её собственного каталога (sub1/sub2) — тоже Exact.
    ok = prefs_client.put(
        f"/api/chat/conversations/{ctx}/model-preferences",
        json={
            "revision": revision,
            "orchestrate": {
                "systems": {"base": {"mode": "manual", "model_key": "m3", "effort": None}},
                "fallback": None,
            },
        },
    )
    assert ok.status_code == 200, ok.text
    revision = ok.json()["revision"]

    bad = prefs_client.put(
        f"/api/chat/conversations/{ctx}/model-preferences",
        json={
            "revision": revision,
            "orchestrate": {
                "systems": {"base": {"mode": "manual", "model_key": "evil-key", "effort": None}},
                "fallback": None,
            },
        },
    )
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_manual_override_uses_exact_catalog_outside_pair_chain(tmp_path):
    """Runtime: manual-orphan из exact-каталога применяется; чужой ключ — отказ без override."""
    from core.context import ContextManager
    from web_chat.session import ChatSession

    manager = ContextManager(persist_path=str(tmp_path / "conversations.json"))
    manager.ensure_context("ctx")
    captured: dict = {}
    socket = _Socket()
    space = _session_space(manager, captured)
    # exact-каталог пространства шире цепочки пары (m-b/m-a/glm-low в fake).
    space.exact_model_catalog = lambda context_id=None: {  # type: ignore[attr-defined]
        "orphan": {"name": "Orphan", "provider": "p"},
        "glm-low": {"name": "glm", "provider": "p", "reasoning": {"effort": "low"}},
    }
    session = ChatSession(space, socket, "ctx")
    serve = asyncio.create_task(session.serve())
    try:
        async def send_manual(key):
            manager.update_context_metadata("ctx", {mp.KEY: {
                "targets": {"base": {"helper": {"mode": "manual", "model_key": key, "effort": "low"}}},
                "orchestrate": {"mode": "auto"},
            }})
            captured.clear()
            socket.outgoing.clear()
            await _send_and_finish(session, socket, {
                "message": "hi", "system_key": "base", "agent_key": "helper",
            })

        # Orphan вне цепочки пары, но в exact-каталоге — применяется на ходе.
        await send_manual("orphan")
        assert captured.get("model_override") is not None, (captured, socket.outgoing)
        assert captured["model_override"].key == "orphan"

        # Чужой ключ (ни в цепочке, ни в exact) — отказано без override.
        await send_manual("evil-key")
        assert "model_override" not in captured

        # Без exact-метода прежняя семантика пары: orphan вне цепочки — отказ.
        del space.exact_model_catalog  # type: ignore[attr-defined]
        await send_manual("orphan")
        assert "model_override" not in captured
    finally:
        serve.cancel()
        with pytest.raises(asyncio.CancelledError):
            await serve


def test_exact_catalog_specs_normalized_without_extra_fields():
    """Сырая запись реестра: extra/secret ключи срезаны, форма — как у catalog."""
    from schemas.schemas import ModelConfig
    from web_chat.space import UserSpace

    spec = UserSpace._exact_spec("x", {
        "provider": "p", "api_key": "SECRET", "secret_token": "S", "model": "m-x",
    })
    assert "api_key" not in spec and "secret_token" not in spec
    assert set(spec) == {
        k for k in ModelConfig.model_dump(ModelConfig(name="x", provider="p"), exclude_none=True)
    }
    assert spec["name"] == "x"
    # Дефолты схемы присутствуют, как в каталожных спецификациях попапа.
    assert "capabilities" in spec and "context_window" in spec


def test_exact_catalog_plan_filter_for_non_admin():
    """Не-админ: exact-каталог обрезан plan-globs entitlement, admin — нет."""
    from types import SimpleNamespace

    from web_chat.space import UserSpace

    space = object.__new__(UserSpace)
    space.admin = False  # type: ignore[attr-defined]
    space.deployment = None  # type: ignore[attr-defined]
    builder = SimpleNamespace(allowed_models=lambda: {
        "allowed": SimpleNamespace(name="allowed", provider="p", model_dump=lambda exclude_none=True: {"name": "allowed", "provider": "p"}),
        "forbidden": SimpleNamespace(name="forbidden", provider="p", model_dump=lambda exclude_none=True: {"name": "forbidden", "provider": "p"}),
    })
    space._builder_access = lambda: builder  # type: ignore[method-assign]
    space.entitlement = lambda: SimpleNamespace(  # type: ignore[attr-defined]
        permits_model=lambda key, name: key == "allowed"
    )
    assert set(space.exact_model_catalog()) == {"allowed"}

    space.admin = True  # type: ignore[attr-defined]
    assert set(space.exact_model_catalog()) == {"allowed", "forbidden"}


def test_expand_factory_for_exact_does_not_mutate_shared_config():
    """Exact вне models.use: копия хода разрешает модель, общий конфиг цел."""
    from types import SimpleNamespace

    from web_chat.session import AgentTurn

    class FakeCfg:
        def __init__(self, models):
            self._config = SimpleNamespace(models=models)

        def get_model(self, key):
            if key not in self._config.models:
                raise KeyError(key)
            return self._config.models[key]

    shared = FakeCfg({"m1": {"name": "m1"}})
    factory = SimpleNamespace(models=SimpleNamespace(config=shared), config=shared)
    resolution = SimpleNamespace(config=shared, factory=factory)
    turn = object.__new__(AgentTurn)
    assert turn._expand_factory_for_exact(
        resolution, "orphan", {"name": "orphan", "provider": "p"}
    )
    # Общая конфигурация не тронута; копия хода модель знает.
    assert set(shared._config.models) == {"m1"}
    assert "orphan" in resolution.config._config.models
    assert resolution.config.get_model("orphan").provider == "p"
    assert resolution.factory.models.config is resolution.config
    assert resolution.factory is not factory


def test_exact_catalog_payload_same_form_as_catalog(prefs_client):
    ctx = _new_conversation(prefs_client)
    got = prefs_client.get(f"/api/chat/conversations/{ctx}/model-preferences", params={"system_key": "base", "agent_key": "helper"})
    body = got.json()
    # Реальный payload: та же форма, что catalog (дефолты ModelConfig), без extra.
    from schemas.schemas import ModelConfig

    assert set(body["exact_catalog"]) == {"m1", "m2", "m3", "r"}
    for spec in body["exact_catalog"].values():
        assert set(spec) == set(spec) & set(ModelConfig.model_fields)
        assert "capabilities" in spec
    assert body["exact_catalog"]["m1"]["capabilities"] == body["catalog"]["m1"]["capabilities"]
