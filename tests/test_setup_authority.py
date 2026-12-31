"""Подготовка (auto_run_tools/init_tools) и межсистемные права.

Проверяем реальные пути: ключевой агент верхнего уровня выполняет
systems_list, неключевой/вложенный/динамический — не запускает его вовсе
(без подстановки agent_id ключевого), а результат со статусом blocked не
считается успехом и не вклеивается в инструкции.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from core.agent_factory import AgentFactory
from core.factory.auto_run import _is_gate_block, failure_reason
from core.factory.run_context import AutoRunToolContext, GridRunContext
from core.system_access import SystemAccessBroker
from schemas import AgentConfig
from utils.exceptions import ConfigError


class FakeConfig:
    def __init__(self, agents, default_agent):
        self.config = SimpleNamespace(agents=agents, tools={})
        self._default_agent = default_agent
        self.project_tools_loader = None

    def get_default_agent(self):
        return self._default_agent

    def get_agent(self, key):
        return self.config.agents[key]

    def get_tool(self, key):
        raise ConfigError(f"Tool '{key}' not found")

    def get_working_directory(self):
        return "."


class RecordingObserver:
    def __init__(self):
        self.started = []
        self.finished = []

    def tool_call_started(self, agent_key, tool_name, params, **kwargs):
        self.started.append((agent_key, tool_name, kwargs))

    def tool_call_finished(self, agent_key, tool_name, result, **kwargs):
        self.finished.append((agent_key, tool_name, result, kwargs))


_MIXIN_METHODS = (
    "_auto_run_preamble",
    "_execute_auto_run_tools",
    "_execute_init_tools",
    "_init_tool_context",
    "_log_preparation",
    "_may_run_cross_system_tool",
    "_auto_run_working_dir",
    "_works_on_device",
    "_executes_on_device",
    "_substitute_tool_params",
    "_unlisted_auto_run_tool",
)


def _make_factory(config):
    factory = AgentFactory.__new__(AgentFactory)
    factory.config = config
    factory.container_id = None
    factory.confine_tools = False
    factory.action_gate = None
    factory._system_access_broker = None
    factory._system_access_key = None
    factory._stream_observer = RecordingObserver()
    factory._initialized_agents = set()
    factory._tool_cache = {}
    factory._agent_cache = {}
    factory._wrap_tool_with_policy = lambda tool, name, kind, effect=None: tool
    for name in _MIXIN_METHODS:
        setattr(factory, name, getattr(AgentFactory, name).__get__(factory, AgentFactory))
    return factory


@pytest.fixture
def runtime():
    main_config = FakeConfig(
        {
            "coordinator": AgentConfig(
                name="Coordinator", model="m",
                auto_run_tools=[{"name": "systems_list"}],
            ),
            "helper": AgentConfig(
                name="Helper", model="m",
                auto_run_tools=[{"name": "systems_list"}],
            ),
        },
        "coordinator",
    )
    knowledge_config = FakeConfig(
        {"reader": AgentConfig(name="Reader", model="m")}, "reader"
    )
    configs = {"main": main_config, "knowledge": knowledge_config}
    factories = {key: _make_factory(config) for key, config in configs.items()}
    broker = SystemAccessBroker(
        keys=lambda: ["main", "knowledge"],
        config=lambda key: configs[key],
        factory=lambda key: factories[key],
        agents=lambda key: configs[key].config.agents,
        default_agent=lambda key: configs[key].get_default_agent(),
    )
    for key, factory in factories.items():
        factory.bind_system_access(broker, key)
    factory = factories["main"]
    tools = broker.tools(factory, "main")
    return SimpleNamespace(
        configs=configs,
        factories=factories,
        broker=broker,
        factory=factory,
        tools=tools,
    )


def _top_level(runtime, agent_id="coordinator", **kwargs):
    return GridRunContext(
        factory=runtime.factory,
        agent_id=agent_id,
        user_id="alice",
        context_id="ctx-test",
        system_key="main",
        metadata={},
        **kwargs,
    )


async def test_top_level_key_agent_auto_runs_systems_list(runtime):
    agent = SimpleNamespace(tools=runtime.tools)
    ctx = _top_level(runtime)
    preamble = await runtime.factory._auto_run_preamble(
        "coordinator",
        runtime.configs["main"].get_agent("coordinator"),
        agent,
        ctx,
        "hello",
    )
    assert '"systems"' in preamble
    assert "knowledge" in preamble
    assert "blocked" not in preamble
    assert ctx.agent_id == "coordinator"
    assert any(name == "systems_list" for _, name, _ in runtime.factory._stream_observer.started)


@pytest.mark.parametrize(
    "agent_id, kwargs",
    [
        ("helper", {}),                       # неключевой агент
        (None, {}),                           # agent_id отсутствует — не подменяем ключевым
        ("coordinator", {"action_depth": 1}),  # вложенный (configured delegate)
        ("coordinator", {"system_access_active": True}),  # принявшая делегация
    ],
)
async def test_non_authorized_auto_run_excludes_systems_list(runtime, agent_id, kwargs):
    agent = SimpleNamespace(tools=runtime.tools)
    ctx = _top_level(runtime, agent_id=agent_id, **kwargs)
    preamble = await runtime.factory._auto_run_preamble(
        "coordinator",
        runtime.configs["main"].get_agent("coordinator"),
        agent,
        ctx,
        "hello",
    )
    assert preamble == ""
    assert ctx.agent_id == agent_id
    assert runtime.factory._stream_observer.started == []
    assert runtime.factory._stream_observer.finished == []


async def test_non_key_agent_with_own_auto_run_config_is_excluded(runtime):
    ctx = _top_level(runtime, agent_id="helper")
    preamble = await runtime.factory._auto_run_preamble(
        "helper",
        runtime.configs["main"].get_agent("helper"),
        SimpleNamespace(tools=runtime.tools),
        ctx,
        "hello",
    )
    assert preamble == ""
    assert runtime.factory._stream_observer.started == []


async def test_dynamic_executor_init_tools_exclude_cross_system(runtime):
    parent = _top_level(runtime)
    ctx = runtime.factory._init_tool_context("executor-1234", None, parent)
    assert ctx.agent_id == "executor-1234"
    assert ctx.action_depth == 1

    result = await runtime.factory._execute_init_tools(
        [{"name": "systems_list"}], runtime.tools, ctx
    )
    assert result.ok is True
    assert str(result) == ""
    assert result.outcomes == []
    assert runtime.factory._stream_observer.started == []


async def test_dynamic_agent_creation_drops_cross_system_tools_and_init(config_file):
    from core.config import Config

    config = Config(str(config_file))
    factory = AgentFactory(config)
    with patch("core.factory.models.AsyncOpenAI"), \
         patch("core.factory.models.VisionChatCompletionsModel") as mock_model, \
         patch("core.agent_factory.Agent") as mock_agent_class, \
         patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}), \
         patch.object(factory, "_resolve_tools_for_names", return_value=([], [], []), new_callable=AsyncMock) as resolve, \
         patch.object(factory, "_build_dynamic_agent_instructions", return_value="instr"), \
         patch.object(factory.models, "is_allowed", return_value=True):
        mock_model.return_value = Mock()
        mock_agent_class.return_value = Mock()
        await factory.create_dynamic_agent(
            name="executor-1234",
            instructions="do work",
            model_key="gpt-4",
            tool_names=["systems_list", "file_read"],
            init_tools=[{"name": "systems_list"}],
        )
        resolve.assert_awaited_once_with(["file_read"])
        agent = mock_agent_class.return_value
        assert agent._grid_missing_tools == ["systems_list"]
        instructions = mock_agent_class.call_args.kwargs["instructions"]
        assert "blocked" not in instructions
        assert "systems" not in instructions


async def test_blocked_result_is_failure_not_injected(runtime):
    blocked_payload = json.dumps({
        "status": "blocked",
        "reason": "Only the key agent of a system may call other systems",
    })

    async def fake_tool(ctx, args):
        return blocked_payload

    tool = SimpleNamespace(name="probe_tool", on_invoke_tool=fake_tool)
    agent_config = AgentConfig(
        name="Coordinator", model="m",
        auto_run_tools=[{"name": "probe_tool"}],
    )
    ctx = _top_level(runtime)
    info, complete = await runtime.factory._execute_auto_run_tools(
        "coordinator", agent_config, [tool], ".", ctx, every_run=False
    )
    assert info == ""
    assert blocked_payload not in info
    timings = ctx.metadata["preparation_timings"][-1]
    assert timings["steps"][0]["status"] == "failed"
    assert "Only the key agent" in timings["steps"][0]["detail"]


async def test_blocked_init_tool_fails_preparation_and_is_not_injected(runtime):
    blocked_payload = json.dumps({
        "status": "blocked",
        "reason": "Only the key agent of a system may call other systems",
    })

    async def fake_tool(ctx, args):
        return blocked_payload

    tool = SimpleNamespace(name="probe_tool", on_invoke_tool=fake_tool)
    ctx = _top_level(runtime)
    result = await runtime.factory._execute_init_tools(
        [{"name": "probe_tool"}], [tool], ctx
    )
    assert result.ok is False
    assert str(result) == ""
    assert blocked_payload not in str(result)
    failure = result.failures[0]
    assert failure.status == "failed"
    assert "Only the key agent" in failure.detail


def test_gate_block_is_distinct_from_broker_blocked():
    gate = json.dumps({"status": "blocked", "rule": "run_stopped"})
    broker = json.dumps({
        "status": "blocked",
        "reason": "Only the key agent of a system may call other systems",
    })
    assert _is_gate_block(gate) is True
    assert _is_gate_block(broker) is False
    assert failure_reason(gate) == "status 'blocked'"
    assert failure_reason(broker) == "Only the key agent of a system may call other systems"


async def test_real_broker_systems_list_binds_call_id_to_trace_and_policy(runtime):
    """Реальный broker.tools: AutoRunToolContext несёт GridRunContext хода,
    agent_id берётся из него, а один call_id связывает start/finish/policy."""
    seen = []

    def wrap_with_policy_spy(tool, tool_name, kind, effect=None):
        inner = tool.on_invoke_tool

        async def spy(ctx, args):
            seen.append((tool_name, ctx, args))
            return await inner(ctx, args)

        tool.on_invoke_tool = spy
        return tool

    runtime.factory._wrap_tool_with_policy = wrap_with_policy_spy
    tools = runtime.broker.tools(runtime.factory, "main")
    ctx = _top_level(runtime, run_id="turn-1")
    preamble = await runtime.factory._auto_run_preamble(
        "coordinator",
        runtime.configs["main"].get_agent("coordinator"),
        SimpleNamespace(tools=tools),
        ctx,
        "hello",
    )
    assert '"systems"' in preamble
    assert "blocked" not in preamble
    assert len(seen) == 1
    name, tool_ctx, _ = seen[0]
    assert name == "systems_list"
    assert isinstance(tool_ctx, AutoRunToolContext)
    assert tool_ctx.operator_configured is True
    # Сырой контекст — тот же GridRunContext хода; agent_id не подменён.
    assert tool_ctx.context is ctx
    assert tool_ctx.context.agent_id == "coordinator"
    started = runtime.factory._stream_observer.started
    finished = runtime.factory._stream_observer.finished
    assert len(started) == len(finished) == 1
    start_call_id = started[0][2]["call_id"]
    assert started[0][2]["startup"] is True
    assert start_call_id == tool_ctx.tool_call_id
    assert finished[0][3]["call_id"] == start_call_id


async def test_auto_run_call_ids_are_unique_per_step(runtime):
    seen = []

    async def fake_tool(ctx, args):
        seen.append(ctx.tool_call_id)
        await asyncio.sleep(0)
        return json.dumps({"ok": True})

    tool = SimpleNamespace(name="probe_tool", on_invoke_tool=fake_tool)
    agent_config = AgentConfig(
        name="Coordinator", model="m",
        auto_run_tools=[
            {"name": "probe_tool", "parallel": True},
            {"name": "probe_tool", "parallel": True},
        ],
    )
    ctx = _top_level(runtime, run_id="turn-1")
    info, complete = await runtime.factory._execute_auto_run_tools(
        "coordinator", agent_config, [tool], ".", ctx, every_run=False
    )
    assert complete is True
    started = runtime.factory._stream_observer.started
    finished = runtime.factory._stream_observer.finished
    start_ids = [entry[2]["call_id"] for entry in started]
    finish_ids = [entry[3]["call_id"] for entry in finished]
    assert len(start_ids) == 2
    assert len(set(start_ids)) == 2
    assert set(start_ids) == set(finish_ids)
    assert set(start_ids) == set(seen)
    assert all(call_id.startswith("auto:turn-1:") for call_id in start_ids)


async def test_auto_run_error_finish_uses_same_call_id(runtime):
    async def boom(ctx, args):
        raise RuntimeError("boom")

    tool = SimpleNamespace(name="probe_tool", on_invoke_tool=boom)
    agent_config = AgentConfig(
        name="Coordinator", model="m",
        auto_run_tools=[{"name": "probe_tool"}],
    )
    ctx = _top_level(runtime, run_id="turn-err")
    info, complete = await runtime.factory._execute_auto_run_tools(
        "coordinator", agent_config, [tool], ".", ctx, every_run=False
    )
    assert info == ""
    assert complete is True
    started = runtime.factory._stream_observer.started
    finished = runtime.factory._stream_observer.finished
    assert len(started) == len(finished) == 1
    assert finished[0][3]["call_id"] == started[0][2]["call_id"]
    assert started[0][2]["call_id"].startswith("auto:turn-err:")
