"""Декларативные пользовательские настройки инструментов (tool_settings).

Контракт: ToolConfig.user_settings — опциональная декларация; capabilities
отдаются для каждого агента активной системы только для реально назначенных
инструментов; значения хранятся обобщённо по ключу инструмента в
preferences чата; легаси-поле orchestrate совместимо.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

REPO = Path(__file__).resolve().parent.parent


def test_tool_user_setting_schema_normalizes_and_rejects():
    from pydantic import ValidationError

    from schemas.schemas import ToolConfig, ToolUserSetting

    setting = ToolUserSetting(
        kind="enum",
        label="Mode",
        options=["fast", {"value": "careful", "label": "Careful"}],
        default="fast",
    )
    assert setting.options == [
        {"value": "fast", "label": "fast"},
        {"value": "careful", "label": "Careful"},
    ]
    with pytest.raises(ValidationError):
        ToolUserSetting(kind="enum")  # enum без options
    with pytest.raises(ValidationError):
        ToolUserSetting(kind="enum", options=["a", "a"])  # дубль
    with pytest.raises(ValidationError):
        ToolUserSetting(kind="enum", options=["a"], default="b")  # default вне options
    with pytest.raises(ValidationError):
        ToolUserSetting(kind="int", minimum=5, maximum=1)  # min выше max
    with pytest.raises(ValidationError):
        ToolUserSetting(kind="bogus")  # неизвестный kind

    # scope=tier допустим только для model/effort; неизвестный scope — отказ.
    with pytest.raises(ValidationError):
        ToolUserSetting(kind="int", scope="tier")
    with pytest.raises(ValidationError):
        ToolUserSetting(kind="model", scope="bogus")
    # Авто-scope: без scope model/effort при непустых tiers — tier, иначе global.
    auto_model = ToolUserSetting(kind="model")
    assert auto_model.scope is None
    assert auto_model.resolved_scope({"fast": ["m"]}) == "tier"
    assert auto_model.resolved_scope({}) == "global"
    assert auto_model.resolved_scope(None) == "global"
    assert ToolUserSetting(kind="enum", options=["a"]).resolved_scope({"f": []}) == "global"
    # Явный global побеждает tiers инструмента (старый плоский режим).
    assert ToolUserSetting(kind="model", scope="global").resolved_scope({"f": ["m"]}) == "global"
    assert ToolUserSetting(kind="effort", scope="tier").resolved_scope(None) == "tier"

    # Старый конфиг без user_settings валиден и даёт None.
    assert ToolConfig(type="function", description="x").user_settings is None
    tool = ToolConfig(
        type="function",
        description="x",
        user_settings={"model_key": {"kind": "model", "label": "Model"}},
    )
    assert tool.user_settings["model_key"].kind == "model"
    assert tool.user_settings["model_key"].label == "Model"


def test_preferences_tool_settings_roundtrip_and_legacy():
    from web_chat import model_preference as mp

    raw = {
        "targets": {"base": {"a": {"mode": "manual", "model_key": "m1", "effort": "low"}}},
        "orchestrate": {
            "systems": {"base": {"mode": "manual", "model_key": "o1", "effort": None}},
            "fallback": None,
        },
        "tool_settings": {"base": {"calc": {"digits": 3, "mode": None}}},
    }
    prefs = mp.ModelPreferences.from_dict(raw)
    assert prefs.tool_settings == {"base": {"calc": {"digits": 3}}}  # None отброшен
    assert prefs.tool_values("base", "calc") == {"digits": 3}
    assert prefs.tool_values("base", "orchestrate") == {"model_key": "o1"}
    assert prefs.tool_settings_for("base") == {
        "calc": {"digits": 3},
        "orchestrate": {"model_key": "o1"},
    }
    restored = mp.ModelPreferences.from_dict(prefs.to_dict())
    assert restored == prefs

    # Пустой tool_settings опускается из записи — старая форма байт-в-байт.
    assert mp.ModelPreferences().to_dict() == {
        "targets": {},
        "orchestrate": {"systems": {}, "fallback": None},
    }

    # Явный orchestrate в tool_settings побеждает systems; {} — сброс в Auto.
    over = mp.ModelPreferences.from_dict({
        "orchestrate": {"systems": {"base": {"mode": "manual", "model_key": "o1"}}},
        "tool_settings": {"base": {"orchestrate": {"model_key": "o2", "effort": "high"}}},
    })
    assert over.orchestrate_for("base").model_key == "o2"
    assert over.orchestrate_for("base").effort == "high"
    reset = mp.ModelPreferences.from_dict({
        "orchestrate": {"systems": {"base": {"mode": "manual", "model_key": "o1"}}},
        "tool_settings": {"base": {"orchestrate": {}}},
    })
    assert reset.orchestrate_for("base").mode == "auto"

    # Легаси-singleton живёт как fallback для систем без собственной записи.
    legacy = mp.ModelPreferences.from_dict(
        {"orchestrate": {"mode": "manual", "model_key": "fb", "effort": "high"}}
    )
    assert legacy.orchestrate_for("any-system").model_key == "fb"


def test_preferences_tiers_roundtrip_and_inheritance():
    from web_chat import model_preference as mp

    prefs = mp.ModelPreferences.from_dict({
        "orchestrate": {"systems": {"base": {"mode": "manual", "model_key": "o1"}}},
        "tool_settings": {
            "base": {
                "orchestrate": {
                    "model_key": "o2",
                    "tiers": {
                        "": {"model_key": "o3"},
                        "fast": {"model_key": "o4", "effort": "high"},
                        "strong": {},
                    },
                },
                "calc": {"digits": 3, "tiers": {"fast": {"model_key": "x"}}},
            }
        },
    })
    # Flat-часть orchestrate по-прежнему сшивается в systems-запись.
    assert prefs.orchestrate_for("base").model_key == "o2"
    assert prefs.tool_tiers("base", "orchestrate") == {
        "": {"model_key": "o3"},
        "fast": {"model_key": "o4", "effort": "high"},
        "strong": {},
    }
    assert prefs.tool_tier_values("base", "orchestrate", "fast") == {
        "model_key": "o4", "effort": "high"
    }
    assert prefs.tool_tier_values("base", "orchestrate", "") == {"model_key": "o3"}
    # Явный {} tier — Auto, сильнее легаси-flat.
    assert prefs.tool_tier_values("base", "orchestrate", "strong") == {}
    # Нет записи tier — наследует легаси-flat.
    assert prefs.tool_tier_values("base", "orchestrate", "missing") == {"model_key": "o2"}
    # Generic-инструмент держит tiers внутри своего значения и круг проходит.
    assert prefs.tool_tier_values("base", "calc", "fast") == {"model_key": "x"}
    assert prefs.tool_tiers("base", "calc") == {"fast": {"model_key": "x"}}
    assert mp.ModelPreferences.from_dict(prefs.to_dict()) == prefs

    # tiers={} целиком — явный Auto для всех tier, сильнее flat; отсутствие — наследство.
    explicit = mp.ModelPreferences.from_dict({
        "orchestrate": {"systems": {"base": {"mode": "manual", "model_key": "o1"}}},
        "tool_settings": {"base": {"orchestrate": {"model_key": "o2", "tiers": {}}}},
    })
    assert explicit.tool_tiers("base", "orchestrate") == {}
    assert explicit.tool_tier_values("base", "orchestrate", "fast") == {}
    assert explicit.tool_tier_values("base", "orchestrate", "") == {}
    assert mp.ModelPreferences.from_dict(explicit.to_dict()) == explicit

    absent = mp.ModelPreferences.from_dict({
        "orchestrate": {"systems": {"base": {"mode": "manual", "model_key": "o1"}}},
    })
    assert absent.tool_tiers("base", "orchestrate") is None
    assert absent.tool_tier_values("base", "orchestrate", "fast") == {"model_key": "o1"}

    # Битые формы tiers — строгий отказ на слое хранения.
    for bad_tiers in ({"fast": "x"}, {"fast": {"": 1}}, ["fast"]):
        with pytest.raises(mp.ModelPreferenceError):
            mp.ModelPreferences.from_dict(
                {"tool_settings": {"base": {"calc": {"tiers": bad_tiers}}}}
            )


def test_example_configs_declare_orchestrate_user_settings():
    import yaml

    from core.model_registry import resolve_document
    from schemas.schemas import GridConfig

    for rel in (
        "examples/coordinator-pipeline/config.yaml",
        "examples/video-editor/config.yaml",
    ):
        cfg = GridConfig(**resolve_document(yaml.safe_load((REPO / rel).read_text())))
        decl = cfg.tools["orchestrate"].user_settings or {}
        assert {name: field.kind for name, field in decl.items()} == {
            "model_key": "model",
            "effort": "effort",
        }, rel
    # Coordinator: явный scope=tier; video-editor tiers нет — авто-scope global.
    coord = GridConfig(**resolve_document(
        yaml.safe_load((REPO / "examples/coordinator-pipeline/config.yaml").read_text())
    ))
    assert coord.tools["orchestrate"].user_settings["model_key"].scope == "tier"
    assert coord.tools["orchestrate"].user_settings["effort"].resolved_scope(
        coord.tools["orchestrate"].tiers
    ) == "tier"
    video = GridConfig(**resolve_document(
        yaml.safe_load((REPO / "examples/video-editor/config.yaml").read_text())
    ))
    assert video.tools["orchestrate"].tiers is None
    assert video.tools["orchestrate"].user_settings["model_key"].resolved_scope(None) == "global"


# --- HTTP: capabilities, собственный каталог, PUT -----------------------------

MODELS = {
    "m1": {"name": "model-one", "provider": "openrouter"},
    "m2": {"name": "model-two", "provider": "openrouter"},
    "sub1": {"name": "sub-one", "provider": "openrouter"},
    # Orphan: только в общем каталоге; ни в одной цепочке/use этой фикстуры.
    "orphan": {"name": "orphan-model", "provider": "openrouter"},
    "sub2": {"name": "sub-two", "provider": "openrouter"},
    "r": {"name": "router-model", "provider": "openrouter"},
}
PROVIDERS = {
    "openrouter": {
        "name": "openrouter",
        "base_url": "https://example.com/v1",
        "api_key": "test-key",
    }
}
BASE_TEXT = """\
settings:
  default_agent: coordinator
  working_directory: .
  allow_path_override: true
  mcp_enabled: false
isolation:
  enabled: false
prompt_templates:
  base: You are a careful assistant.
tools:
  grid_systems_catalog: {type: function, description: List systems}
  orchestrate:
    type: function
    description: Delegate work
    models: [sub1]
    tiers: {fast: [sub2, sub1]}
    model_choice: true
    user_settings:
      model_key: {kind: "model", label: "Модель субагента", strict: true}
      effort: {kind: "effort", label: "Усилие субагента", strict: true}
  calc:
    type: function
    description: Calculate
    user_settings:
      digits: {kind: "int", label: "Digits", default: 2, minimum: 1, maximum: 9}
      mode: {kind: "enum", label: "Mode", options: ["fast", "careful"]}
  plain:
    type: function
    description: Plain global model tool
    models: [m1]
    tiers: {fast: [m2]}
    user_settings:
      model_key: {kind: "model", scope: "global", label: "Plain model"}
      effort: {kind: "effort", label: "Plain effort"}
models_file: ../catalog/models.yaml
providers_file: ../catalog/providers.yaml
models:
  use: [m1, m2, sub1, sub2]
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
    tools: [grid_systems_catalog, orchestrate, calc, plain]
"""
ROUTING_TEXT = """\
settings:
  default_agent: coordinator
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


@pytest.fixture
def tool_client(tmp_path):
    from fastapi.testclient import TestClient

    from web_chat.deployment import Deployment
    from web_chat.identity import User
    from web_chat.server import WebChatServer
    from web_chat.space import SpaceLayout, UserSpace
    from web_chat.spaces import SpacePool
    from web_chat.system_activity import SystemActivity

    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog" / "models.yaml").write_text(
        __import__("yaml").safe_dump({"models": MODELS}, sort_keys=False), encoding="utf-8"
    )
    (tmp_path / "catalog" / "providers.yaml").write_text(
        __import__("yaml").safe_dump({"providers": PROVIDERS}, sort_keys=False), encoding="utf-8"
    )
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "config.yaml").write_text(BASE_TEXT, encoding="utf-8")
    (tmp_path / "routing.yaml").write_text(ROUTING_TEXT, encoding="utf-8")
    deployment = Deployment(routing_path=str(tmp_path / "routing.yaml"))
    activity = SystemActivity(tmp_path / "activity.json")
    roles = {"root": "admin"}

    async def identify(connection):
        name = connection.headers["X-Test-User"]
        return User(id=name, username=name, role=roles[name])

    def space_of(user_id):
        root = tmp_path / "users" / user_id
        return UserSpace(
            deployment, user_id=user_id, layout=SpaceLayout.under(root),
            admin=True, activity=activity,
        )

    server = WebChatServer(
        deployment, SpacePool(space_of), identify=identify, warm_user=None,
        activity=activity, submissions_dir=tmp_path / "submissions",
        trusted_hosts=("testserver",),
    )
    return TestClient(
        server.app, headers={"Origin": "http://testserver", "X-Test-User": "root"}
    )


def _conv(client):
    r = client.post("/api/chat/conversations", json={})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _get(client, ctx, agent=None):
    url = f"/api/chat/conversations/{ctx}/model-preferences"
    if agent:
        url += f"?agent_key={agent}"
    r = client.get(url)
    assert r.status_code == 200, r.text
    return r.json()


def _put(client, ctx, revision, **extra):
    body = {"revision": revision, "targets": {}, "orchestrate": None}
    body.update(extra)
    return client.put(f"/api/chat/conversations/{ctx}/model-preferences", json=body)


def _tools_of(body, agent):
    entries = body["capabilities"]["agents"][agent]["tools"]
    return {entry["tool_key"]: entry for entry in entries}


def test_get_capabilities_per_agent_and_own_catalog(tool_client):
    ctx = _conv(tool_client)
    body = _get(tool_client, ctx)

    # Область без агента: каталог — собственный orchestrate (sub*), не main.
    assert set(body["catalog"]) == {"sub1", "sub2"}
    assert body["orchestrate_chain"] == ["sub1", "sub2"]

    # Capabilities для каждого агента; helper без orchestrate/calc — пуст.
    assert _tools_of(body, "helper") == {}
    tools = _tools_of(body, "coordinator")
    assert set(tools) == {"orchestrate", "calc", "plain"}

    orch = tools["orchestrate"]
    # Цепочка — базовая без tier: sub2 живёт только в tiers, каталог общий.
    assert orch["model_chain"] == ["sub1"]
    assert orch["tiers"] == {"fast": ["sub2", "sub1"]}
    settings = {s["name"]: s for s in orch["settings"]}
    assert settings["model_key"]["kind"] == "model"
    assert settings["model_key"]["scope"] == "tier"  # авто при tiers в конфиге
    assert settings["effort"]["scope"] == "tier"
    assert settings["model_key"]["label"] == "Модель субагента"
    assert [o["value"] for o in settings["model_key"]["options"]] == ["sub1", "sub2"]
    assert settings["effort"]["kind"] == "effort"
    assert "high" in [o["value"] for o in settings["effort"]["options"]]

    # Явный global: flat-значение, но tiers-группы инструмента всё равно видны.
    plain = tools["plain"]
    assert plain["model_chain"] == ["m1"]
    assert plain["tiers"] == {"fast": ["m2"]}
    plain_settings = {s["name"]: s for s in plain["settings"]}
    assert plain_settings["model_key"]["scope"] == "global"
    assert plain_settings["effort"]["scope"] == "tier"

    calc = {s["name"]: s for s in tools["calc"]["settings"]}
    assert calc["digits"]["kind"] == "int"
    assert calc["digits"]["scope"] == "global"  # tiers нет — прежняя логика
    assert "tiers" not in tools["calc"]
    assert calc["digits"]["default"] == 2
    assert calc["digits"]["minimum"] == 1 and calc["digits"]["maximum"] == 9
    assert [o["value"] for o in calc["mode"]["options"]] == ["fast", "careful"]

    # С agent_key каталог — цепочка агента, capabilities всё равно по всем.
    with_agent = _get(tool_client, ctx, agent="helper")
    assert set(with_agent["catalog"]) == {"m1"}
    assert set(_tools_of(with_agent, "coordinator")) == {"orchestrate", "calc", "plain"}


def test_put_generic_tool_settings_and_validation(tool_client):
    ctx = _conv(tool_client)
    revision = _get(tool_client, ctx)["revision"]

    ok = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"calc": {"digits": 5, "mode": "fast"}}},
    )
    assert ok.status_code == 200, ok.text
    saved = ok.json()
    assert saved["tool_settings"]["base"]["calc"] == {"digits": 5, "mode": "fast"}
    assert saved["preferences"]["tool_settings"]["base"]["calc"] == {
        "digits": 5, "mode": "fast"
    }
    revision = saved["revision"]

    # Старый клиент без tool_settings не стирает generic-значения.
    keep = _put(tool_client, ctx, revision)
    assert keep.status_code == 200, keep.text
    assert keep.json()["tool_settings"]["base"]["calc"]["digits"] == 5
    revision = keep.json()["revision"]

    # Явный {} — сброс generic.
    cleared = _put(tool_client, ctx, revision, tool_settings={})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["tool_settings"] == {}
    revision = cleared.json()["revision"]

    bad_cases = [
        {"tool_settings": {"base": {"calc": {"digits": 99}}}},          # выше maximum
        {"tool_settings": {"base": {"calc": {"digits": 0}}}},           # ниже minimum
        {"tool_settings": {"base": {"calc": {"digits": "five"}}}},      # не int
        {"tool_settings": {"base": {"calc": {"mode": "slow"}}}},        # вне enum
        {"tool_settings": {"base": {"calc": {"bogus": 1}}}},            # неизвестное поле
        {"tool_settings": {"base": {"nope": {"x": 1}}}},                # необъявленный tool
        {"tool_settings": {"ghost": {"calc": {"digits": 1}}}},          # неизвестная система
    ]
    for extra in bad_cases:
        r = _put(tool_client, ctx, revision, **extra)
        assert r.status_code == 400, (extra, r.status_code, r.text)


def test_put_orchestrate_via_tool_settings_and_legacy(tool_client):
    ctx = _conv(tool_client)
    revision = _get(tool_client, ctx)["revision"]

    # Новый путь: значения orchestrate обобщённо; модель — из своего каталога.
    ok = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"orchestrate": {"model_key": "sub2", "effort": "high"}}},
    )
    assert ok.status_code == 200, ok.text
    saved = ok.json()
    entry = saved["preferences"]["orchestrate"]["systems"]["base"]
    assert entry == {"mode": "manual", "model_key": "sub2", "effort": "high"}
    assert saved["tool_settings"]["base"]["orchestrate"] == {
        "model_key": "sub2", "effort": "high"
    }
    revision = saved["revision"]

    # Модель вне exact-каталога отклоняется (m1 в каталоге есть и теперь
    # допустима для orchestrate — см. dedicated exact-тесты).
    bad = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"orchestrate": {"model_key": "evil-key"}}},
    )
    assert bad.status_code == 400, bad.text
    # Неизвестное поле orchestrate отклоняется.
    bad_field = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"orchestrate": {"model_key": "sub1", "temp": 1}}},
    )
    assert bad_field.status_code == 400, bad_field.text

    # Сброс через пустой объект tool_settings обратно в Auto для системы.
    reset = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"orchestrate": {}}},
    )
    assert reset.status_code == 200, reset.text
    assert "base" not in reset.json()["preferences"]["orchestrate"]["systems"]
    revision = reset.json()["revision"]

    # Старый путь: легаси-singleton orchestrate читается как fallback.
    legacy = _put(
        tool_client, ctx, revision,
        orchestrate={"mode": "manual", "model_key": "sub1"},
    )
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["preferences"]["orchestrate"]["fallback"]["model_key"] == "sub1"


# --- Runtime: снимок generic и вложенный проброс ------------------------------


def test_init_tool_context_propagates_tool_settings():
    from core.agent_factory import AgentFactory
    from core.fallback_model import ModelOverride

    factory = object.__new__(AgentFactory)
    override = ModelOverride("sub2", "high")
    parent = SimpleNamespace(
        context_id="ctx-1",
        orchestrate_model_override=override,
        tool_overrides={"calc": {"digits": 3}, "orchestrate": {"model_key": "sub2"}},
        task_bindings=[],
    )
    child = factory._init_tool_context("prep", None, parent)
    assert child.orchestrate_model_override is override
    assert child.tool_overrides == {
        "calc": {"digits": 3},
        "orchestrate": {"model_key": "sub2"},
    }
    # Копия, а не алиас: правка ребёнка не трогает снимок хода.
    child.tool_overrides["calc"]["digits"] = 9
    assert parent.tool_overrides["calc"]["digits"] == 3


@pytest.mark.asyncio
async def test_orchestrate_manual_and_generic_reach_executor():
    from core.fallback_model import ModelOverride
    from core.run_stream import RunOutcome
    from tools.orchestrator_tools import ORCHESTRATOR_TOOLS

    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.return_value = SimpleNamespace(
        models=["sub1"],
        tiers={"fast": ["sub2"]},
        model_choice=True,
        min_timeout_seconds=None,
        max_timeout_seconds=None,
    )
    factory.resolve_model_key = Mock(side_effect=lambda key: key or "main-model")
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DONE"))

    override = ModelOverride("sub2", "high")
    ctx = Mock()
    ctx.context = SimpleNamespace(
        factory=factory,
        user_id="user-1",
        session=SimpleNamespace(),
        orchestrate_model_override=override,
        tool_overrides={"calc": {"digits": 4}},
        task_bindings=[],
        action_state=None,
        run_id="run-1",
    )

    out = await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(
        ctx,
        input='{"task": "goal", "tier": "fast", "model": "sub1"}',
    )
    assert "DONE" in out
    # Manual чата побеждает tier И per-call model: ровно sub2/high, без fallback.
    create_call = factory.create_dynamic_agent.call_args
    assert create_call.kwargs["model_key"] == "sub2"
    assert create_call.kwargs["effort"] == "high"
    assert create_call.kwargs["fallback_model_keys"] == []
    # Вложенный запуск наследует override и generic-снимок.
    run_call = factory.run_agent_object.call_args
    assert run_call.kwargs["orchestrate_model_override"] is override
    assert run_call.kwargs["tool_overrides"] == {"calc": {"digits": 4}}


def test_put_tool_tiers_roundtrip_independence_and_validation(tool_client):
    ctx = _conv(tool_client)
    revision = _get(tool_client, ctx)["revision"]

    both = {
        "": {"model_key": "sub1", "effort": "low"},
        "fast": {"model_key": "sub2", "effort": "high"},
    }
    ok = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"orchestrate": {"tiers": both}}},
    )
    assert ok.status_code == 200, ok.text
    saved = ok.json()
    assert saved["tool_settings"]["base"]["orchestrate"] == {"tiers": both}
    revision = saved["revision"]

    # Reload: GET отдаёт те же tiers и в preferences, и в capabilities.
    reloaded = _get(tool_client, ctx)
    orch = _tools_of(reloaded, "coordinator")["orchestrate"]
    assert orch["values"]["tiers"] == both
    shown = {s["name"]: s for s in orch["settings"]}
    assert shown["model_key"]["value"] == "sub1"  # показ — запись Default ""
    assert shown["effort"]["value"] == "low"

    # CAS: запись по устаревшей ревизии — 409, state не тронут.
    stale = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"orchestrate": {"tiers": {"fast": {"model_key": "sub1"}}}}},
    )
    # revision ещё актуальна ровно для одной записи; делаем успешную смену fast:
    assert stale.status_code == 200, stale.text
    revision = stale.json()["revision"]
    stale2 = _put(tool_client, ctx, _get(tool_client, ctx)["revision"] + "x")
    assert stale2.status_code == 409, stale2.text

    # Независимость: смена только fast не трогает Default "".
    changed_fast = {"": both[""], "fast": {"model_key": "sub1", "effort": "medium"}}
    ok = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"orchestrate": {"tiers": changed_fast}}},
    )
    assert ok.status_code == 200, ok.text
    revision = ok.json()["revision"]
    assert ok.json()["tool_settings"]["base"]["orchestrate"]["tiers"][""] == both[""]

    # Старый клиент без tool_settings не стирает сохранённые tiers.
    keep = _put(tool_client, ctx, revision)
    assert keep.status_code == 200, keep.text
    assert keep.json()["tool_settings"]["base"]["orchestrate"]["tiers"] == changed_fast
    revision = keep.json()["revision"]

    # Строгие отказы: неизвестный tier, неизвестное поле внутри tier,
    # неизвестная модель (вне exact-каталога; модели вне списка tier, но в
    # каталоге, теперь допустимы — см. test_exact_catalog_orphan_everywhere),
    # битый effort, tier у инструмента без tiers, не-tier поле внутри tiers.
    bad_cases = [
        {"base": {"orchestrate": {"tiers": {"warp": {"model_key": "sub1"}}}}},
        {"base": {"orchestrate": {"tiers": {"fast": {"temp": 1}}}}},
        {"base": {"orchestrate": {"tiers": {"": {"model_key": "evil-key"}}}}},
        {"base": {"orchestrate": {"tiers": {"fast": {"model_key": "evil-key"}}}}},
        {"base": {"orchestrate": {"tiers": {"fast": {"model_key": "sub1", "effort": "bogus"}}}}},
        {"base": {"calc": {"tiers": {"fast": {"digits": 3}}}}},
        {"base": {"calc": {"tiers": {}}}},
        # plain.model_key объявлен как global — внутри tiers ему не место.
        {"base": {"plain": {"tiers": {"fast": {"model_key": "m2"}}}}},
    ]
    for tool_settings in bad_cases:
        r = _put(tool_client, ctx, revision, tool_settings=tool_settings)
        assert r.status_code == 400, (tool_settings, r.status_code, r.text)

    # Отказы карту не испортили: текущие tiers на месте.
    current = _get(tool_client, ctx)
    assert _tools_of(current, "coordinator")["orchestrate"]["values"]["tiers"] == changed_fast

    # Явный global у plain работает flat, а его effort при tiers — per-tier.
    ok = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {
            "orchestrate": {"tiers": changed_fast},
            "plain": {"model_key": "m1", "tiers": {"fast": {"effort": "high"}}},
        }},
    )
    assert ok.status_code == 200, ok.text
    revision = ok.json()["revision"]
    plain_saved = ok.json()["tool_settings"]["base"]["plain"]
    assert plain_saved == {"model_key": "m1", "tiers": {"fast": {"effort": "high"}}}

    # {} явный Auto: tiers={} поверх легаси-flat гасит показ Default/flat.
    auto = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"orchestrate": {"model_key": "sub2", "tiers": {}}}},
    )
    assert auto.status_code == 200, auto.text
    revision = auto.json()["revision"]
    assert auto.json()["tool_settings"]["base"]["orchestrate"] == {
        "model_key": "sub2", "tiers": {}
    }
    shown_auto = {s["name"]: s for s in _tools_of(auto.json(), "coordinator")["orchestrate"]["settings"]}
    assert shown_auto["model_key"]["value"] is None
    # Flat при этом сохранён как легаси-запись (отсутствие tiers его вернёт).
    flat_only = _put(
        tool_client, ctx, revision,
        tool_settings={"base": {"orchestrate": {"model_key": "sub2"}}},
    )
    assert flat_only.status_code == 200, flat_only.text
    assert flat_only.json()["tool_settings"]["base"]["orchestrate"] == {"model_key": "sub2"}
    shown_flat = {s["name"]: s for s in _tools_of(flat_only.json(), "coordinator")["orchestrate"]["settings"]}
    assert shown_flat["model_key"]["value"] == "sub2"


def test_exact_catalog_orphan_everywhere(tool_client):
    """Orphan-модель (общий каталог, нигде не назначена): GET поле, PUT везде, отказ чужим."""
    ctx = _conv(tool_client)
    body = _get(tool_client, ctx)
    # Старые поля целы; exact_catalog той же формы, что catalog.
    assert "catalog" in body and "capabilities" in body
    assert body["exact_catalog"]["orphan"]["name"] == "orphan-model"
    assert "orphan" not in _tools_of(body, "coordinator")["orchestrate"].get("model_chain", [])
    revision = body["revision"]

    # Агент Exact: orphan вне цепочки helper ([m1]).
    ok = _put(tool_client, ctx, revision,
              targets={"base": {"helper": {"mode": "manual", "model_key": "orphan", "effort": "low"}}})
    assert ok.status_code == 200, ok.text
    revision = ok.json()["revision"]

    # Инструмент Exact: flat у orchestrate и per-tier у Default/fast — orphan везде.
    ok = _put(tool_client, ctx, revision, tool_settings={"base": {"orchestrate": {
        "model_key": "orphan",
        "tiers": {"": {"model_key": "orphan"}, "fast": {"model_key": "orphan", "effort": "high"}},
    }}})
    assert ok.status_code == 200, ok.text
    saved = ok.json()["tool_settings"]["base"]["orchestrate"]
    assert saved["model_key"] == "orphan"
    assert saved["tiers"]["fast"]["model_key"] == "orphan"
    revision = ok.json()["revision"]

    # Generic-инструмент plain с явным global: flat-orphan тоже принимается.
    ok = _put(tool_client, ctx, revision, tool_settings={"base": {"plain": {"model_key": "orphan"}}})
    assert ok.status_code == 200, ok.text
    revision = ok.json()["revision"]

    # Неизвестная модель — отказ во всех трёх местах, карта не тронута.
    for payload in (
        {"targets": {"base": {"helper": {"mode": "manual", "model_key": "evil-key"}}}},
        {"tool_settings": {"base": {"orchestrate": {"model_key": "evil-key"}}}},
        {"tool_settings": {"base": {"orchestrate": {"tiers": {"fast": {"model_key": "evil-key"}}}}}},
    ):
        r = _put(tool_client, ctx, revision, **payload)
        assert r.status_code == 400, (payload, r.text)

    # Auto не изменён: сброс manual агента возвращает запись в Auto, exact не при делах.
    ok = _put(tool_client, ctx, revision,
              targets={"base": {"helper": {"mode": "auto", "model_key": None, "effort": None}}})
    assert ok.status_code == 200, ok.text
    reloaded = _get(tool_client, ctx)
    assert reloaded["preferences"]["targets"]["base"]["helper"]["mode"] == "auto"
    assert "orphan" in reloaded["exact_catalog"]
