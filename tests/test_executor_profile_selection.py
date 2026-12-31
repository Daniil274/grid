"""Реальный путь Orchestrate: выбранная профилем цепочка исполнителя.

Проверяет без генераций: инструмент orchestrate берётся через
``Config.get_tool`` (профиль уже применён), пустая назначенная цепочка не
откатывается к модели дефолтного агента, явная смена tier на resume не
тащит старый per-call model, а Exact и легаси без профиля сохранены.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from core.config.config import Config
from core.fallback_model import ModelOverride
from core.model_profiles import ModelProfiles
from core.run_stream import RunOutcome
from tools.orchestrator_tools import ORCHESTRATOR_TOOLS, _LOOSE_EXECUTORS


def _write_config(tmp_path, *, tool_models=("m2",)):
    document = {
        "settings": {"default_agent": "coder"},
        "providers": {
            "p1": {"name": "p1", "base_url": "https://api.openai.com/v1"},
            "p2": {"name": "p2", "base_url": "https://openrouter.ai/api/v1"},
        },
        "models": {
            "m1": {"name": "model-one", "provider": "p1"},
            "m2": {"name": "model-two", "provider": "p2"},
        },
        "tools": {
            "orchestrate": {
                "type": "function",
                "models": list(tool_models) if tool_models is not None else None,
                "tiers": {
                    "fast": list(tool_models or []),
                    "strong": list(tool_models or []),
                },
                "model_choice": True,
                "resume_compact_tokens": 0,
            }
        },
        "agents": {
            "coder": {"name": "Coder", "model": ["m2"], "tools": []},
        },
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def _service(tmp_path, base_config):
    return ModelProfiles(
        personal_path=tmp_path / "personal.json",
        admin_path=tmp_path / "admin.json",
        is_admin=True,
        user_id="u1",
        server_providers=lambda: dict(base_config.config.providers),
        server_models=lambda: dict(base_config.config.models),
        connected=lambda pid, spec: pid == "p1",
    )


def _configure_profile(service, *, profiles, active):
    service.update(
        {
            "types": {"fast": "Fast", "strong": "Strong"},
            "profiles": profiles,
            "orchestrate": {
                "default": "fast",
                "tiers": {"fast": "fast", "strong": "strong"},
            },
            "active": active,
        }
    )


def _fake_factory(config, *, chat_id="ctx-11111111", model_key="m1"):
    factory = Mock()
    factory.config = config
    factory.get_active_context_id = Mock(return_value=chat_id)
    factory.resolve_model_key = Mock(side_effect=lambda key: key or "default-agent-model")
    agent = Mock()
    agent.name = "fake_agent"
    agent._grid_model_key = model_key
    agent._grid_missing_tools = []
    factory.create_dynamic_agent = AsyncMock(return_value=agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))
    return factory


async def _call(factory, *, override=None, **arguments):
    ctx = Mock()
    ctx.context = SimpleNamespace(
        factory=factory,
        user_id="user-123",
        context_id="ctx-11111111",
        pipeline_id=None,
        orchestrate_model_override=override,
        tool_overrides=None,
    )
    out = await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(
        ctx, input=json.dumps({"task": "goal", **arguments})
    )
    return out


class _TieredFactory:
    """Минимальная фабрика для resume-тестов без реальных генераций."""

    def __init__(self, *, chat_id="ctx-22222222"):
        self.config = Mock()
        self.config.get_tool = Mock(
            return_value=SimpleNamespace(
                models=["worker-model"],
                tiers={
                    "fast": ["cheap-a", "cheap-b"],
                    "strong": ["big", "strong-b"],
                },
                model_choice=True,
                resume_compact_tokens=0,
            )
        )
        self.get_active_context_id = Mock(return_value=chat_id)
        self.resolve_model_key = Mock(side_effect=lambda key: key)
        agent = Mock()
        agent.name = "fake_agent"
        agent._grid_model_key = None
        agent._grid_missing_tools = []
        self.create_dynamic_agent = AsyncMock(return_value=agent)
        self.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))


@pytest.mark.asyncio
async def test_orchestrate_runtime_uses_profile_resolved_tool(tmp_path):
    cfg_path = _write_config(tmp_path)
    base = Config(str(cfg_path), str(tmp_path))
    service = _service(tmp_path, base)
    config = Config(str(cfg_path), str(tmp_path), model_profiles=service)
    _configure_profile(
        service,
        active="p1p",
        profiles={
            "custom": {"name": "Custom", "providers": [], "types": {}},
            "p1p": {
                "name": "P1",
                "providers": ["p1"],
                "types": {"fast": ["m1"], "strong": ["m1"]},
            },
        },
    )
    # Профиль уже применён в get_tool: legacy m2 заменён на m1.
    resolved = config.get_tool("orchestrate")
    assert resolved.models == ["m1"]
    assert resolved.tiers == {"fast": ["m1"], "strong": ["m1"]}

    factory = _fake_factory(config, model_key="m1")
    out = json.loads(await _call(factory, tier="fast"))
    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert (kwargs["model_key"], kwargs["fallback_model_keys"]) == ("m1", [])
    factory.resolve_model_key.assert_called_once_with("m1")
    assert out["tier"] == "fast"


@pytest.mark.asyncio
async def test_empty_assigned_chain_does_not_fall_back_to_default_agent_model(tmp_path):
    cfg_path = _write_config(tmp_path)
    base = Config(str(cfg_path), str(tmp_path))
    service = _service(tmp_path, base)
    config = Config(str(cfg_path), str(tmp_path), model_profiles=service)
    _configure_profile(
        service,
        active="p1p",
        profiles={
            "custom": {"name": "Custom", "providers": [], "types": {}},
            "p1p": {
                "name": "P1",
                "providers": ["p1"],
                # m2 принадлежит p2: назначенные цепочки фильтруются в пустоту.
                "types": {"fast": ["m2"], "strong": ["m2"]},
            },
        },
    )
    resolved = config.get_tool("orchestrate")
    assert resolved.models == []
    assert resolved.tiers == {"fast": [], "strong": []}

    factory = _fake_factory(config)
    out = await _call(factory)
    assert "tools.orchestrate.models has no available models" in out
    factory.create_dynamic_agent.assert_not_awaited()
    factory.resolve_model_key.assert_not_called()

    out = await _call(factory, tier="fast")
    assert "tier 'fast' has no available models" in out
    factory.create_dynamic_agent.assert_not_awaited()
    factory.resolve_model_key.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_without_profile_or_configured_models_still_uses_default_agent(tmp_path):
    cfg_path = _write_config(tmp_path, tool_models=None)
    config = Config(str(cfg_path), str(tmp_path))
    tool = config.get_tool("orchestrate")
    assert tool.models is None

    factory = _fake_factory(config, model_key="default-agent-model")
    out = json.loads(await _call(factory))
    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert kwargs["model_key"] == "default-agent-model"
    assert kwargs["fallback_model_keys"] == []
    factory.resolve_model_key.assert_called_once_with(None)
    assert out["final"] == "DRAFT"


@pytest.mark.asyncio
async def test_profile_runtime_keeps_exact_manual_override(tmp_path):
    cfg_path = _write_config(tmp_path)
    base = Config(str(cfg_path), str(tmp_path))
    service = _service(tmp_path, base)
    config = Config(str(cfg_path), str(tmp_path), model_profiles=service)
    _configure_profile(
        service,
        active="p1p",
        profiles={
            "custom": {"name": "Custom", "providers": [], "types": {}},
            "p1p": {
                "name": "P1",
                "providers": ["p1"],
                "types": {"fast": ["m1"], "strong": ["m1"]},
            },
        },
    )
    factory = _fake_factory(config, model_key="m2")
    out = json.loads(await _call(factory, override=ModelOverride("m2")))
    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert (kwargs["model_key"], kwargs["fallback_model_keys"]) == ("m2", [])
    assert out["final"] == "DRAFT"


@pytest.mark.asyncio
async def test_explicit_tier_change_drops_inherited_model_on_resume():
    _LOOSE_EXECUTORS.clear()
    factory = _TieredFactory()
    first = json.loads(
        await _call(factory, tier="fast", model="cheap-b")
    )
    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert (kwargs["model_key"], kwargs["fallback_model_keys"]) == (
        "cheap-b",
        ["cheap-a"],
    )

    # Обычный resume без аргументов сохраняет прежний tier и model.
    resumed = json.loads(await _call(factory, context_id=first["context_id"]))
    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert (kwargs["model_key"], kwargs["fallback_model_keys"]) == (
        "cheap-b",
        ["cheap-a"],
    )
    assert resumed["tier"] == "fast"

    # Явная смена tier — новая цепочка; старый cheap-b не должен её подавлять.
    changed = json.loads(
        await _call(factory, context_id=first["context_id"], tier="strong")
    )
    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert (kwargs["model_key"], kwargs["fallback_model_keys"]) == (
        "big",
        ["strong-b"],
    )
    assert changed["tier"] == "strong"

    # Новый явный model при смене tier по-прежнему применяется.
    await _call(
        factory, context_id=changed["context_id"], tier="fast", model="cheap-a"
    )
    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert (kwargs["model_key"], kwargs["fallback_model_keys"]) == (
        "cheap-a",
        ["cheap-b"],
    )
