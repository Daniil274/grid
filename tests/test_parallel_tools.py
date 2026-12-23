"""parallel: an agent's own calls side by side, in lanes (core.parallel_lanes)."""

import asyncio
import io
import json
from types import SimpleNamespace

import pytest
import yaml
from agents import FunctionTool
from agents.tool import ToolOutputImage, ToolOutputText
from agents.tool_context import ToolContext
from agents.usage import Usage

from core.action_policy import ActionGate
from core.agent_factory import AgentFactory
from core.config import Config
from core.parallel_lanes import guard
from tools.parallel_tools import parallel_tool
from utils.tool_effects import DELEGATE, read, run, write


def _tool(name, effect, body, kind="function"):
    """A tool as the factory wraps it: the call runs as its lane allows."""

    async def invoke(ctx, args):
        return await guard(body, name, kind, effect, None, ActionGate._locator)(ctx, args)

    return FunctionTool(
        name=name,
        description=name,
        params_json_schema={"type": "object", "properties": {}},
        on_invoke_tool=invoke,
    )


def _context(tmp_path):
    factory = SimpleNamespace(
        config=SimpleNamespace(get_working_directory=lambda: str(tmp_path)), container_id=None
    )
    return ToolContext(
        context=SimpleNamespace(factory=factory, stream_observer=None),
        usage=Usage(),
        tool_name="parallel",
        tool_call_id="call-1",
        tool_arguments="",
    )


async def _parallel(tmp_path, tools, *calls, max_parallel=4):
    tool = parallel_tool(tools, max_parallel=max_parallel)
    payload = {
        "calls": [
            {"tool": name, "arguments": json.dumps(arguments), "write_paths": paths}
            for name, arguments, paths in calls
        ]
    }
    out = await asyncio.wait_for(tool.on_invoke_tool(_context(tmp_path), json.dumps(payload)), 5)
    return json.loads(out)


async def test_independent_calls_run_side_by_side_and_answer_in_call_order(tmp_path):
    started = {"a": asyncio.Event(), "b": asyncio.Event()}

    def waiting_for(other, answer):
        async def body(ctx, args):
            started[answer].set()
            # Finishes only once the other call is running too.
            await started[other].wait()
            return json.dumps({"answer": answer})

        return body

    out = await _parallel(
        tmp_path,
        [_tool("a", read(), waiting_for("b", "a")), _tool("b", read(), waiting_for("a", "b"))],
        ("a", {}, []),
        ("b", {}, []),
    )

    assert [result["output"] for result in out["results"]] == [{"answer": "a"}, {"answer": "b"}]
    assert out["wall_seconds"] <= out["sum_seconds"] + 0.1


async def test_a_calls_media_comes_back_as_media_beside_the_answer(tmp_path):
    image = ToolOutputImage(image_url="data:image/jpeg;base64,AAAA", detail="auto")

    async def body(ctx, args):
        return [ToolOutputText(text="📎 shot.jpg: image, image/jpeg, 8 KB, 8x8"), image]

    out = await asyncio.wait_for(
        parallel_tool([_tool("look", read(), body)]).on_invoke_tool(
            _context(tmp_path),
            json.dumps({"calls": [{"tool": "look", "arguments": "{}", "write_paths": []}]}),
        ),
        5,
    )

    # The SDK gets a list of parts: the batch's text first, the picture itself after it.
    assert isinstance(out, list) and isinstance(out[0], ToolOutputText)
    assert out[1] is image
    result = json.loads(out[0].text)["results"][0]
    assert result["tool"] == "look"
    assert result["output"] == "📎 shot.jpg: image, image/jpeg, 8 KB, 8x8"


async def test_file_read_of_a_jpg_through_parallel_keeps_the_image(tmp_path, monkeypatch):
    from PIL import Image

    from tools.file_tools import read_file

    monkeypatch.chdir(tmp_path)
    shot = tmp_path / "shot.jpg"
    with io.BytesIO() as out:
        Image.new("RGB", (8, 8), (20, 40, 60)).save(out, format="JPEG")
        shot.write_bytes(out.getvalue())

    out = await asyncio.wait_for(
        parallel_tool([read_file]).on_invoke_tool(
            _context(tmp_path),
            json.dumps(
                {
                    "calls": [
                        {
                            "tool": "read_file",
                            "arguments": json.dumps({"filepath": "shot.jpg"}),
                            "write_paths": [],
                        }
                    ]
                }
            ),
        ),
        10,
    )

    assert isinstance(out, list) and isinstance(out[1], ToolOutputImage)
    assert out[1].image_url.startswith("data:image/jpeg;base64,")
    assert "📎 shot.jpg: image, image/jpeg" in json.loads(out[0].text)["results"][0]["output"]


async def test_a_result_that_is_neither_json_nor_media_is_named_as_an_error(tmp_path):
    async def body(ctx, args):
        return object()

    out = await asyncio.wait_for(
        parallel_tool([_tool("odd", read(), body)]).on_invoke_tool(
            _context(tmp_path),
            json.dumps({"calls": [{"tool": "odd", "arguments": "{}", "write_paths": []}]}),
        ),
        5,
    )

    assert "Call 0 (odd): a result of type object is neither JSON data nor media" in out


async def test_calls_that_change_something_take_turns(tmp_path):
    active, peak = [0], [0]

    async def body(ctx, args):
        active[0] += 1
        peak[0] = max(peak[0], active[0])
        await asyncio.sleep(0.02)
        active[0] -= 1
        return "ok"

    shell = _tool("shell", run("command"), body)
    await _parallel(tmp_path, [shell], *[("shell", {"command": "make build"}, []) for _ in range(3)])
    assert peak[0] == 1

    peak[0] = 0
    await _parallel(tmp_path, [shell], *[("shell", {"command": "ls"}, []) for _ in range(3)])
    assert peak[0] == 3  # a read-only command changes nothing


async def test_a_file_write_must_stay_inside_its_calls_write_paths(tmp_path):
    written = []

    async def body(ctx, args):
        written.append(json.loads(args)["filepath"])
        return "written"

    edit = _tool("file_write", write("filepath"), body)
    out = await _parallel(
        tmp_path,
        [edit],
        ("file_write", {"filepath": "src/a.py"}, ["src"]),
        ("file_write", {"filepath": "docs/notes.md"}, ["tests"]),
        ("file_write", {"filepath": "README.md"}, []),
    )

    assert written == ["src/a.py"]
    assert "outside the paths this task may change (write_paths: tests)" in out["results"][1]["output"]
    assert "write_paths: none" in out["results"][2]["output"]


@pytest.mark.parametrize(
    "calls,expected",
    [
        ((("e", {}, ["src"]), ("e", {}, ["src/a.py"])), "both write"),
        ((("e", {}, ["../outside"]),), "is not in the workspace"),
        ((("missing", {}, []),), "'missing' is not one of your tools"),
        ((("parallel", {}, []),), "cannot run inside parallel"),
        ((("e", [1], []),), "must be a JSON object"),
    ],
)
async def test_a_wrong_batch_runs_nothing(tmp_path, calls, expected):
    ran = []

    async def body(ctx, args):
        ran.append(args)
        return "ran"

    out = await _parallel(tmp_path, [_tool("e", write("filepath"), body)], *calls)
    assert expected in out["error"] and "Nothing was run" in out["error"]
    assert out["available"] == ["e"]
    assert ran == []


async def test_a_delegated_agent_writes_in_its_lane_without_blocking_itself(tmp_path):
    async def write_body(ctx, args):
        return "written"

    edit = _tool("file_write", write("filepath"), write_body)

    async def agent_body(ctx, args):
        # The sub-agent's own write, in the lane its call inherited.
        return await edit.on_invoke_tool(ctx, json.dumps({"filepath": "src/x.py"}))

    out = await _parallel(
        tmp_path,
        [_tool("call_worker", None, agent_body, kind="agent"), _tool("delegate", DELEGATE, agent_body)],
        ("call_worker", {}, ["src/x.py"]),
        ("delegate", {}, ["src/y"]),
    )
    assert out["results"][0]["output"] == "written"
    assert "outside the paths" in out["results"][1]["output"]


def test_the_factory_binds_parallel_to_the_agents_own_tools(tmp_path):
    config = {
        "settings": {
            "default_agent": "coordinator",
            "working_directory": str(tmp_path / "work"),
            "logs_directory": str(tmp_path / "logs"),
            "mcp_enabled": False,
            "agent_logging": {"enabled": False},
        },
        "providers": {"p": {"name": "p", "base_url": "https://llm.test/v1", "api_key": "test"}},
        "models": {"m": {"name": "m", "provider": "p", "context_window": 100000}},
        "prompt_templates": {"base": "You help."},
        "tools": {
            "parallel": {"type": "function", "max_parallel": 2},
            "file_read": {"type": "function"},
            "grep_tool": {"type": "function"},
        },
        "agents": {
            "coordinator": {
                "name": "Coordinator",
                "model": "m",
                "tools": ["parallel", "file_read"],
                "base_prompt": "base",
            }
        },
    }
    (tmp_path / "work").mkdir()
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    factory = AgentFactory(Config(str(path)), tracing_level=None)

    async def tool_names():
        tools = await factory._get_agent_tools(factory.config.get_agent("coordinator"), "coordinator")
        bound = next(tool for tool in tools if tool.name == "parallel")
        # The batch names the tools it may call: the agent's own, nothing else.
        context = _context(tmp_path)
        context.context = SimpleNamespace(factory=factory, stream_observer=None)
        out = json.loads(
            await bound.on_invoke_tool(
                context, json.dumps({"calls": [{"tool": "grep_tool", "arguments": "{}", "write_paths": []}]})
            )
        )
        return [tool.name for tool in tools], out

    names, out = asyncio.run(tool_names())
    assert names.count("parallel") == 1 and "read_file" in names  # file_read's SDK name
    assert "'grep_tool' is not one of your tools" in out["error"]
    assert out["available"] == ["read_file"]


async def test_calls_inside_a_serialized_step_join_it_instead_of_queueing():
    """parallel runs as one step of the conversation's serial pipeline; the
    steps of its calls join that step's scope, so they do not wait in line."""
    from core.tracing.pipeline_registry import PipelineRegistry

    registry = PipelineRegistry()
    pipeline_id = await registry.register_pipeline("test", "ctx-parallel01")
    started = [asyncio.Event(), asyncio.Event()]

    async def inner(index):
        async def step():
            started[index].set()
            await started[1 - index].wait()
            return index

        return await registry.run_serialized_step(
            pipeline_id=pipeline_id, agent_name=f"tool:{index}", step_coro_factory=step
        )

    async def batch():
        return await asyncio.gather(inner(0), inner(1))

    result = await asyncio.wait_for(
        registry.run_serialized_step(pipeline_id=pipeline_id, agent_name="tool:parallel", step_coro_factory=batch),
        5,
    )
    assert result == [0, 1]


async def test_a_cancelled_batch_is_a_stop_not_an_error_of_the_batch(tmp_path):
    """The turn's Stop cancels the batch where it is; that is not a failure of
    the batch. The card must not read "CancelledError:" with no message - the
    turn records the stop itself, and a red error here would look like a crash.
    """
    started, release = asyncio.Event(), asyncio.Event()

    async def body(ctx, args):
        started.set()
        await release.wait()
        return "late"

    class View:
        def __init__(self):
            self.errors = []
            self.events = []

        def handle_event(self, event):
            self.events.append(event)

        def finish(self, *, error=None):
            self.errors.append(error)

    class Observer:
        def __init__(self):
            self.view = View()

        def nested(self, name, call_id=None, **_author):
            return self.view

    observer = Observer()
    factory = SimpleNamespace(
        config=SimpleNamespace(get_working_directory=lambda: str(tmp_path)), container_id=None
    )
    context = ToolContext(
        context=SimpleNamespace(factory=factory, stream_observer=observer),
        usage=Usage(),
        tool_name="parallel",
        tool_call_id="call-1",
        tool_arguments="",
    )
    tool = parallel_tool([_tool("slow", read(), body)])
    payload = json.dumps({"calls": [{"tool": "slow", "arguments": "{}", "write_paths": []}]})
    call = asyncio.ensure_future(tool.on_invoke_tool(context, payload))
    await asyncio.wait_for(started.wait(), 5)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    assert observer.view.errors == [None]


@pytest.mark.asyncio
async def test_a_cancellation_inside_grid_does_not_end_the_turn(tmp_path):
    """A call cancelled inside GRID is not the user's Stop (tools/parallel_tools.py).

    An MCP server that loses its connect, a task of the batch that ends under
    it: the cancellation arrives in the batch, and passed on it ended the whole
    turn - whose record can only call that the user's Stop, which nobody
    pressed. The model gets an error for the batch and goes on.
    """

    async def body(ctx, args):
        raise asyncio.CancelledError()

    tool = parallel_tool([_tool("vanishing", read(), body)])
    payload = json.dumps({"calls": [{"tool": "vanishing", "arguments": "{}", "write_paths": []}]})
    out = await tool.on_invoke_tool(_context(tmp_path), payload)
    answer = json.loads(out)

    assert "cancelled inside GRID" in answer["error"]
    assert answer["cancelled"].startswith("CancelledError")


def test_inner_parallel_call_gets_a_copy_of_the_run_context_with_the_batch_view():
    """A lane reports into the parallel block, not beside it, and does not
    mutate the caller's shared run context."""
    from tools.parallel_tools import _call_context

    batch_view = SimpleNamespace(handle_event=lambda _event: None)
    run_context = SimpleNamespace(
        run_id="run-1", stream_observer=None, metadata={"k": 1}
    )
    outer = ToolContext(
        context=run_context, usage=Usage(), tool_name="parallel",
        tool_call_id="parallel-1", tool_arguments="",
    )

    inner = _call_context(outer, "parallel-1:0", "orchestrate", "{}", batch_view)

    assert inner.context is not run_context
    assert inner.context.stream_observer is batch_view
    assert inner.context.run_id == "run-1"
    assert inner.context.metadata == {"k": 1}
    assert run_context.stream_observer is None
    assert inner.tool_call_id == "parallel-1:0"
    assert inner.tool_name == "orchestrate"
