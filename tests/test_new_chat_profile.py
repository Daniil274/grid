"""Реальный API попапа нового чата при активном профиле и legacy-конфиге.

Проверяем, что capabilities инструментов (цепи/tiers/scope), каталог и PUT
для нового чата без сообщений берут profile-resolved ToolConfig — тот же
источник, что runtime и валидация, — а не сырой конфиг системы.
"""

from pathlib import Path

import pytest
import yaml

MODELS = {
    "m1": {"name": "model-one", "provider": "openrouter"},
    "m2": {"name": "model-two", "provider": "openrouter"},
    "sub1": {"name": "sub-one", "provider": "openrouter"},
    "sub2": {"name": "sub-two", "provider": "openrouter"},
    "orphan": {"name": "orphan-model", "provider": "openrouter"},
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
  orchestrate:
    type: function
    description: Delegate work
    models: [sub1]
    tiers: {fast: [sub2, sub1]}
    model_choice: true
    user_settings:
      model_key: {kind: "model", label: "Модель субагента", strict: true}
      effort: {kind: "effort", label: "Усилие субагента", strict: true}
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
  coordinator:
    name: Coordinator
    description: Hands out work
    model: [m1, m2]
    tools: [orchestrate, plain]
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
    base: [coordinator]
  models: [m2]
  max_systems: 2
  max_system_members: 3
  max_instructions_chars: 200
"""


def _make_client(tmp_path, monkeypatch, base_text=BASE_TEXT):
    from fastapi.testclient import TestClient

    from web_chat.deployment import Deployment
    from web_chat.identity import User
    from web_chat.server import WebChatServer
    from web_chat.space import SpaceLayout, UserSpace
    from web_chat.spaces import SpacePool
    from web_chat.system_activity import SystemActivity

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GRID_CONFIG_DIR", str(tmp_path / "conf"))
    (tmp_path / "catalog").mkdir()
    (tmp_path / "catalog" / "models.yaml").write_text(
        yaml.safe_dump({"models": MODELS}, sort_keys=False), encoding="utf-8"
    )
    (tmp_path / "catalog" / "providers.yaml").write_text(
        yaml.safe_dump({"providers": PROVIDERS}, sort_keys=False), encoding="utf-8"
    )
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "config.yaml").write_text(base_text, encoding="utf-8")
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


def _new_chat(client):
    # Новый чат до первого сообщения: только контекст и metadata.
    r = client.post("/api/chat/conversations", json={})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _get(client, ctx, agent="coordinator"):
    url = f"/api/chat/conversations/{ctx}/model-preferences"
    if agent:
        url += f"?system_key=base&agent_key={agent}"
    r = client.get(url)
    assert r.status_code == 200, r.text
    return r.json()


def _put(client, ctx, revision, **extra):
    body = {"revision": revision, "targets": {}, "orchestrate": None}
    body.update(extra)
    return client.put(f"/api/chat/conversations/{ctx}/model-preferences", json=body)


def _tool(body, etool):
    entries = body["capabilities"]["agents"]["coordinator"]["tools"]
    return {entry["tool_key"]: entry for entry in entries}[etool]


def _set_profiles(client):
    cfg = {
        "types": {"fast": "Fast", "strong": "Strong", "deep": "Deep"},
        "profiles": {
            "custom": {"name": "Custom", "providers": [], "types": {}},
            "shifted": {
                "name": "Shifted",
                "providers": [],
                "types": {
                    "fast": ["m2"],
                    "strong": ["m1"],
                    "deep": ["m2"],
                },
            },
        },
        "orchestrate": {
            "default": "fast",
            "tiers": {
                "fast": "fast",
                "strong": "strong",
                "newtier": "deep",
            },
        },
    }
    r = client.put("/api/model-profiles", json=cfg)
    assert r.status_code == 200, r.text
    r = client.put("/api/model-profiles", json={"active": "shifted"})
    assert r.status_code == 200, r.text
    assert r.json()["active"] == "shifted"


def test_new_chat_capabilities_follow_profile_and_preserve_legacy_and_exact(
    tmp_path, monkeypatch
):
    client = _make_client(tmp_path, monkeypatch)
    _set_profiles(client)
    ctx = _new_chat(client)

    body = _get(client, ctx)
    # Основной агент тоже резолвится профилем (нет type → default fast → [m2]).
    assert body["chain"] == ["m2"]
    orch = _tool(body, "orchestrate")
    # Resolved ToolConfig: models=[m2], tiers={fast:[m2], strong:[m1], newtier:[m2]}.
    assert orch["model_chain"] == ["m2"]
    assert orch["tiers"] == {
        "fast": ["m2"],
        "strong": ["m1"],
        "newtier": ["m2"],
    }
    settings = {s["name"]: s for s in orch["settings"]}
    assert settings["model_key"]["scope"] == "tier"
    assert settings["effort"]["scope"] == "tier"
    assert [o["value"] for o in settings["model_key"]["options"]] == ["m2", "m1"]

    # Не-orchestrate инструмент не переписывается профилем.
    plain = _tool(body, "plain")
    assert plain["model_chain"] == ["m1"]
    assert plain["tiers"] == {"fast": ["m2"]}

    # Exact-каталог полный (включая orphan), тогда как capabilities сужены
    # до реальных моделей инструмента — права/Exact не расширяются и не теряются.
    assert "orphan" in body["exact_catalog"]
    assert {"m1", "m2", "sub1", "sub2"} <= set(body["exact_catalog"])
    assert set(body["capabilities"]["agents"]["coordinator"]["tools"][0]) >= {
        "tool_key", "settings", "values",
    }

    # PUT tier-значений из попапа проходит валидацию tool_tier_catalog
    # (strong/newtier есть только в профиле, не в сыром конфиге).
    tiers_payload = {
        "fast": {"model_key": "m2"},
        "strong": {"model_key": "m1", "effort": "high"},
        "newtier": {"model_key": "m2"},
    }
    r = _put(
        client, ctx, body["revision"],
        tool_settings={"base": {"orchestrate": {"tiers": tiers_payload}}},
    )
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved["tool_settings"]["base"]["orchestrate"]["tiers"] == tiers_payload

    reloaded = _get(client, ctx)
    orch_reloaded = _tool(reloaded, "orchestrate")
    assert orch_reloaded["values"]["tiers"] == tiers_payload
    assert orch_reloaded["tiers"] == {
        "fast": ["m2"],
        "strong": ["m1"],
        "newtier": ["m2"],
    }

    # Возврат на непрофилированный Custom: базовые models и raw fast
    # остаются из конфига, а tier-имена orchestrate без назначения типа
    # откатываются на legacy default (как это делает runtime resolve_tool).
    r = client.put("/api/model-profiles", json={"active": "custom"})
    assert r.status_code == 200, r.text
    legacy = _get(client, ctx)
    assert legacy["chain"] == ["m1", "m2"]
    orch_legacy = _tool(legacy, "orchestrate")
    assert orch_legacy["model_chain"] == ["sub1"]
    assert orch_legacy["tiers"] == {
        "fast": ["sub2", "sub1"],
        "strong": ["sub1"],
        "newtier": ["sub1"],
    }
    legacy_settings = {s["name"]: s for s in orch_legacy["settings"]}
    assert legacy_settings["model_key"]["scope"] == "tier"


def test_profile_tiers_without_legacy_tiers_appear_in_capabilities(tmp_path, monkeypatch):
    # Сырой orchestrate без tiers: профиль добавляет fast/strong/fresh —
    # scope обязан стать tier, а entry.tiers присутствовать.
    base = BASE_TEXT.replace(
        "    tiers: {fast: [sub2, sub1]}\n", ""
    )
    client = _make_client(tmp_path, monkeypatch, base_text=base)
    _set_profiles(client)
    ctx = _new_chat(client)

    body = _get(client, ctx)
    orch = _tool(body, "orchestrate")
    assert orch["model_chain"] == ["m2"]
    assert orch["tiers"] == {
        "fast": ["m2"],
        "strong": ["m1"],
        "newtier": ["m2"],
    }
    settings = {s["name"]: s for s in orch["settings"]}
    assert settings["model_key"]["scope"] == "tier"
    assert settings["effort"]["scope"] == "tier"
