"""Focused regressions for turn admission, retry, and one-time preparation."""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from agents import function_tool
from agents.exceptions import ModelBehaviorError

from tests.test_mcp_servers import _FakeServer, _servers_with
from tests.test_run_agent import factory, summarized, use  # noqa: F401 - fixture
from tests.test_preparation import auto_config, make_factory
from tests.test_parallel_tools import _context
from tools.parallel_tools import ParallelCall, run_parallel
from utils.exceptions import AgentError


async def test_cancelling_admission_does_not_start_or_journal_the_turn(factory):
    manager = factory.context_manager
    context_id = manager.start_new_context()
    loop = asyncio.get_running_loop()
    entered, exited = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    calls = []

    def admit(received_manager, received_context, config):
        try:
            calls.append((received_manager, received_context, config, manager.get_current_context_id()))
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=5)
            calls.append(manager.get_current_context_id())
        finally:
            loop.call_soon_threadsafe(exited.set)

    factory.create_agent = AsyncMock()
    with patch("core.factory.turns.admit_turn", admit):
        turn = asyncio.create_task(factory.run_agent("worker", "Go", context_id=context_id))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert calls == [(manager, context_id, factory.config, context_id)]
            other = manager.start_new_context()
            assert manager.get_current_context_id() == other
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(turn, timeout=2)
            assert not exited.is_set()
        finally:
            release.set()
            await asyncio.wait_for(exited.wait(), timeout=2)
    assert calls[-1] == context_id
    factory.create_agent.assert_not_awaited()
    assert not manager.conversation_view(context_id)["messages"]
    assert manager.get_metadata("pending_agent_run", context_id=context_id) is None


@pytest.mark.parametrize("first_failure", ["connection", "no_report"])
@pytest.mark.parametrize("save_output", [False, True])
async def test_retry_requires_a_saved_output_for_a_started_tool(factory, first_failure, save_output):
    create_agent = factory.create_agent

    @function_tool
    def click() -> str:
        """Click the button."""
        return "clicked"

    async def agent_with_tool(*args, **kwargs):
        agent = await create_agent(*args, **kwargs)
        agent.tools.append(click)
        return agent

    factory.create_agent = agent_with_tool
    inputs = []

    class Runner:
        async def run(self, agent, run_input, *, context, max_turns, session, run_config, hooks):
            inputs.append(run_input)
            if len(inputs) == 1:
                await session.add_items([{"role": "user", "content": str(run_input)}])
                await hooks.on_tool_start(SimpleNamespace(tool_call_id="c1"), agent, click)
                if save_output:
                    await session.add_items([
                        {"type": "function_call", "call_id": "c1", "name": "click", "arguments": "{}"},
                        {"type": "function_call_output", "call_id": "c1", "output": "clicked"},
                    ])
                if first_failure == "connection":
                    raise httpx.ConnectError("connection reset")
                return SimpleNamespace(final_output=None, new_items=[])
            return SimpleNamespace(final_output="Recovered.", new_items=[])

    with use(Runner()), patch("core.factory.turns.retry_backoff_seconds", return_value=0):
        answer = await factory.run_agent("worker", "Build the report")

    if save_output:
        assert len(inputs) == 2
        assert inputs[1].startswith("[Resuming an interrupted turn]")
        assert answer.startswith("Recovered.")
    else:
        assert inputs == ["Build the report"]
        assert "their results were not saved" in answer


async def test_dynamic_missing_report_does_not_replay_an_unsaved_tool(factory):
    agent = await factory.create_agent("worker")
    calls = []

    class Runner:
        def run_streamed(self, *, starting_agent, input, context, session, max_turns, run_config, hooks):
            calls.append(input)

            class Result:
                async def stream_events(self):
                    await hooks.on_tool_start(SimpleNamespace(tool_call_id="c1"), agent, None)
                    if False:
                        yield
                    raise ModelBehaviorError("Model did not produce a final response!")

            return Result()

    with use(Runner()), pytest.raises(AgentError, match="results were not saved"):
        await factory.run_agent_object(agent, "Build the report")

    assert calls == ["Build the report"]


async def test_concurrent_setup_resumes_only_unstarted_steps_after_cancellation():
    factory = make_factory()
    factory._initialized_agents = set()
    calls = []
    started, cleaned = asyncio.Event(), asyncio.Event()

    def tool(name):
        async def invoke(_ctx, _args):
            calls.append(name)
            if name == "interrupted":
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaned.set()
            if name == "remaining":
                assert cleaned.is_set()
            return name + " done"

        return SimpleNamespace(name=name, on_invoke_tool=invoke)

    names = ("first", "interrupted", "remaining", "per_message")
    config = auto_config(*({"name": name, "every_run": name == "per_message"} for name in names))
    agent = SimpleNamespace(tools=[tool(name) for name in names])

    async def prepare():
        ctx = SimpleNamespace(user_id="u1", stream_observer=None)
        return await factory._auto_run_preamble("worker", config, agent, ctx, user_message="Go")

    first = asyncio.create_task(prepare())
    await asyncio.wait_for(started.wait(), timeout=2)
    second = asyncio.create_task(prepare())
    await asyncio.sleep(0)
    assert calls == ["first", "interrupted"]
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, timeout=2)
    preamble = await asyncio.wait_for(second, timeout=2)
    assert "first done" in preamble and "remaining done" in preamble
    assert "interrupted done" not in preamble
    later = await prepare()
    assert "per_message done" in later and "remaining done" not in later
    assert calls == ["first", "interrupted", "remaining", "per_message", "per_message"]


async def test_compaction_failures_do_not_lock_another_agent_or_conversation(factory):
    first = factory.context_manager.start_new_context()
    second = factory.context_manager.start_new_context()
    for agent, context_id in [("worker", first), ("reviewer", first), ("worker", second)]:
        session = factory._get_agent_session(agent, context_id)
        await session.add_items([{"role": "user", "content": "x" * 400_000}])

    limit = factory.compact_config.auto.max_consecutive_failures
    compact = AsyncMock(side_effect=[RuntimeError("summary failed")] * limit + [summarized(), summarized()])
    with patch("core.factory.sessions.compact_conversation", compact), patch.object(
        factory.models, "compact_client_and_model", return_value=(object(), "m")
    ):
        for _ in range(limit + 1):
            assert await factory.compact_session("worker", first) is None
        assert compact.await_count == limit
        assert await factory.compact_session("worker", second)
        assert await factory.compact_session("reviewer", first)


async def test_in_turn_compaction_does_not_replace_an_unsaved_request(factory):
    from agents.run import CallModelData, ModelInputData

    context_id = factory.context_manager.start_new_context()
    session = factory._get_agent_session("worker", context_id)
    history = [{"role": "user", "content": "Old request"}]
    await session.add_items(history)
    request = history + [{"role": "user", "content": "New request " * 40_000}]
    run_config = factory._run_config("worker", session=session, context_id=context_id)
    compact = AsyncMock()
    with patch.object(factory, "compact_session", compact):
        sent = await run_config.call_model_input_filter(CallModelData(
            model_data=ModelInputData(input=request, instructions="Be brief."), agent=None, context=None,
        ))
    compact.assert_not_awaited()
    assert sent.input == request
    assert await session.get_items() == history


@pytest.mark.parametrize("second_stop", [False, True])
async def test_parallel_drains_active_sibling_and_never_runs_queued_call(tmp_path, second_stop):
    active, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    queued = AsyncMock()

    async def fail(_ctx, _args):
        await active.wait()
        raise asyncio.CancelledError()

    async def sibling(_ctx, _args):
        active.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    tools = {name: SimpleNamespace(on_invoke_tool=invoke) for name, invoke in
             [("fail", fail), ("active", sibling), ("queued", queued)]}
    calls = [ParallelCall(tool=name, arguments="{}", write_paths=[]) for name in tools]
    batch = asyncio.create_task(run_parallel(_context(tmp_path), calls, tools, max_parallel=2))
    try:
        await asyncio.wait_for(cleaning.wait(), timeout=2)
        if second_stop:
            batch.cancel("user Stop")
            await asyncio.sleep(0)
        assert not batch.done()
        queued.assert_not_awaited()
    finally:
        release.set()

    if second_stop:
        with pytest.raises(asyncio.CancelledError, match="user Stop"):
            await asyncio.wait_for(batch, timeout=2)
    else:
        answer = json.loads(await asyncio.wait_for(batch, timeout=2))
        assert [call["status"] for call in answer["calls"]] == ["unknown", "unknown", "not_started"]


async def test_second_mcp_cancellation_does_not_abort_owner_cleanup(tmp_path, monkeypatch):
    started, cleaning, release, cleaned = (asyncio.Event() for _ in range(4))

    async def connect():
        started.set()
        await asyncio.Event().wait()

    async def cleanup():
        cleaning.set()
        await release.wait()
        cleaned.set()

    server = _FakeServer(connect=connect)
    server.cleanup = cleanup
    servers = _servers_with(tmp_path, server, monkeypatch)
    request = asyncio.create_task(servers.get("fake"))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        request.cancel()
        await asyncio.wait_for(cleaning.wait(), timeout=2)
        request.cancel()
        await asyncio.sleep(0)
        assert not request.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, timeout=2)
    assert cleaned.is_set()
