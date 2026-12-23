"""Tools the host runs before the model is asked are visible in the web trace, failures included."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.agent_factory import AgentFactory
from web_chat.observer import WebStreamObserver
from web_chat.trace import TraceRecorder

pytestmark = pytest.mark.asyncio


def make_factory(tool_results):
    factory = object.__new__(AgentFactory)
    factory.action_gate = None
    factory._stream_observer = None  # the factory's own observer must not be needed
    tools = []
    for name, result in tool_results.items():
        invoke = AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)
        tools.append(SimpleNamespace(name=name, on_invoke_tool=invoke))
    return factory, tools


def make_observer():
    recorder = TraceRecorder(lambda _: None)
    return recorder, WebStreamObserver(recorder, emit_token=lambda _: None)


def run_context(observer):
    return SimpleNamespace(stream_observer=observer)


async def test_auto_run_rows_show_success_and_failure_in_the_turn_observer():
    recorder, observer = make_observer()
    factory, tools = make_factory({
        "init_codegraph": "❌ CodeGraph is not available (exit 1): boom",
        "beads_init": "✅ Beads initialized.",
    })
    config = SimpleNamespace(auto_run_tools=[{"name": "init_codegraph"}, {"name": "beads_init"}])
    info, complete = await factory._execute_auto_run_tools("a", config, tools, ".", run_context(observer))
    rows = {row["tool"]: row for row in recorder.snapshot()}
    assert rows["init_codegraph"]["status"] == "error"
    assert "not available" in rows["init_codegraph"]["body"]
    assert rows["beads_init"]["status"] == "done"
    assert "Beads initialized" in info and complete


async def test_auto_run_exception_and_missing_tool_are_shown():
    recorder, observer = make_observer()
    factory, tools = make_factory({"beads_init": RuntimeError("no bd")})
    config = SimpleNamespace(auto_run_tools=[{"name": "beads_init"}, {"name": "ghost"}])
    await factory._execute_auto_run_tools("a", config, tools, ".", run_context(observer))
    rows = recorder.snapshot()
    assert [row["status"] for row in rows] == ["error", "error"]
    assert "RuntimeError: no bd" in rows[0]["body"]
    assert "ghost" in rows[1]["body"]


async def test_policy_block_of_auto_run_tool_is_an_error_row_and_counted():
    recorder, observer = make_observer()
    blocked = json.dumps({"status": "blocked", "rule": "run_stopped"})
    factory, tools = make_factory({"init_codegraph": blocked})
    config = SimpleNamespace(auto_run_tools=[{"name": "init_codegraph"}])
    info, complete = await factory._execute_auto_run_tools("a", config, tools, ".", run_context(observer))
    assert info == "" and not complete
    assert recorder.snapshot()[0]["status"] == "error"
    assert observer.policy_blocks == 1


async def test_init_tools_failures_reach_the_observer():
    recorder, observer = make_observer()
    factory, tools = make_factory({"beads_show": RuntimeError("down")})
    factory.config = SimpleNamespace(get_working_directory=lambda: ".")
    await factory._execute_init_tools(
        [{"name": "beads_show", "parameters": {}}, {"name": "nope"}], tools, run_context(observer)
    )
    assert [row["status"] for row in recorder.snapshot()] == ["error", "error"]


async def test_a_missing_first_init_tool_does_not_stop_the_rest():
    # It used to raise UnboundLocalError (agent_key) and drop every init tool.
    recorder, observer = make_observer()
    factory, tools = make_factory({"beads_list": "3 open issues"})
    factory.config = SimpleNamespace(get_working_directory=lambda: ".")
    info = await factory._execute_init_tools(
        [{"name": "beads_show", "parameters": {}}, {"name": "beads_list"}], tools, run_context(observer)
    )
    assert "3 open issues" in info
    assert [row["status"] for row in recorder.snapshot()] == ["error", "done"]


async def test_a_config_function_tool_the_agent_does_not_list_still_auto_runs():
    """A setup step the operator runs need not be offered to the model."""
    recorder, observer = make_observer()
    factory, tools = make_factory({})
    beads_init = SimpleNamespace(name="beads_init", on_invoke_tool=AsyncMock(return_value="✅ Beads initialized."))
    declared = {"beads_init": SimpleNamespace(type="function"), "helper": SimpleNamespace(type="agent")}

    def get_tool(name):
        if name not in declared:
            from utils.exceptions import ConfigError
            raise ConfigError(f"no tool {name}")
        return declared[name]

    factory.config = SimpleNamespace(get_tool=get_tool)
    factory._resolve_function_tools = lambda keys: [beads_init] if keys == ["beads_init"] else []
    config = SimpleNamespace(auto_run_tools=[{"name": "beads_init"}, {"name": "helper"}, {"name": "ghost"}])

    info, complete = await factory._execute_auto_run_tools("a", config, tools, ".", run_context(observer))

    assert "Beads initialized" in info and complete
    assert tools == []  # the agent's own tools are unchanged
    rows = {row["tool"]: row["status"] for row in recorder.snapshot()}
    assert rows == {"beads_init": "done", "helper": "error", "ghost": "error"}


# -- the two real paths of the one hook -----------------------------------


def startup_flags(recorder):
    return {row["tool"]: bool(row.get("startup")) for row in recorder.snapshot()}


async def test_a_configured_auto_run_tool_is_the_set_up_call():
    recorder, observer = make_observer()
    factory, tools = make_factory({"beads_init": "✅ Beads initialized."})
    config = SimpleNamespace(auto_run_tools=[{"name": "beads_init", "parameters": {}}])
    await factory._execute_auto_run_tools("a", config, tools, ".", run_context(observer))
    assert startup_flags(recorder) == {"beads_init": True}


async def test_init_tools_the_model_orchestrator_asked_for_are_not_set_up_calls():
    """The caller's own calls (Agent/orchestrate init_tools) keep the usual
    generation rules: no startup mark, no legacy set-up subtitle that the
    reload would read as one."""
    recorder, observer = make_observer()
    factory, tools = make_factory({"beads_show": "issue text"})
    factory.config = SimpleNamespace(get_working_directory=lambda: ".")
    recorder._generation[observer._parent_id] = "g7"
    await factory._execute_init_tools([{"name": "beads_show", "parameters": {"id": "bd-1"}}], tools, run_context(observer))
    row = recorder.snapshot()[0]
    assert row["tool"] == "beads_show" and row["status"] == "done"
    assert not row.get("startup")
    assert row.get("subtitle") != "set-up step"
    assert row.get("generation_id") == "g7"


class _SpyObserver:
    """Collects host call ids without drawing a trace."""

    def __init__(self):
        self.started = []
        self.finished = []

    def tool_call_started(self, agent_key, tool_name, params=None, *, startup=False, call_id=None):
        self.started.append((tool_name, call_id, startup))

    def tool_call_finished(self, agent_key, tool_name, output="", *, call_id=None):
        self.finished.append((tool_name, call_id))


async def test_two_parallel_init_tools_share_run_id_and_name_but_not_call_id():
    """Two executors with the same run_id, tool and bead shape get distinct ids."""
    import asyncio

    blocked_a = json.dumps(
        {"status": "blocked", "rule": "review_timeout", "next_step": "ask for A"}
    )
    blocked_b = json.dumps(
        {"status": "blocked", "rule": "review_timeout", "next_step": "ask for B"}
    )
    factory_a, tools_a = make_factory({"beads_update": blocked_a})
    factory_b, tools_b = make_factory({"beads_update": blocked_b})
    factory_a.config = SimpleNamespace(get_working_directory=lambda: ".")
    factory_b.config = SimpleNamespace(get_working_directory=lambda: ".")
    spy_a, spy_b = _SpyObserver(), _SpyObserver()
    # Same run id and same tool name: only the per-call identity separates them.
    ctx_a = SimpleNamespace(stream_observer=spy_a, run_id="run-same")
    ctx_b = SimpleNamespace(stream_observer=spy_b, run_id="run-same")

    info_a, info_b = await asyncio.gather(
        factory_a._execute_init_tools(
            [{"name": "beads_update", "parameters": {"id": "bead-a", "claim": True}}],
            tools_a, ctx_a,
        ),
        factory_b._execute_init_tools(
            [{"name": "beads_update", "parameters": {"id": "bead-b", "claim": True}}],
            tools_b, ctx_b,
        ),
    )

    (call_a,), (call_b,) = spy_a.started, spy_b.started
    assert call_a[1] != call_b[1] and call_a[1] and call_b[1]
    assert spy_a.finished == [("beads_update", call_a[1])]
    assert spy_b.finished == [("beads_update", call_b[1])]
    assert "review_timeout" in info_a.failure_report("init_tools")
    assert "review_timeout" in info_b.failure_report("init_tools")
