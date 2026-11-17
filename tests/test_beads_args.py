"""The beads tools hand bd what the model wrote as values, never as options."""

import json
from types import SimpleNamespace

import pytest
from agents.tool_context import ToolContext

from tools import beads_tools


async def invoke(monkeypatch, tmp_path, tool, **arguments):
    """Run *tool* in *tmp_path*; the bd argument lists it asked for."""
    monkeypatch.chdir(tmp_path)
    _native(tmp_path)
    calls = []

    def bd(args, **kwargs):
        calls.append(args)
        # A create answers with the task it made, so no marker lookup follows.
        data = {"id": "p-9", "title": ""} if args[:1] == ["create"] else {}
        return {"success": True, "output": "{}", "error": "", "data": data, "exit_code": 0}

    monkeypatch.setattr(beads_tools, "_run_command", bd)
    context = ToolContext(
        context=SimpleNamespace(factory=None, container_id=None),
        tool_name=tool.name, tool_call_id="c1", tool_arguments="{}",
    )
    result = await tool.on_invoke_tool(context, json.dumps(arguments))
    return result, calls


async def test_a_title_that_looks_like_a_flag_stays_the_title(monkeypatch, tmp_path):
    _, [args] = await invoke(
        monkeypatch, tmp_path, beads_tools.beads_create, title="--db=/elsewhere", description="-x"
    )
    assert args[0] == "create" and args[-2:] == ["--", "--db=/elsewhere"]
    assert "--description=-x" in args and "--json" in args[:-2]
    # The marker rides the same command, before the "--" that ends the options.
    marker_at = args.index("--external-ref")
    assert args[marker_at + 1].startswith("grid-op:") and marker_at < len(args) - 2


async def test_update_and_close_carry_values_inside_their_flags(monkeypatch, tmp_path):
    _, [update] = await invoke(
        monkeypatch, tmp_path, beads_tools.beads_update, bead_id="p-1.2", title="-t", notes="--all"
    )
    # The operation marker is one more flag; every caller value stays a value.
    assert [a for a in update if not a.startswith("--set-metadata=")] == [
        "update", "p-1.2", "--json", "--title=-t", "--notes=--all",
    ]
    assert any(a.startswith("--set-metadata=grid_op=") for a in update)
    _, [close] = await invoke(monkeypatch, tmp_path, beads_tools.beads_close, bead_id="p-1", reason="--force")
    # The close reason carries the marker in the same bd transaction.
    assert close[:2] == ["close", "p-1"] and close[-1] == "--json"
    reason = [a for a in close if a.startswith("--reason=")]
    assert len(reason) == 1 and reason[0].startswith("--reason=--force [grid-op:")


async def test_reads_and_writes_ask_bd_for_the_task_itself(monkeypatch, tmp_path):
    # The web chat draws a task from its own fields (status, dependencies,
    # notes); bd's default answer for show/update/close is prose. Only the
    # JSON shapes reach the caller, so every one of them must ask for it.
    _, [show] = await invoke(monkeypatch, tmp_path, beads_tools.beads_show, bead_id="p-1")
    assert show == ["show", "p-1", "--json"]
    _, [update] = await invoke(monkeypatch, tmp_path, beads_tools.beads_update, bead_id="p-1", status="in_progress")
    assert "--json" in update
    _, [close] = await invoke(monkeypatch, tmp_path, beads_tools.beads_close, bead_id="p-1")
    assert "--json" in close


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (beads_tools.beads_show, {"bead_id": "--db=/x"}),
        (beads_tools.beads_update, {"bead_id": "-h", "status": "open"}),
        (beads_tools.beads_close, {"bead_id": "--force"}),
        (beads_tools.beads_dep, {"action": "add", "child_id": "p-1", "parent_id": "--db=/x"}),
    ],
)
async def test_an_id_that_would_read_as_a_flag_never_reaches_bd(monkeypatch, tmp_path, tool, arguments):
    result, calls = await invoke(monkeypatch, tmp_path, tool, **arguments)
    assert calls == [] and "not a bead id" in result


def _native(directory):
    """A tracker of the project's own: what every tool now expects to find."""
    from core.tracker import store

    store.open_for(directory).close()
