import json

import pytest
from unittest.mock import AsyncMock, Mock
from types import SimpleNamespace

from core.run_stream import RunOutcome
from tools.orchestrator_tools import ORCHESTRATOR_TOOLS


@pytest.mark.asyncio
async def test_orchestrate_requires_factory_in_context():
    ctx = Mock()
    ctx.context = None
    tool = ORCHESTRATOR_TOOLS["orchestrate"]
    out = await tool.on_invoke_tool(ctx, input='{"task": "do something"}')
    assert "no access to AgentFactory" in out


@pytest.mark.asyncio
async def test_orchestrate_happy_path_with_mocks():
    # Build a fake AgentFactory with the minimal surface used by the tool
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.side_effect = Exception("Not found")
    factory.resolve_model_key = Mock(return_value="gpt-4")

    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    # executor run -> returns a draft; reviewer -> approve; judges -> accept majority
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT-1"))

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123")

    tool = ORCHESTRATOR_TOOLS["orchestrate"]
    out = await tool.on_invoke_tool(ctx, input='{"task": "goal"}')
    assert "DRAFT-1" in out


@pytest.mark.asyncio
async def test_orchestrate_accepts_executor_tools_as_json_string():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.side_effect = Exception("Not found")
    factory.resolve_model_key = Mock(return_value="gpt-4")
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123")

    tool = ORCHESTRATOR_TOOLS["orchestrate"]
    out = await tool.on_invoke_tool(
        ctx,
        input='{"task": "goal", "executor_tools": ["filesystem","git","terminal"]}'
    )
    assert "DRAFT" in out


@pytest.mark.asyncio
async def test_orchestrate_runs_the_executor_on_the_tools_first_model():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.return_value = SimpleNamespace(
        models=["worker-model"]
    )
    factory.resolve_model_key = Mock(side_effect=lambda key: key or "coordinator-model")
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123")

    tool = ORCHESTRATOR_TOOLS["orchestrate"]
    out = await tool.on_invoke_tool(ctx, input='{"task": "goal"}')

    assert "DRAFT" in out
    factory.create_dynamic_agent.assert_awaited_once()
    assert factory.create_dynamic_agent.await_args.kwargs["model_key"] == "worker-model"


def test_orchestrate_does_not_let_the_caller_pick_the_model():
    schema = ORCHESTRATOR_TOOLS["orchestrate"].params_json_schema
    assert "model_key" not in schema["properties"]
    assert schema["additionalProperties"] is False


@pytest.mark.asyncio
async def test_orchestrate_ignores_a_model_key_from_the_caller():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.return_value = SimpleNamespace(
        models=["worker-model"]
    )
    factory.resolve_model_key = Mock(side_effect=lambda key: key or "coordinator-model")
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123")

    tool = ORCHESTRATOR_TOOLS["orchestrate"]
    out = await tool.on_invoke_tool(
        ctx,
        input='{"task": "goal", "model_key": "expensive-model"}',
    )

    factory.resolve_model_key.assert_called_once_with("worker-model")
    assert factory.create_dynamic_agent.await_args.kwargs["model_key"] == "worker-model"
    assert '"model_key": "worker-model"' in out


@pytest.mark.asyncio
async def test_a_context_id_from_the_model_never_moves_the_executor_into_another_conversation():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-99999999")
    factory.config = Mock()
    factory.config.get_tool.side_effect = Exception("Not found")
    factory.resolve_model_key = Mock(return_value="gpt-4")
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = SimpleNamespace(factory=factory, user_id="user-123", context_id="ctx-12345678", pipeline_id=None)

    tool = ORCHESTRATOR_TOOLS["orchestrate"]
    noisy_id = "Context ID: ctx-abcdef12 (reuse from previous step)"
    out = json.loads(await tool.on_invoke_tool(
        ctx,
        input=f'{{"task": "goal", "context_id": {json.dumps(noisy_id)}}}',
    ))

    # The executor works in the caller's conversation, which stays the caller's.
    assert factory.run_agent_object.await_args.kwargs["context_id"] == "ctx-12345678"
    assert ctx.context.context_id == "ctx-12345678"
    # ctx-abcdef12 names no executor of this conversation: a new one took the task.
    assert out["context_id"] != "ctx-abcdef12"
    assert "not an agent started in this conversation" in out["notes"][0]
    assert "continued" not in out


@pytest.mark.asyncio
async def test_orchestrate_ignores_invalid_context_id_and_reuses_active():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-11223344")
    factory.config = Mock()
    factory.config.get_tool.side_effect = Exception("Not found")
    factory.resolve_model_key = Mock(return_value="gpt-4")
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123", context_id=None)

    tool = ORCHESTRATOR_TOOLS["orchestrate"]
    out = json.loads(await tool.on_invoke_tool(
        ctx,
        input='{"task": "goal", "context_id": "reuse parent session"}',
    ))

    assert out["final"] == "DRAFT"
    assert out["context_id"].startswith("ctx-") and out["context_id"] != "ctx-11223344"
    run_kwargs = factory.run_agent_object.await_args.kwargs
    assert run_kwargs["context_id"] == "ctx-11223344"


def _resumable_factory(outcomes, summary=None):
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-0000aaaa")
    factory.config = Mock()
    factory.config.get_tool.return_value = SimpleNamespace(models=["worker-model"], tiers={"strong": ["big"]})
    factory.config.get_agent_timeout = Mock(return_value=900)
    factory.resolve_model_key = Mock(side_effect=lambda key: key)

    def make_agent(**kwargs):
        agent = Mock()
        agent.name = kwargs["name"]
        agent._grid_missing_tools = []
        agent._grid_model_key = None
        return agent

    factory.create_dynamic_agent = AsyncMock(side_effect=make_agent)
    factory.run_agent_object = AsyncMock(side_effect=list(outcomes))
    factory._get_agent_session = Mock(return_value="the executor's session")
    factory.summarize_session = AsyncMock(return_value=summary)
    return factory


async def _call(factory, chat="ctx-0000aaaa", **arguments):
    ctx = Mock()
    ctx.context = SimpleNamespace(factory=factory, user_id="u", context_id=chat, pipeline_id=None)
    return json.loads(await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(
        ctx, input=json.dumps({"task": "goal", **arguments})
    ))


@pytest.mark.asyncio
async def test_an_executor_that_ran_out_of_time_is_continued_by_its_context_id():
    factory = _resumable_factory(
        [RunOutcome("[Agent ran out of time; its report:] half done", "timeout"), RunOutcome("all done")],
        summary={"tokens_before": 90000, "tokens_after": 2500},
    )
    first = await _call(
        factory, agent_system_prompt="You research.", executor_tools=["web_search"], tier="strong",
        init_tools='[{"name": "beads_show", "parameters": {"bead_id": "x-1"}}]',
    )
    assert first["status"] == "timeout"
    handle = first["context_id"]
    assert f'context_id="{handle}"' in first["resume"]
    made = factory.create_dynamic_agent.await_args.kwargs

    second = await _call(factory, context_id=handle, task="Finish and report")

    again = factory.create_dynamic_agent.await_args.kwargs
    # The same agent: its name keys its session; role, tools, tier and init tools kept.
    assert again["name"] == made["name"] == f"executor-{handle[4:]}"
    assert (again["instructions"], again["tool_names"], again["model_key"]) == ("You research.", ["web_search"], "big")
    assert again["init_tools"] == [{"name": "beads_show", "parameters": {"bead_id": "x-1"}}]
    # Its long history was summarized before it went on.
    factory._get_agent_session.assert_called_with(made["name"], "ctx-0000aaaa")
    assert factory.summarize_session.await_args.kwargs["above_tokens"] == 50000
    run_input = factory.run_agent_object.await_args.args[1]
    assert run_input.startswith("[You are continuing your earlier work") and "summarized" in run_input
    assert run_input.endswith("Finish and report")
    assert second["continued"] is True
    assert second["context_id"] == handle
    assert second["summarized_history"] == {"tokens_before": 90000, "tokens_after": 2500}
    assert second["status"] == "completed" and "resume" not in second


@pytest.mark.asyncio
async def test_an_executor_is_continued_only_in_its_own_conversation():
    factory = _resumable_factory([RunOutcome("one", "timeout"), RunOutcome("two")])
    handle = (await _call(factory))["context_id"]
    other = await _call(factory, chat="ctx-0000bbbb", context_id=handle)
    assert other["context_id"] != handle
    assert "continued" not in other
    factory.summarize_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_orchestrate_executor_reports_into_the_callers_trace_under_its_task():
    from core.action_policy import ActionRunState
    from web_chat.observer import WebStreamObserver
    from web_chat.trace import TraceRecorder

    events = []
    recorder = TraceRecorder(events.append)
    caller = WebStreamObserver(recorder, emit_token=lambda _text: None)

    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.side_effect = Exception("Not found")
    factory.resolve_model_key = Mock(return_value="gpt-4")
    fake_agent = Mock()
    fake_agent.name = "executor-abc123"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = SimpleNamespace(
        factory=factory, user_id="user-1", context_id="ctx-12345678",
        pipeline_id=None, stream_observer=caller,
        action_state=ActionRunState(task="Study the current changes"), action_depth=0,
    )
    ctx.tool_call_id = "call-7"

    out = await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(ctx, input='{"task": "goal"}')

    assert "DRAFT" in out
    observer = factory.run_agent_object.await_args.kwargs["stream_observer"]
    (block,) = recorder.snapshot()
    assert block["kind"] == "agent"
    assert observer._parent_id == block["id"]
    assert block["status"] == "done"  # settled even before the caller sees the output

    # The executor acts under the user's task; the text the coordinator wrote
    # for it is its purpose, not its authority.
    kwargs = factory.run_agent_object.await_args.kwargs
    assert kwargs["action_state"].parent is ctx.context.action_state
    assert kwargs["action_state"].task == "Study the current changes"
    assert kwargs["action_state"].delegation == {"tool": "orchestrate", "request": "goal"}
    assert kwargs["action_depth"] == 1


@pytest.mark.asyncio
async def test_orchestrate_prepares_init_tools_inside_the_executor_block():
    """The executor block exists before preparation, and init_tools land in it."""
    from core.action_policy import ActionRunState
    from web_chat.observer import WebStreamObserver
    from web_chat.trace import TraceRecorder

    recorder = TraceRecorder(lambda _event: None)
    caller = WebStreamObserver(recorder, emit_token=lambda _text: None)
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.side_effect = Exception("Not found")
    factory.resolve_model_key = Mock(return_value="gpt-4")
    fake_agent = Mock()
    fake_agent.name = "executor-abc123"
    seen = {}

    async def prepare(*args, **kwargs):
        snapshot = recorder.snapshot()
        seen["kinds"] = [step["kind"] for step in snapshot]
        run_context = kwargs["run_context"]
        seen["child"] = run_context.stream_observer
        run_context.stream_observer.tool_call_started(
            "init_tools", "beads_update", {"id": "bead-a", "claim": True},
            call_id="init-a",
        )
        run_context.stream_observer.tool_call_finished(
            "init_tools", "beads_update", json.dumps({"ok": True}), call_id="init-a"
        )
        return fake_agent

    factory.create_dynamic_agent = AsyncMock(side_effect=prepare)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))
    ctx = Mock()
    ctx.context = SimpleNamespace(
        factory=factory, user_id="user-1", context_id="ctx-12345678",
        pipeline_id=None, stream_observer=caller,
        action_state=ActionRunState(task="Study the current changes"), action_depth=0,
    )
    ctx.tool_call_id = "call-7"

    out = await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(ctx, input='{"task": "goal"}')
    assert "DRAFT" in out
    # nested() ran before create_dynamic_agent: the block was already there
    assert seen["kinds"] == ["agent"]
    steps = recorder.snapshot()
    # Внутри блока появилась строка init_tool, поэтому ищем сам блок агента.
    block = next(step for step in steps if step["kind"] == "agent")
    assert seen["child"]._parent_id == block["id"]
    assert block["status"] == "done"


@pytest.mark.asyncio
async def test_orchestrate_failed_preparation_closes_the_block_with_the_rule():
    """PreparationFailed ends the nested block as an error and keeps the rule."""
    from core.action_policy import ActionRunState
    from core.factory.auto_run import PreparationFailed
    from core.factory.auto_run import PreparationResult
    from core.factory.preparation import Step, StepOutcome
    from web_chat.observer import WebStreamObserver
    from web_chat.trace import TraceRecorder

    recorder = TraceRecorder(lambda _event: None)
    caller = WebStreamObserver(recorder, emit_token=lambda _text: None)
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.side_effect = Exception("Not found")
    factory.resolve_model_key = Mock(return_value="gpt-4")

    async def fail(*args, **kwargs):
        raise PreparationFailed(
            PreparationResult(
                "",
                [
                    StepOutcome(
                        step=Step(index=0, name="Update bead", spec={}),
                        status="failed",
                        detail="action policy blocked it (rule: review_timeout)",
                    )
                ],
                phase="init_tools",
            ),
            "init_tools of agent executor-abc123",
        )

    factory.create_dynamic_agent = AsyncMock(side_effect=fail)
    factory.run_agent_object = AsyncMock()
    ctx = Mock()
    ctx.context = SimpleNamespace(
        factory=factory, user_id="user-1", context_id="ctx-12345678",
        pipeline_id=None, stream_observer=caller,
        action_state=ActionRunState(task="Study the current changes"), action_depth=0,
    )
    ctx.tool_call_id = "call-7"

    out = await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(ctx, input='{"task": "goal"}')
    assert "review_timeout" in out
    factory.run_agent_object.assert_not_awaited()
    (block,) = recorder.snapshot()
    assert block["kind"] == "agent"
    assert block["status"] == "error"
    assert "review_timeout" in str(block.get("body") or "")
    # Its init_tools are judged under the same state, not refused as taskless.
    created = factory.create_dynamic_agent.await_args.kwargs
    assert created["action_state"].parent is ctx.context.action_state


@pytest.mark.asyncio
async def test_orchestrate_reports_tools_the_executor_did_not_get():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.side_effect = Exception("Not found")
    factory.resolve_model_key = Mock(return_value="gpt-4")
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    fake_agent._grid_missing_tools = ["codegraf_explore"]
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123", run_control="stop-handle")

    tool = ORCHESTRATOR_TOOLS["orchestrate"]
    out = json.loads(
        await tool.on_invoke_tool(
            ctx,
            input='{"task": "goal", "executor_tools": ["file_read", "codegraf_explore"]}',
        )
    )

    assert out["executor_tools"] == ["file_read"]
    assert out["missing_tools"] == ["codegraf_explore"]
    assert "task" not in out
    # The executor acts for the same user and is reached by the user's Stop.
    kwargs = factory.run_agent_object.await_args.kwargs
    assert kwargs["user_id"] == "user-123"
    assert kwargs["run_control"] == "stop-handle"


@pytest.mark.asyncio
async def test_orchestrate_does_not_give_the_executor_the_callers_models():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.side_effect = Exception("Not found")
    factory.config.get_agent.return_value = Mock(model_keys=Mock(return_value=["gpt-6.1-sol", "glm-latest"]))
    factory.resolve_model_key = Mock(return_value="glm-flash")
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123", agent_id="coordinator")

    await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(ctx, input='{"task": "goal"}')

    assert factory.create_dynamic_agent.await_args.kwargs["fallback_model_keys"] == []


@pytest.mark.asyncio
async def test_orchestrate_falls_back_only_to_the_tools_other_models():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.return_value = SimpleNamespace(
        models=["worker-model", "spare-a", "spare-b"]
    )
    factory.resolve_model_key = Mock(side_effect=lambda key: key)
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123", agent_id="coordinator")

    await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(ctx, input='{"task": "goal"}')

    assert factory.create_dynamic_agent.await_args.kwargs["fallback_model_keys"] == ["spare-a", "spare-b"]


@pytest.mark.asyncio
async def test_orchestrate_reports_the_model_the_executor_runs_on():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.return_value = SimpleNamespace(
        models=["worker-model", "spare"]
    )
    factory.resolve_model_key = Mock(side_effect=lambda key: key)
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    # worker-model had no login, so the factory built the executor on the spare.
    fake_agent._grid_model_key = "spare"
    fake_agent._grid_missing_tools = []
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(return_value=RunOutcome("DRAFT"))

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123")

    out = json.loads(await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(ctx, input='{"task": "goal"}'))

    assert out["model_key"] == "spare"


@pytest.mark.asyncio
async def test_orchestrate_refuses_a_model_the_config_does_not_have():
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.return_value = SimpleNamespace(models=["worker-model", "typo-model"])

    def get_model(key):
        if key == "worker-model":
            return SimpleNamespace()
        raise Exception("unknown model")

    factory.config.get_model.side_effect = get_model
    factory.create_dynamic_agent = AsyncMock()

    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123")

    out = await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(ctx, input='{"task": "goal"}')

    assert "typo-model" in out
    factory.create_dynamic_agent.assert_not_awaited()


def test_tool_config_takes_the_orchestrate_models_as_a_list_or_one_key():
    from schemas.schemas import ToolConfig

    assert ToolConfig(type="function", models=["a", "b"]).models == ["a", "b"]
    assert ToolConfig(type="function", models="a").models == "a"
    assert ToolConfig(type="function").models is None


def _tiered_factory(**config):
    factory = Mock()
    factory.get_active_context_id = Mock(return_value="ctx-12345678")
    factory.config = Mock()
    factory.config.get_tool.return_value = SimpleNamespace(
        models=["worker-model"], tiers={"fast": ["cheap-a", "cheap-b"], "strong": ["big"]}
    )
    factory.config.get_agent_timeout = Mock(return_value=config.get("timeout", 900))
    factory.config.get_max_turns = Mock(return_value=config.get("turns", 300))
    factory.resolve_model_key = Mock(side_effect=lambda key: key)
    fake_agent = Mock()
    fake_agent.name = "fake_agent"
    fake_agent._grid_missing_tools = []
    fake_agent._grid_model_key = None
    factory.create_dynamic_agent = AsyncMock(return_value=fake_agent)
    factory.run_agent_object = AsyncMock(
        return_value=RunOutcome("DRAFT", None, model_calls=4, input_tokens=5000, output_tokens=300)
    )
    return factory


async def _orchestrate(factory, **arguments):
    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123")
    out = await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(
        ctx, input=json.dumps({"task": "goal", **arguments})
    )
    return out


@pytest.mark.asyncio
async def test_orchestrate_runs_the_executor_on_the_chosen_tiers_models():
    factory = _tiered_factory()
    out = json.loads(await _orchestrate(factory, tier="fast"))

    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert (kwargs["model_key"], kwargs["fallback_model_keys"]) == ("cheap-a", ["cheap-b"])
    assert out["tier"] == "fast"


@pytest.mark.asyncio
async def test_orchestrate_names_the_tiers_when_one_does_not_exist():
    factory = _tiered_factory()
    out = await _orchestrate(factory, tier="turbo")

    assert "unknown tier 'turbo'; this system's tiers: fast, strong" in out
    factory.create_dynamic_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_orchestrate_time_limit_stays_within_the_systems_least_and_most():
    factory = _tiered_factory(timeout=600, turns=50)
    await _orchestrate(factory, timeout_seconds=1200)
    assert factory.run_agent_object.await_args.kwargs["timeout"] == 600

    # Under the least (600 s by default): raised to it.
    await _orchestrate(factory, timeout_seconds=120)
    kwargs = factory.run_agent_object.await_args.kwargs
    assert kwargs["timeout"] == 600
    # Turns are the system's alone: the caller sets none.
    assert "max_turns" not in kwargs

    await _orchestrate(factory)
    assert factory.run_agent_object.await_args.kwargs["timeout"] is None  # the system's own

    tool = factory.config.get_tool.return_value
    tool.min_timeout_seconds, tool.max_timeout_seconds = 300, 3600
    await _orchestrate(factory, timeout_seconds=120)
    assert factory.run_agent_object.await_args.kwargs["timeout"] == 300
    await _orchestrate(factory, timeout_seconds=2400)
    assert factory.run_agent_object.await_args.kwargs["timeout"] == 2400
    await _orchestrate(factory, timeout_seconds=9000)
    assert factory.run_agent_object.await_args.kwargs["timeout"] == 3600


@pytest.mark.asyncio
async def test_the_callers_clock_stops_while_its_executor_works():
    import asyncio

    from core.deadlines import Deadline

    factory = _tiered_factory()

    async def slow_run(*args, **kwargs):
        await asyncio.sleep(0.3)
        return RunOutcome("DRAFT")

    factory.run_agent_object = AsyncMock(side_effect=slow_run)
    async with Deadline(0.1):  # the coordinator's own limit
        out = json.loads(await _orchestrate(factory))
    assert out["final"] == "DRAFT"


@pytest.mark.asyncio
async def test_orchestrate_reports_what_the_executor_took():
    factory = _tiered_factory()
    factory.run_agent_object.return_value = RunOutcome(
        "[Agent executor reached its turn limit]", "max_turns", 7, 9000, 400
    )
    out = json.loads(await _orchestrate(factory))

    assert out["status"] == "max_turns"
    assert (out["model_calls"], out["tokens"]) == (7, {"input": 9000, "output": 400})
    assert isinstance(out["seconds"], float)
    assert "cost_usd" not in out  # unmetered: nothing known about cost


@pytest.mark.asyncio
async def test_orchestrate_reports_the_cost_a_metered_client_saw():
    from core import model_access
    from core.pricing import Cost, TokenUsage

    factory = _tiered_factory()

    async def metered_run(*args, **kwargs):
        for paid, subscription in ((12_500, False), (2_500, True)):
            event = model_access.SpendEvent(
                "p", "m", TokenUsage(), Cost(paid, "computed"), "env", True, subscription
            )
            for tally in model_access._tallies.get():
                tally.add(event)
        return RunOutcome("DRAFT")

    factory.run_agent_object = AsyncMock(side_effect=metered_run)
    out = json.loads(await _orchestrate(factory))

    assert out["cost_usd"] == 0.015
    assert out["cost_note"].startswith("1 of 2 calls ran on a subscription")


@pytest.mark.asyncio
async def test_the_executor_is_not_told_any_budget():
    factory = _tiered_factory(timeout=600, turns=50)
    await _orchestrate(factory, timeout_seconds=120)
    instructions = factory.create_dynamic_agent.await_args.kwargs["instructions"] or ""
    assert "budget" not in instructions.lower() and "turn" not in instructions.lower()


@pytest.mark.asyncio
async def test_new_executor_without_role_starts_with_empty_instructions():
    # Новый orchestrate без agent_system_prompt — отсутствие роли не ошибка:
    # фабрика получает пустую строку, а не None (иначе склейка частей падает).
    factory = _tiered_factory()
    out = json.loads(await _orchestrate(factory))
    assert out["final"] == "DRAFT"
    assert factory.create_dynamic_agent.await_args.kwargs["instructions"] == ""


@pytest.mark.asyncio
async def test_a_chosen_model_runs_first_then_the_tiers_models():
    factory = _tiered_factory()
    factory.config.get_tool.return_value.model_choice = True
    await _orchestrate(factory, tier="fast", model="big")

    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert (kwargs["model_key"], kwargs["fallback_model_keys"]) == ("big", ["cheap-a", "cheap-b"])

    await _orchestrate(factory, model="cheap-b")
    kwargs = factory.create_dynamic_agent.await_args.kwargs
    assert (kwargs["model_key"], kwargs["fallback_model_keys"]) == ("cheap-b", ["worker-model"])


@pytest.mark.asyncio
async def test_a_model_is_chosen_only_where_and_among_what_the_system_offers():
    factory = _tiered_factory()
    out = await _orchestrate(factory, model="big")
    assert "offers no choice of model; pick a tier" in out
    factory.create_dynamic_agent.assert_not_awaited()

    factory.config.get_tool.return_value.model_choice = True
    out = await _orchestrate(factory, model="gpt-anything")
    assert "not one of this system's executor models: worker-model, cheap-a, cheap-b, big" in out
    factory.create_dynamic_agent.assert_not_awaited()


async def _orchestrate_ctx(factory, context_fields, **arguments):
    """Вызов с полями снимка хода (override/tool_overrides) на raw-контексте."""
    ctx = Mock()
    ctx.context = Mock(factory=factory, user_id="user-123", **context_fields)
    return await ORCHESTRATOR_TOOLS["orchestrate"].on_invoke_tool(
        ctx, input=json.dumps({"task": "goal", **arguments})
    )


def _created_model(factory):
    """(model_key, fallback, effort) последнего созданного исполнителя."""
    kwargs = factory.create_dynamic_agent.await_args.kwargs
    return (kwargs["model_key"], kwargs["fallback_model_keys"], kwargs.get("effort"))


@pytest.mark.asyncio
async def test_tier_override_applies_by_tier_default_key_and_flat_inheritance():
    from core.fallback_model import ModelOverride, TieredModelOverride

    factory = _tiered_factory()
    tiered = TieredModelOverride(
        flat=ModelOverride("big", "medium"),
        tiers={
            "fast": ModelOverride("cheap-b", "low"),
            "": ModelOverride("worker-model", "high"),  # вызов без tier — свой ключ
        },
    )
    fields = {"orchestrate_model_override": tiered}

    await _orchestrate_ctx(factory, fields, tier="fast")
    assert _created_model(factory) == ("cheap-b", [], "low")

    await _orchestrate_ctx(factory, fields)
    assert _created_model(factory) == ("worker-model", [], "high")

    # tier вне карты наследует legacy flat, как прежде.
    await _orchestrate_ctx(factory, fields, tier="strong")
    assert _created_model(factory) == ("big", [], "medium")


@pytest.mark.asyncio
async def test_tier_auto_entry_preserves_fallback_and_per_call_model():
    from core.fallback_model import ModelOverride, TieredModelOverride

    factory = _tiered_factory()
    factory.config.get_tool.return_value.model_choice = True
    # {} для fast — Auto: flat не действует, цепочка tier/model цела.
    tiered = TieredModelOverride(flat=ModelOverride("big"), tiers={"fast": None})
    await _orchestrate_ctx(
        factory, {"orchestrate_model_override": tiered}, tier="fast", model="big"
    )
    assert _created_model(factory) == ("big", ["cheap-a", "cheap-b"], None)


@pytest.mark.asyncio
async def test_raw_tiers_in_tool_snapshot_apply_and_auto_beats_flat():
    from core.fallback_model import ModelOverride

    factory = _tiered_factory()
    fields = {
        "orchestrate_model_override": ModelOverride("big"),
        "tool_overrides": {
            "orchestrate": {
                "tiers": {
                    "strong": {"model_key": "big", "effort": "xhigh"},
                    "fast": {},
                }
            }
        },
    }
    await _orchestrate_ctx(factory, fields, tier="strong")
    assert _created_model(factory) == ("big", [], "xhigh")

    # Сырой {} для fast отменяет и flat-override снимка: обычная цепочка tier.
    await _orchestrate_ctx(factory, fields, tier="fast")
    assert _created_model(factory) == ("cheap-a", ["cheap-b"], None)


@pytest.mark.asyncio
async def test_tier_override_reapplies_on_resume_by_the_stored_tier():
    from core.fallback_model import ModelOverride, TieredModelOverride

    factory = _tiered_factory()
    tiered = TieredModelOverride(
        flat=ModelOverride("big"),
        tiers={"fast": ModelOverride("cheap-b", "low")},
    )
    fields = {"orchestrate_model_override": tiered}
    first = json.loads(await _orchestrate_ctx(factory, fields, tier="fast"))
    assert _created_model(factory) == ("cheap-b", [], "low")

    # Продолжение без tier: эффективный tier унаследован из записи исполнителя.
    await _orchestrate_ctx(factory, fields, context_id=first["context_id"])
    assert _created_model(factory) == ("cheap-b", [], "low")


@pytest.mark.asyncio
async def test_nested_call_inherits_the_tiered_override_and_picks_its_tier():
    from core.fallback_model import ModelOverride, TieredModelOverride

    factory = _tiered_factory()
    tiered = TieredModelOverride(
        flat=ModelOverride("worker-model"),
        tiers={"fast": ModelOverride("cheap-a"), "strong": ModelOverride("big", "high")},
    )
    await _orchestrate_ctx(factory, {"orchestrate_model_override": tiered}, tier="fast")
    assert _created_model(factory) == ("cheap-a", [], None)

    run_kwargs = factory.run_agent_object.await_args.kwargs
    assert run_kwargs["orchestrate_model_override"] is tiered

    inner_fields = {
        "orchestrate_model_override": run_kwargs["orchestrate_model_override"],
        "tool_overrides": run_kwargs.get("tool_overrides") or {},
    }
    await _orchestrate_ctx(factory, inner_fields, tier="strong")
    assert _created_model(factory) == ("big", [], "high")


def test_the_caller_sees_the_executor_models_only_when_it_may_choose(tmp_path, monkeypatch):
    from core.config.config import Config

    monkeypatch.setenv("TEST_KEY", "k")
    config_path = tmp_path / "config.yaml"
    body = """
settings: {{default_agent: lead}}
providers:
  p: {{name: p, base_url: "https://example.com/v1", api_key_env: TEST_KEY}}
models:
  quick: {{name: quick-1, provider: p, description: "Quick and cheap", context_window: 128000}}
  deep: {{name: deep-1, provider: p, context_window: 400000, capabilities: [vision]}}
tools:
  orchestrate:
    type: function
    models: [quick]
    tiers: {{strong: [deep, quick]}}
    model_choice: {choice}
agents:
  lead: {{name: Lead, model: quick, custom_prompt: Lead., tools: [orchestrate]}}
"""
    config_path.write_text(body.format(choice="true"), encoding="utf-8")
    config = Config(str(config_path))
    sections = {section.key: section.content for section in config.build_agent_prompt_sections("lead")}
    assert sections["executor_models"].strip().splitlines()[1:] == [
        "- without tier or model: quick",
        "- tier strong: deep -> quick",
        "- `quick`: Quick and cheap · context 128k",
        "- `deep`: deep-1 · context 400k · vision",
    ]

    config_path.write_text(body.format(choice="false"), encoding="utf-8")
    sections = {section.key for section in Config(str(config_path)).build_agent_prompt_sections("lead")}
    assert "executor_models" not in sections


def _fresh_book():
    """The book of runs outside a conversation is process-wide: start it empty."""
    from tools.orchestrator_tools import _LOOSE_EXECUTORS

    _LOOSE_EXECUTORS.clear()


@pytest.mark.asyncio
async def test_a_completed_executor_is_offered_to_continue_for_related_work():
    _fresh_book()
    factory = _resumable_factory([RunOutcome("first report"), RunOutcome("second report")])
    first = await _call(factory, task="Read the retry docs and report the policy")
    # Nothing else was run here yet, and an executor is never offered to itself.
    assert first["status"] == "completed"
    assert "reusable" not in first

    second = await _call(factory, task="Now check the timeout defaults")

    assert [entry["context_id"] for entry in second["reusable"]] == [first["context_id"]]
    entry = second["reusable"][0]
    assert entry["task"] == "Read the retry docs and report the policy"
    assert entry["status"] == "completed"
    assert entry["alive"] is True
    assert "context_id" in second["reusable_note"]


@pytest.mark.asyncio
async def test_the_current_executor_is_not_listed_as_reusable():
    _fresh_book()
    factory = _resumable_factory([RunOutcome("one"), RunOutcome("two"), RunOutcome("three")])
    first = await _call(factory, task="first area")
    second = await _call(factory, task="second area")
    third = await _call(factory, task="third area")

    assert [entry["context_id"] for entry in third["reusable"]] == [
        second["context_id"], first["context_id"],
    ]
    assert third["context_id"] not in [entry["context_id"] for entry in third["reusable"]]


@pytest.mark.asyncio
async def test_the_book_keeps_a_short_label_of_what_an_executor_is_for():
    from tools.orchestrator_tools import _executor_book

    _fresh_book()
    factory = _resumable_factory([RunOutcome("done")])
    handle = (await _call(factory, task="  Investigate   the\nretry policy of the client "))["context_id"]

    record = _executor_book(factory, "ctx-0000aaaa")[handle]
    assert record["task"] == "Investigate the retry policy of the client"
    assert record["status"] == "completed"
    assert record["model_key"] == "worker-model"


@pytest.mark.asyncio
async def test_the_reusable_list_stays_short():
    from tools.orchestrator_tools import _REUSABLE_SHOWN

    _fresh_book()
    factory = _resumable_factory([RunOutcome(f"run {i}") for i in range(_REUSABLE_SHOWN + 3)])
    for i in range(_REUSABLE_SHOWN + 2):
        last = await _call(factory, task=f"area {i}")

    assert len(last["reusable"]) == _REUSABLE_SHOWN
    # Newest first: the executors run just before this one come first.
    assert last["reusable"][0]["task"] == f"area {_REUSABLE_SHOWN}"


def test_the_tool_tells_the_caller_to_continue_a_related_executor():
    description = ORCHESTRATOR_TOOLS["orchestrate"].description or ""
    assert "reusable" in description
    assert "same area" in description
    assert "parallel" in description
