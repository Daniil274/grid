# -*- coding: utf-8 -*-
"""Снимок инструкций проекта: пин корневого хода и доставка дереву исполнения.

Все маркеры синтетические. Покрытие: неизменяемость и непредставимость в
repr/JSON, корневая компиляция как раньше, child-компиляция только
правил явной аудитории конкретной системы, пин между correction-retry,
безопасное возобновление после прерывания, configured/nested/orchestrate/
parallel/init_tools, межсистемный delegate без снимка (брокер закрыт до e3),
доверенная привязка хоста (гость/чужой проект), аудитория в реестре и API
(старые правила — только корню, wildcard запрещён).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from core.agent_factory import AgentFactory
from core.factory.run_context import GridRunContext
from core.factory.turns import TurnRunner
from core.instruction_snapshot import (
    ProjectInstructionRule,
    ProjectInstructionsSnapshot,
    coerce_snapshot,
)
from tests.test_instruction_registry import _client, _legacy_user, _post, _reg, client, project, space  # noqa: F401
from tests.test_system_access import runtime  # noqa: F401
from web_chat import instruction_registry as registry

ROOT_ONLY = "ROOT-ONLY-MARKER"
ROOT_AGENT = "ROOT-AGENT-MARKER"
CHILD_OK = "CHILD-OK-MARKER"
AGENT_CHILD = "AGENT-CHILD-MARKER"
OTHER_OK = "OTHER-SYSTEM-MARKER"
# Синтетические ключи систем: «главная» фабрика тестов и чужая система.
SYSTEM_MAIN = "sys-main"
SYSTEM_OTHER = "sys-other"


def _snapshot(**overrides) -> ProjectInstructionsSnapshot:
    kwargs = dict(
        project_id="prj-synth",
        revision=7,
        rules=(
            ProjectInstructionRule(content=ROOT_ONLY, origin="user", id="r-root"),
            ProjectInstructionRule(content=CHILD_OK, origin="user", id="r-child", delivery_systems=(SYSTEM_MAIN,)),
            ProjectInstructionRule(content=AGENT_CHILD, origin="agent", id="r-agent-child", delivery_systems=(SYSTEM_MAIN,)),
            ProjectInstructionRule(content=OTHER_OK, origin="user", id="r-other", delivery_systems=(SYSTEM_OTHER,)),
            ProjectInstructionRule(content=ROOT_AGENT, origin="agent", id="r-agent-root"),
        ),
    )
    kwargs.update(overrides)
    return ProjectInstructionsSnapshot(**kwargs)


# -- сам снимок ----------------------------------------------------------------------


def test_snapshot_is_immutable_and_repr_is_redacted():
    snapshot = _snapshot()
    with pytest.raises(FrozenInstanceError):
        snapshot.revision = 99
    with pytest.raises(FrozenInstanceError):
        snapshot.rules[0].delivery_systems = (SYSTEM_MAIN,)
    assert isinstance(snapshot.rules, tuple)
    shown = repr(snapshot)
    for marker in (ROOT_ONLY, CHILD_OK, AGENT_CHILD, ROOT_AGENT, OTHER_OK):
        assert marker not in shown
        assert marker not in repr(snapshot.rules[0])
    # Не сериализуется: в JSON-конверт снимок сам по себе не ложится.
    with pytest.raises(TypeError):
        json.dumps(snapshot)
    ctx = GridRunContext(factory=object(), project_instructions_snapshot=snapshot)
    assert ROOT_ONLY not in repr(ctx) and CHILD_OK not in repr(ctx)


def test_snapshot_render_root_all_child_only_optin():
    snapshot = _snapshot()
    root = snapshot.render_root()
    assert root is not None and root.startswith("## Инструкции проекта\nРевизия: 7\n")
    assert "приоритетнее" in root
    for marker in (ROOT_ONLY, CHILD_OK, AGENT_CHILD, ROOT_AGENT, OTHER_OK):
        assert marker in root
    child = snapshot.render_child(SYSTEM_MAIN)
    assert child is not None
    assert CHILD_OK in child and AGENT_CHILD in child
    assert ROOT_ONLY not in child and ROOT_AGENT not in child and OTHER_OK not in child
    other = snapshot.render_child(SYSTEM_OTHER)
    assert other is not None and OTHER_OK in other and CHILD_OK not in other
    # Без явной системы и для неизвестной системы дочерней доставки нет.
    assert snapshot.render_child() is None and snapshot.render_child("sys-unknown") is None
    # Wildcard и строка вместо списка аудиторию не строят.
    with pytest.raises(ValueError):
        ProjectInstructionRule(content="x", delivery_systems=("*",))
    with pytest.raises((TypeError, ValueError)):
        ProjectInstructionRule(content="x", delivery_systems=SYSTEM_MAIN)
    # Пустой снимок секцию не даёт вообще.
    empty = ProjectInstructionsSnapshot(project_id="prj-synth")
    assert empty.render_root() is None and empty.render_child(SYSTEM_MAIN) is None


def test_coerce_legacy_dict_rules_are_root_only():
    snapshot = coerce_snapshot({"revision": 3, "user_text": ROOT_ONLY, "agent_text": ROOT_AGENT})
    assert snapshot is not None and snapshot.revision == 3
    assert snapshot.render_root() is not None and ROOT_ONLY in snapshot.render_root()
    # Legacy-форма правил не знает: дочерней доставки у неё нет.
    assert snapshot.render_child(SYSTEM_MAIN) is None
    assert coerce_snapshot({"user_text": 123, "agent_text": "x"}) is None
    assert coerce_snapshot("nope") is None
    assert coerce_snapshot(None) is None


def test_coerce_structured_dict_filters_inactive_and_strict_optin():
    snapshot = coerce_snapshot({
        "project_id": "prj-synth", "revision": "9",
        "rules": [
            {"content": CHILD_OK, "origin": "user", "enabled": True, "delivery_systems": [SYSTEM_MAIN, SYSTEM_MAIN]},
            {"content": ROOT_ONLY, "origin": "user", "enabled": True, "delivery_systems": "*"},
            {"content": "WILD-MARKER", "origin": "user", "enabled": True, "delivery_systems": ["all"]},
            {"content": "LEGACY-BOOL-MARKER", "origin": "user", "enabled": True, "apply_to_children": True},
            {"content": "DISABLED-MARKER", "origin": "agent", "enabled": False, "delivery_systems": [SYSTEM_MAIN]},
            {"content": "", "origin": "user"},
            {"content": 42, "origin": "user"},
            "garbage",
        ],
    })
    assert snapshot is not None and snapshot.project_id == "prj-synth" and snapshot.revision == 9
    child = snapshot.render_child(SYSTEM_MAIN) or ""
    assert CHILD_OK in child
    # Строгая аудитория: wildcard, строка и старый boolean её не расширяют.
    for marker in (ROOT_ONLY, "WILD-MARKER", "LEGACY-BOOL-MARKER", "DISABLED-MARKER"):
        assert marker not in child
    assert snapshot.rules[0].delivery_systems == (SYSTEM_MAIN,)


# -- провайдер/пин в фабрике ---------------------------------------------------------


def _runner_with(provider=None):
    runner = object.__new__(TurnRunner)
    if provider is not None:
        runner.project_instructions_snapshot = provider
    return runner


def test_provider_coercion_and_broken_provider():
    snapshot = _snapshot()
    assert _runner_with(lambda cid: snapshot).project_instructions_snapshot_for("c") is snapshot
    structured = _runner_with(lambda cid: {"revision": 1, "rules": []})
    got = structured.project_instructions_snapshot_for("c")
    assert got is not None and got.is_empty

    def broken(cid):
        raise RuntimeError("boom")

    assert _runner_with(broken).project_instructions_snapshot_for("c") is None
    assert _runner_with().project_instructions_snapshot_for("c") is None
    assert _runner_with(lambda cid: 42).project_instructions_snapshot_for("c") is None


class _CaptureStream:
    def __init__(self, text):
        self.final_output = text

    async def stream_events(self):
        yield SimpleNamespace(
            type="response.output_text.delta",
            item=SimpleNamespace(type="message"),
            delta=self.final_output,
        )


class _HangStream:
    final_output = ""

    async def stream_events(self):
        yield SimpleNamespace(
            type="response.output_text.delta",
            item=SimpleNamespace(type="message"),
            delta="start",
        )
        await asyncio.sleep(30)


class _CaptureRunner:
    """Runner хода в стиле доказанного harness P0: статик на каждый вызов."""

    calls = []
    outputs = []
    hang = False

    @staticmethod
    def run_streamed(agent, message, context, max_turns, session, run_config=None):
        _CaptureRunner.calls.append(
            {"agent": agent, "instructions": agent.instructions, "context": context}
        )
        if _CaptureRunner.hang:
            return _HangStream()
        text = _CaptureRunner.outputs.pop(0) if _CaptureRunner.outputs else "ok"
        return _CaptureStream(text)


def _runtime_factory(tmp_path, monkeypatch):
    """Фабрика с кэшированным агентом и перехваченным Runner (как в P0-тестах)."""
    from unittest.mock import AsyncMock

    import agents as agents_module
    from agents import Agent

    from core.config import Config as _Config

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
settings:
  default_agent: "test_agent"
  max_history: 5
  max_turns: 2
  agent_timeout: 30
  working_directory: "."
  config_directory: "."
  allow_path_override: true
  mcp_enabled: false
  agent_logging:
    enabled: false
providers:
  openai:
    name: "openai"
    base_url: "https://api.openai.com/v1"
models:
  gpt-4:
    name: "gpt-4"
    provider: "openai"
prompt_templates:
  base: |
    You are a helpful assistant.
agents:
  test_agent:
    name: "Test Agent"
    model: "gpt-4"
    tools: []
    base_prompt: "base"
    description: "Test agent"
""",
        encoding="utf-8",
    )
    factory = AgentFactory(_Config(str(config_path)))
    factory.system_key = SYSTEM_MAIN
    cached = Agent(name="Test Agent", instructions="CACHED-INSTRUCTIONS")
    cached._grid_agent_key = "test_agent"
    cached._grid_skipped_models = []
    _CaptureRunner.calls = []
    _CaptureRunner.outputs = []
    _CaptureRunner.hang = False
    monkeypatch.setattr(factory, "create_agent", AsyncMock(return_value=cached))
    monkeypatch.setattr(agents_module, "Runner", _CaptureRunner)
    return factory, cached


@pytest.mark.asyncio
async def test_root_turn_pins_snapshot_before_preamble(tmp_path, monkeypatch):
    factory, cached = _runtime_factory(tmp_path, monkeypatch)
    snapshot = _snapshot()
    provider_calls = []

    def provider(context_id):
        provider_calls.append(context_id)
        return snapshot

    factory.project_instructions_snapshot = provider
    preamble_snapshots = []
    real_preamble = factory._auto_run_preamble

    async def spy_preamble(*args, **kwargs):
        preamble_snapshots.append(args[3].project_instructions_snapshot)
        return await real_preamble(*args, **kwargs)

    factory._auto_run_preamble = spy_preamble

    assert await factory.run_agent("test_agent", "hello", stream=True) == "ok"

    assert len(provider_calls) == 1 and provider_calls[0]
    # Преамбула (autorun/init этого хода) уже видела тот же пин.
    assert preamble_snapshots == [snapshot]
    call = _CaptureRunner.calls[0]
    assert call["context"].project_instructions_snapshot is snapshot
    # Корень компилирует все правила снимка, как прежняя секция хода.
    assert ROOT_ONLY in call["instructions"] and CHILD_OK in call["instructions"]
    assert "helpful assistant" in call["instructions"]
    # Кэшированный агент чата не загрязнён.
    assert cached.instructions == "CACHED-INSTRUCTIONS"


@pytest.mark.asyncio
async def test_correction_retry_keeps_pinned_snapshot(tmp_path, monkeypatch):
    factory, _cached = _runtime_factory(tmp_path, monkeypatch)
    first = _snapshot()
    second = _snapshot(
        revision=8,
        rules=(ProjectInstructionRule(content="SECOND-TURN-MARKER", origin="user"),),
    )
    snapshots = [first, second]
    provider_calls = []

    def provider(context_id):
        provider_calls.append(context_id)
        return snapshots[min(len(provider_calls) - 1, 1)]

    factory.project_instructions_snapshot = provider
    _CaptureRunner.outputs = ["<tool_call><function=beads_show></function></tool_call>", "ok-2"]
    assert await factory.run_agent("test_agent", "hello", stream=True) == "ok-2"
    # Один ход — один снимок: провайдер спросили один раз, обе попытки с пином.
    assert len(provider_calls) == 1
    assert len(_CaptureRunner.calls) == 2
    for call in _CaptureRunner.calls:
        assert call["context"].project_instructions_snapshot is first
        assert CHILD_OK in call["instructions"]
        assert "SECOND-TURN-MARKER" not in call["instructions"]


@pytest.mark.asyncio
async def test_resume_after_timeout_takes_fresh_trusted_snapshot(tmp_path, monkeypatch):
    factory, _cached = _runtime_factory(tmp_path, monkeypatch)
    state = {"snapshot": _snapshot()}
    provider_calls = []

    def provider(context_id):
        provider_calls.append(context_id)
        return state["snapshot"]

    factory.project_instructions_snapshot = provider
    monkeypatch.setattr(factory.config, "get_agent_timeout", lambda _key=None: 0.05)
    _CaptureRunner.hang = True
    await factory.run_agent("test_agent", "long work", stream=True)
    context_id = provider_calls[0]
    # Прерванный ход записан без текстов проекта: в метаданных маркеров нет,
    # снимок никуда не сериализован — возобновлять нечего и нечего подделать.
    meta_shown = repr(factory.context_manager.get_all_metadata(context_id=context_id))
    assert ROOT_ONLY not in meta_shown and CHILD_OK not in meta_shown

    _CaptureRunner.hang = False
    _CaptureRunner.outputs = ["resumed-ok"]
    state["snapshot"] = _snapshot(
        revision=8,
        rules=(ProjectInstructionRule(content="RESUMED-MARKER", origin="user"),),
    )
    assert await factory.continue_agent("test_agent", context_id=context_id, stream=True) == "resumed-ok"
    resumed = _CaptureRunner.calls[-1]
    assert resumed["context"].project_instructions_snapshot is state["snapshot"]
    assert "RESUMED-MARKER" in resumed["instructions"]
    assert ROOT_ONLY not in resumed["instructions"]
    # Провайдера спрашивали только по корневому context_id, не по дочерним.
    assert provider_calls and all(cid == context_id for cid in provider_calls)


# -- configured/nested agent tool + его init_tools ----------------------------------


@pytest.mark.asyncio
async def test_configured_agent_tool_delivers_child_snapshot(monkeypatch):
    from unittest.mock import AsyncMock

    from tests.test_tracker_handoff import agent_tool_context, agent_tool_factory, prepared, outcome
    from core.factory.auto_run import DONE

    factory = agent_tool_factory(prepared("prepared-ctx", [outcome("beads_show", DONE, "")]))
    factory.config.get_agent_timeout = lambda _k: 0
    factory.config.get_max_turns = lambda _k: 0
    factory._run_config = lambda *a, **k: None
    factory._consume_stream = AsyncMock()
    factory.system_key = SYSTEM_MAIN
    factory._resolve_init_tool_pool = AsyncMock(return_value={})
    snapshot = _snapshot()
    parent = agent_tool_context(factory)
    parent.context.project_instructions_snapshot = snapshot
    parent.context.system_key = SYSTEM_MAIN

    captured = {}

    class _Runner:
        def run_streamed(self, starting_agent=None, context=None, **_kw):
            captured["agent"] = starting_agent
            captured["context"] = context
            return SimpleNamespace(final_output="child-done")

    monkeypatch.setattr("core.factory.tools.get_runner", lambda: _Runner())
    cached = SimpleNamespace(name="worker", tools=[], instructions="BASE")
    tool = factory._create_context_aware_agent_tool("worker", cached, "call_worker", "hand a task")
    out = await tool.on_invoke_tool(
        parent,
        json.dumps({
            "input": "do the task",
            "init_tools": json.dumps([{"name": "beads_show", "parameters": {}}]),
        }),
    )
    assert out == "child-done"
    # Клон на вызов несёт child-секцию; кеш и его instructions не тронуты.
    assert captured["agent"] is not cached
    assert CHILD_OK in captured["agent"].instructions and AGENT_CHILD in captured["agent"].instructions
    assert ROOT_ONLY not in captured["agent"].instructions
    assert cached.instructions == "BASE"
    # Тот же пин ушёл в контекст запуска и в init_tools подготовку.
    assert captured["context"].project_instructions_snapshot is snapshot
    init_ctx = factory._execute_init_tools.await_args.args[2]
    assert init_ctx.project_instructions_snapshot is snapshot
    assert init_ctx.system_key == SYSTEM_MAIN


# -- orchestrate -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orchestrate_pins_snapshot_for_executor_and_its_run():
    from tests.test_orchestrator_tools import _orchestrate_ctx, _tiered_factory

    factory = _tiered_factory()
    snapshot = _snapshot()
    out = await _orchestrate_ctx(factory, {"project_instructions_snapshot": snapshot})
    payload = json.loads(out)
    assert payload["final"] == "DRAFT"
    executor_ctx = factory.create_dynamic_agent.await_args.kwargs["run_context"]
    assert executor_ctx.project_instructions_snapshot is snapshot
    assert factory.run_agent_object.await_args.kwargs["project_instructions_snapshot"] is snapshot
    # Книга исполнителей тексты правил не хранит (record пишется в metadata).
    meta = repr(factory.context_manager.metadata)
    assert CHILD_OK not in meta and ROOT_ONLY not in meta


@pytest.mark.asyncio
async def test_create_dynamic_agent_compiles_only_child_rules(tmp_path, monkeypatch):
    factory, _runner = _runtime_factory(tmp_path, monkeypatch)
    captured = {}

    class _FakeAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("core.agent_factory.Agent", _FakeAgent)
    monkeypatch.setattr(
        factory, "_resolve_tools_for_names",
        lambda *a, **k: _resolved_empty(),
    )
    factory._build_dynamic_agent_instructions = lambda instructions, names: instructions
    factory.models.sdk_models = lambda *a, **k: [
        ("synthetic-sdk-model", SimpleNamespace(provider="openai", vision=None), "")
    ]
    factory.models.settings = lambda *a, **k: None
    factory.models.input_modalities = lambda *a, **k: []
    snapshot = _snapshot()
    parent = GridRunContext(factory=factory, project_instructions_snapshot=snapshot)
    await factory.create_dynamic_agent(
        name="executor-x", instructions="ROLE", model_key="gpt-4", tool_names=[], run_context=parent
    )
    instructions = captured["instructions"]
    assert "ROLE" in instructions and CHILD_OK in instructions and AGENT_CHILD in instructions
    assert ROOT_ONLY not in instructions and ROOT_AGENT not in instructions

    # Вызывающий контекст другой системы: аудитория sys-main не попадает.
    captured.clear()
    other_parent = GridRunContext(
        factory=factory, project_instructions_snapshot=snapshot, system_key=SYSTEM_OTHER
    )
    await factory.create_dynamic_agent(
        name="executor-x", instructions="ROLE", model_key="gpt-4", tool_names=[],
        run_context=other_parent,
    )
    assert CHILD_OK not in captured["instructions"] and OTHER_OK in captured["instructions"]

    captured.clear()
    await factory.create_dynamic_agent(
        name="executor-y", instructions="ROLE", model_key="gpt-4", tool_names=[]
    )
    assert CHILD_OK not in captured["instructions"]


async def _resolved_empty():
    return [], [], []


# -- parallel ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parallel_sibling_sees_same_snapshot(tmp_path):
    from tools.parallel_tools import parallel_tool

    from tests.test_parallel_tools import _context, _tool
    from utils.tool_effects import read

    snapshot = _snapshot()
    parent = _context(tmp_path)
    parent.context.project_instructions_snapshot = snapshot
    seen = {}

    async def body(sys_ctx, arguments):
        ctx = sys_ctx.context
        seen["snapshot"] = ctx.project_instructions_snapshot
        child = ctx.project_instructions_snapshot.render_child(SYSTEM_MAIN) or ""
        return {"child_ok": CHILD_OK in child, "root_only": ROOT_ONLY in child}

    tool = parallel_tool([_tool("probe", read(), body)], max_parallel=1)
    payload = {"calls": [{"tool": "probe", "arguments": "{}", "write_paths": []}]}
    out = json.loads(await tool.on_invoke_tool(parent, json.dumps(payload)))
    assert seen["snapshot"] is snapshot
    assert out["results"][0]["output"] == {"child_ok": True, "root_only": False}
    assert OTHER_OK in (snapshot.render_child(SYSTEM_OTHER) or "")


# -- init_tools контекст --------------------------------------------------------------------


def test_init_tool_context_inherits_snapshot(tmp_path, monkeypatch):
    factory, _runner = _runtime_factory(tmp_path, monkeypatch)
    snapshot = _snapshot()
    parent = GridRunContext(
        factory=factory, context_id="ctx-conversation", user_id="u1",
        project_instructions_snapshot=snapshot,
    )
    child = factory._init_tool_context("executor", None, parent)
    assert child.project_instructions_snapshot is snapshot
    assert child.system_key == SYSTEM_MAIN
    bare = factory._init_tool_context("executor", None, None)
    assert bare.project_instructions_snapshot is None


# -- межсистемный delegate ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_system_delegate_drops_snapshot(runtime):
    # Брокер закрыт до e3: даже правило с явной аудиторией целевой системы
    # межсистемно не уходит — ни объектом, ни секцией.
    snapshot = ProjectInstructionsSnapshot(
        project_id="prj-synth",
        revision=1,
        rules=(
            ProjectInstructionRule(
                content=CHILD_OK, origin="user", delivery_systems=("knowledge",)
            ),
        ),
    )
    runtime.parent.project_instructions_snapshot = snapshot
    await runtime.broker.delegate("main", "knowledge", "do a subtask", runtime.parent)
    child_ctx = runtime.calls[0]["context"]
    assert child_ctx.project_instructions_snapshot is None
    assert child_ctx.system_key is None
    assert CHILD_OK not in getattr(runtime.calls[0]["starting_agent"], "instructions", "")


# -- доверенная привязка хоста (web_chat.space) -----------------------------------------


def _space_with(conversations):
    from tests.test_project_instruction_runtime import FakeStore, _space

    return _space(conversations, FakeStore(["prj-1"]))


def test_space_snapshot_binding_registry_and_refusals(monkeypatch):
    import sys as _sys
    from types import SimpleNamespace as _NS

    from tests.test_project_instruction_runtime import FakeConversations, _install_module

    calls = []

    def read_registry(space, project_id):
        calls.append((space, project_id))
        return {
            "revision": 5,
            "rules": [
                {"id": "r1", "content": ROOT_ONLY, "origin": "user", "enabled": True, "delivery_systems": []},
                {"id": "r2", "content": CHILD_OK, "origin": "user", "enabled": True, "delivery_systems": [SYSTEM_MAIN]},
                {"id": "r3", "content": "OFF-MARKER", "origin": "agent", "enabled": False, "delivery_systems": [SYSTEM_MAIN]},
            ],
        }

    fake_registry = _NS(read_registry=read_registry)
    fake_legacy = _NS(
        read_state=lambda space, pid: {"revision": 1, "user_text": "", "agent_text": ""},
        apply_action=lambda *a, **k: None,
        propose=lambda *a, **k: None,
        db_path=lambda space: None,
        is_available=lambda space: True,
    )
    _install_module(monkeypatch, fake_legacy)
    monkeypatch.setitem(_sys.modules, "web_chat.instruction_registry", fake_registry)
    monkeypatch.setattr("web_chat.instruction_registry", fake_registry)
    conversations = FakeConversations({
        "ctx-a": {"root": "ctx-a", "project_id": "prj-1"},
        "ctx-plain": {"root": "ctx-plain"},
        "ctx-evil": {"root": "ctx-evil", "project_id": "prj-evil"},
        "ctx-guest": {"root": "ctx-guest", "project_id": "prj-1", "created_by_guest": "Гость"},
    })
    space = _space_with(conversations)

    snapshot = space.project_instructions_snapshot_for_context("ctx-a")
    assert snapshot is not None
    assert snapshot.project_id == "prj-1" and snapshot.revision == 5
    root = snapshot.render_root() or ""
    child = snapshot.render_child(SYSTEM_MAIN) or ""
    assert ROOT_ONLY in root and CHILD_OK in root and "OFF-MARKER" not in root
    assert CHILD_OK in child and ROOT_ONLY not in child
    assert snapshot.render_child(SYSTEM_OTHER) is None
    assert len(calls) == 1

    calls.clear()
    assert space.project_instructions_snapshot_for_context("ctx-plain") is None
    assert space.project_instructions_snapshot_for_context("ctx-guest") is None
    assert space.project_instructions_snapshot_for_context("ctx-evil") is None
    assert space.project_instructions_snapshot_for_context("ctx-absent") is None
    # Чужие/гостевые привязки реестр даже не спрашивают.
    assert calls == []


def test_space_snapshot_legacy_fallback_is_root_only(monkeypatch):
    import sys as _sys

    from tests.test_project_instruction_runtime import FakeConversations, _fake_module, _install_module

    states = {"prj-1": {"revision": 2, "user_text": ROOT_ONLY, "agent_text": AGENT_CHILD}}
    _install_module(monkeypatch, _fake_module(states, []))
    monkeypatch.setitem(_sys.modules, "web_chat.instruction_registry", None)
    space = _space_with(FakeConversations({"ctx-a": {"root": "ctx-a", "project_id": "prj-1"}}))
    snapshot = space.project_instructions_snapshot_for_context("ctx-a")
    assert snapshot is not None
    assert snapshot.render_child(SYSTEM_MAIN) is None
    assert ROOT_ONLY in (snapshot.render_root() or "")


# -- реестр: opt-in и защита старых правил ------------------------------------------------


def test_registry_audience_defaults_and_agent_cannot_widen(tmp_path):
    from tests.test_project_instruction_runtime import _owner_action, _real_registry_space
    from web_chat import project_instructions as legacy

    reg, space = _real_registry_space(tmp_path)
    # Legacy-блок владельца: правило выводится без аудитории (только корню).
    legacy.apply_action(space, "prj-1", action="save", base_revision=0, user_text=ROOT_ONLY)
    state = reg.read_registry(space, "prj-1")
    legacy_rule = next(r for r in state["rules"] if r["content"] == ROOT_ONLY)
    assert legacy_rule["delivery_systems"] == []

    st = _owner_action(reg, space, action="create_rule", base_revision=state["revision"], content=CHILD_OK)
    plain = next(r for r in st["rules"] if r["content"] == CHILD_OK)
    assert plain["delivery_systems"] == []

    # Явная аудитория от владельца (у стаба пространства реестра систем нет —
    # проверка синтаксическая, конкретные ключи разрешены).
    st = _owner_action(
        reg, space, action="create_rule", base_revision=st["revision"],
        content=AGENT_CHILD, delivery_systems=[SYSTEM_MAIN, SYSTEM_MAIN],
    )
    opted = next(r for r in st["rules"] if r["content"] == AGENT_CHILD)
    assert opted["delivery_systems"] == [SYSTEM_MAIN]

    # Перезагрузка из хранилища сохраняет список; явный update владельца чистит его.
    again = reg.read_registry(space, "prj-1")
    assert next(r for r in again["rules"] if r["content"] == AGENT_CHILD)["delivery_systems"] == [SYSTEM_MAIN]
    st = _owner_action(
        reg, space, action="update_rule", base_revision=again["revision"],
        rule_id=opted["id"], delivery_systems=[],
    )
    assert next(r for r in st["rules"] if r["content"] == AGENT_CHILD)["delivery_systems"] == []

    # Агентское предложение о создании аудиторию не расширяет.
    proposed = reg.propose_rule(
        space, "prj-1", base_revision=st["revision"], operation="create_rule",
        content="AGENT-PROP-MARKER", author="agent:engineer", reason="r",
    )
    st = _owner_action(
        reg, space, action="accept", base_revision=st["revision"],
        proposal_id=proposed["proposals"][-1]["id"],
    )
    assert next(r for r in st["rules"] if r["content"] == "AGENT-PROP-MARKER")["delivery_systems"] == []

    # Агентское предложение об изменении аудиторию не меняет: владелецская
    # аудитория правила сохраняется как есть.
    st = _owner_action(
        reg, space, action="create_rule", base_revision=st["revision"],
        content="OWNED-AUDIENCE-MARKER", delivery_systems=[SYSTEM_MAIN],
    )
    owned = next(r for r in st["rules"] if r["content"] == "OWNED-AUDIENCE-MARKER")
    proposed2 = reg.propose_rule(
        space, "prj-1", base_revision=st["revision"], operation="update_rule",
        rule_id=owned["id"], content="AGENT-EDIT-MARKER",
        author="agent:engineer", reason="r",
    )
    st = _owner_action(
        reg, space, action="accept", base_revision=st["revision"],
        proposal_id=proposed2["proposals"][-1]["id"],
    )
    edited = next(r for r in st["rules"] if r["id"] == owned["id"])
    assert edited["content"] == "AGENT-EDIT-MARKER"
    assert edited["delivery_systems"] == [SYSTEM_MAIN]

    # Битые значения аудиторий отклоняются валидацией (allow-all запрещён).
    for bad in ("yes", SYSTEM_MAIN, ["*"], ["all"], [""], [123]):
        with pytest.raises(Exception):
            _owner_action(
                reg, space, action="create_rule", base_revision=st["revision"],
                content="BAD-AUDIENCE-MARKER", delivery_systems=bad,
            )


def test_registry_audience_known_systems_and_state_options(tmp_path):
    from types import SimpleNamespace

    from tests.test_project_instruction_runtime import _owner_action, _real_registry_space

    reg, space = _real_registry_space(tmp_path)
    space.registry = SimpleNamespace(
        systems=lambda: [
            {"key": SYSTEM_MAIN, "name": "Main"},
            {"key": SYSTEM_OTHER, "name": "Other"},
        ],
        keys=lambda: [SYSTEM_MAIN, SYSTEM_OTHER],
    )
    st = _owner_action(
        reg, space, action="create_rule", base_revision=0,
        content=CHILD_OK, delivery_systems=[SYSTEM_MAIN, SYSTEM_OTHER],
    )
    rule = next(r for r in st["rules"] if r["content"] == CHILD_OK)
    assert rule["delivery_systems"] == [SYSTEM_MAIN, SYSTEM_OTHER]
    # Состояние для редактора несёт опции систем пространства.
    assert st["systems"] == [
        {"key": SYSTEM_MAIN, "name": "Main"},
        {"key": SYSTEM_OTHER, "name": "Other"},
    ]
    assert reg.read_registry(space, "prj-1")["systems"] == st["systems"]
    # Неизвестный ключ системы владельческую аудиторию не строит.
    with pytest.raises(Exception):
        _owner_action(
            reg, space, action="create_rule", base_revision=st["revision"],
            content="UNKNOWN-SYSTEM-MARKER", delivery_systems=["sys-nope"],
        )


def test_api_audience_field_roundtrip(client, project):
    created = _post(client, project.id, action="create_rule", base_revision=0, content=CHILD_OK, delivery_systems=[SYSTEM_MAIN])
    assert created.status_code == 200, created.text
    rules = created.json()["rules"]
    assert next(r for r in rules if r["content"] == CHILD_OK)["delivery_systems"] == [SYSTEM_MAIN]
    assert isinstance(created.json()["systems"], list)

    created2 = _post(client, project.id, action="create_rule", base_revision=1, content=ROOT_ONLY)
    assert created2.status_code == 200, created2.text
    rules2 = created2.json()["rules"]
    assert next(r for r in rules2 if r["content"] == ROOT_ONLY)["delivery_systems"] == []

    # Wildcard API отклоняет; строка вместо списка не проходит схему.
    wild = _post(client, project.id, action="create_rule", base_revision=2, content=AGENT_CHILD, delivery_systems=["*"])
    assert wild.status_code == 400, wild.text
    bad = _post(client, project.id, action="create_rule", base_revision=2, content=AGENT_CHILD, delivery_systems=SYSTEM_MAIN)
    assert bad.status_code == 422, bad.text
