"""The web chat's reasoning trace: recording, streaming, and legacy upgrades."""

import json
from types import SimpleNamespace

from agents import RawResponsesStreamEvent, RunItemStreamEvent

from web_chat.observer import WebStreamObserver
from web_chat.session import public_activity
from web_chat.observer import EventLog
from web_chat.trace import (
    StepKind,
    StepStatus,
    TraceRecorder,
    context_refs,
    normalize_steps,
    slim_step,
)


def raw(data_type: str, delta: str) -> RawResponsesStreamEvent:
    return RawResponsesStreamEvent(data=SimpleNamespace(type=data_type, delta=delta))


def tool_called(name: str, call_id: str, arguments: str) -> RunItemStreamEvent:
    item = SimpleNamespace(
        raw_item=SimpleNamespace(
            name=name, call_id=call_id, arguments=arguments, type="function_call"
        )
    )
    return RunItemStreamEvent(name="tool_called", item=item)


def tool_output(call_id: str, output: str) -> RunItemStreamEvent:
    item = SimpleNamespace(
        raw_item=SimpleNamespace(call_id=call_id, type="function_call_output"),
        output=output,
    )
    return RunItemStreamEvent(name="tool_output", item=item)


class Harness:
    """Collects everything an observer emits for one turn."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.tokens: list[str] = []
        #: Frames the observer sends beside the trace: a model switch, a ui card.
        self.frames: list[dict] = []
        self.recorder = TraceRecorder(self.events.append)
        self.observer = WebStreamObserver(
            self.recorder, emit_token=self.tokens.append, agent_label="Agent",
            emit_event=self.frames.append,
        )

    def feed(self, *events) -> None:
        for event in events:
            self.observer.handle_event(event)

    def steps(self) -> list[dict]:
        return self.recorder.snapshot()


def test_reasoning_never_leaks_into_the_answer():
    harness = Harness()
    harness.feed(
        raw("response.reasoning_text.delta", "I should "),
        raw("response.reasoning_text.delta", "read the config."),
        raw("response.output_text.delta", "Here is "),
        raw("response.output_text.delta", "the answer."),
    )

    assert harness.tokens == ["Here is ", "the answer."]
    reasoning = [
        step for step in harness.steps() if step["kind"] == StepKind.REASONING.value
    ]
    assert len(reasoning) == 1
    assert reasoning[0]["body"] == "I should read the config."
    # Visible output ends the thinking step rather than leaving it open forever.
    assert reasoning[0]["status"] == StepStatus.DONE.value


def test_reasoning_summary_deltas_are_treated_as_reasoning():
    harness = Harness()
    harness.feed(raw("response.reasoning_summary_text.delta", "Planning the edit."))

    assert harness.tokens == []
    assert [event["type"] for event in harness.events] == ["step", "reasoning"]


def test_empty_reasoning_step_is_retracted():
    harness = Harness()
    harness.feed(raw("response.reasoning_text.delta", "   "))
    harness.recorder.end_reasoning()

    # Whitespace-only thinking is not worth a row; the client is told to drop it.
    assert harness.steps() == []
    assert harness.events[-1]["type"] == "step_removed"


def test_nested_observers_keep_their_agent_hierarchy_in_the_public_activity():
    harness = Harness()
    child = harness.observer.nested("Agent A", "call-a")
    grandchild = child.nested("Agent B", "call-b")
    grandchild.record_commentary("B says")
    child.record_commentary("A says")

    activity = public_activity(harness.steps())

    contexts = {context["id"]: context for context in activity["contexts"]}
    agent_a, agent_b = (
        next(context for context in activity["contexts"] if context["label"] == label)
        for label in ("Agent A", "Agent B")
    )
    assert (contexts["root"]["total"], contexts["root"]["status"]) == (1, "running")
    assert (agent_a["parent_id"], agent_a["total"]) == ("root", 2)
    assert (agent_b["parent_id"], agent_b["total"]) == (agent_a["id"], 1)
    assert [entry["context_id"] for entry in activity["items"]] == [
        "root", agent_a["id"], agent_b["id"], agent_a["id"],
    ]


def test_tool_call_and_output_collapse_into_one_timed_step():
    harness = Harness()
    harness.feed(
        tool_called("read_file", "call-1", '{"path": "core/config.py"}'),
        tool_output("call-1", "file contents"),
    )

    steps = harness.steps()
    assert len(steps) == 1
    step = steps[0]
    assert step["title"] == "Read file"
    assert step["subtitle"] == "core/config.py"
    assert step["status"] == StepStatus.DONE.value
    assert step["body"] == "file contents"
    assert step["duration_ms"] is not None
    assert [ref["label"] for ref in step["refs"]] == ["config.py"]


def test_interleaved_tool_calls_match_their_own_output():
    harness = Harness()
    harness.feed(
        tool_called("search", "a", '{"query": "grid"}'),
        tool_called("read_file", "b", '{"path": "README.md"}'),
        tool_output("b", "readme"),
        tool_output("a", "results"),
    )

    bodies = {step["title"]: step["body"] for step in harness.steps()}
    assert bodies == {"search": "results", "Read file": "readme"}


def test_orphan_tool_output_still_appears():
    harness = Harness()
    harness.feed(tool_output("unknown", "result without a call"))

    steps = harness.steps()
    assert len(steps) == 1
    assert steps[0]["body"] == "result without a call"


def test_mcp_listing_reports_the_tools_it_found():
    harness = Harness()
    item = SimpleNamespace(
        raw_item=SimpleNamespace(
            server_label="codex",
            tools=[SimpleNamespace(name="run"), SimpleNamespace(name="edit")],
        )
    )
    harness.feed(RunItemStreamEvent(name="mcp_list_tools", item=item))

    step = harness.steps()[0]
    assert step["kind"] == StepKind.MCP.value
    assert step["subtitle"] == "2 tools available"
    assert step["body"] == "run\nedit"


def test_policy_decision_is_attached_to_action_without_extra_row():
    harness = Harness()
    harness.feed(tool_called("file_delete", "call-1", '{"path": "old.txt"}'))

    harness.observer.handle_policy_event(
        {
            "rule": "policy_check",
            "decision": "review",
            "mode": "enforce",
            "tool": "file_delete",
            "kind": "function",
            "source": "validator",
            "latency_ms": 0,
            "action": "review",
            "action_sha256": "a" * 64,
        }
    )

    step = harness.steps()[0]
    assert len(harness.steps()) == 1
    assert step["kind"] == StepKind.TOOL.value
    assert step["title"] == "file_delete"
    assert step["tone"] == "warning"
    assert step["policy"]["decision"] == "review"
    assert step["policy"]["label"] == "Policy: review"
    assert "file_delete" in step["policy"]["title"]
    assert "approval_id" not in step["policy"]


def test_a_call_held_for_the_user_carries_its_approval_and_is_replaced_by_the_answer():
    harness = Harness()
    harness.feed(tool_called("file_write", "call-1", '{"filepath": ".env"}'))
    held = {
        "rule": "policy_check",
        "decision": "review",
        "mode": "enforce",
        "tool": "file_write",
        "call_id": "call-1",
        "source": "filter",
        "filter": "balanced",
        "reasons": ["write: allow", "secret: .env"],
        "awaiting": True,
        "approval_id": "approval-1",
        "approvals": "user",
    }
    harness.observer.handle_policy_event(held)

    policy = harness.steps()[0]["policy"]
    assert policy["label"] == "Waiting for you"
    assert policy["approval_id"] == "approval-1" and policy["approvals"] == "user"
    assert "secret: .env" in policy["title"] and "filter: balanced" in policy["title"]
    assert harness.observer.policy_blocks == 0

    harness.observer.handle_policy_event(
        {**held, "decision": "deny", "source": "user", "awaiting": False, "approval_id": None}
    )
    policy = harness.steps()[0]["policy"]
    assert policy["label"] == "Declined by you"
    assert "approval_id" not in policy
    assert harness.observer.policy_blocks == 1


def test_policy_execution_audit_does_not_create_a_duplicate_step():
    harness = Harness()

    harness.observer.handle_policy_event(
        {"rule": "policy_check", "decision": "executed", "tool": "file_read"}
    )

    assert harness.steps() == []


def test_context_refs_only_trust_known_argument_names():
    refs = context_refs(
        '{"url": "https://www.example.com/a", "path": "src/app.py", "note": "ignored"}'
    )

    assert [(ref["kind"], ref["label"]) for ref in (ref.as_dict() for ref in refs)] == [
        ("url", "example.com"),
        ("file", "app.py"),
    ]


def test_context_refs_ignore_non_json_arguments():
    assert context_refs("just a string") == []
    assert context_refs(None) == []


def test_context_refs_pick_up_tracker_ids():
    refs = context_refs('{"bead_id": "workspace-xiy", "task_id": "bd-7"}')

    assert [(ref["kind"], ref["detail"]) for ref in (ref.as_dict() for ref in refs)] == [
        ("task", "workspace-xiy"),
        ("task", "bd-7"),
    ]


def test_legacy_traces_are_upgraded_to_steps():
    steps = normalize_steps(
        [
            {
                "kind": "tool_call",
                "title": "Running tool grep",
                "details": "args",
                "status": "running",
                "ts": 120,
            },
            {"kind": "thinking", "title": "Thinking", "details": "hmm"},
        ]
    )

    assert [step["kind"] for step in steps] == [
        StepKind.TOOL.value,
        StepKind.REASONING.value,
    ]
    assert steps[0]["at_ms"] == 120
    assert steps[0]["status"] == StepStatus.RUNNING.value
    assert steps[1]["body"] == "hmm"


def test_current_traces_pass_through_normalization_untouched():
    recorder = TraceRecorder(lambda event: None)
    recorder.note(StepKind.PREPARE, "Preparing the runtime")
    snapshot = recorder.snapshot()

    assert normalize_steps(snapshot) == snapshot


def test_tool_argument_deltas_never_reach_the_answer():
    """`response.function_call_arguments.delta` streams a call's JSON, not text.

    It carries a `delta` exactly like output text does, so a sink that takes
    whatever has a delta on it prints tool arguments into the reply.
    """
    harness = Harness()
    harness.feed(
        raw("response.output_text.delta", "Searching. "),
        raw("response.function_call_arguments.delta", '{"query": "elections'),
        raw("response.function_call_arguments.delta", '", "max_results": 5}'),
        raw("response.output_text.delta", "Here are the results."),
    )

    assert harness.tokens == ["Searching. ", "Here are the results."]


def test_other_non_text_deltas_are_ignored_too():
    harness = Harness()
    harness.feed(
        raw("response.audio.delta", "<binary>"),
        raw("response.code_interpreter_call.code.delta", "print(1)"),
        raw("response.refusal.delta", "I cannot help with that."),
    )

    assert harness.tokens == ["I cannot help with that."]


def test_unknown_provider_shapes_are_still_accepted():
    """A delta with no type is a provider the SDK did not normalize.

    Dropping those would silence that provider, so they stay on the text path.
    """
    harness = Harness()
    harness.observer.handle_event(
        RawResponsesStreamEvent(data=SimpleNamespace(delta="raw text"))
    )

    assert harness.tokens == ["raw text"]


def test_policy_decision_before_tool_called_waits_for_its_row():
    harness = Harness()

    harness.observer.handle_policy_event(
        {"rule": "policy_check", "decision": "allow", "tool": "bash_tool"}
    )
    harness.feed(tool_called("bash_tool", "call-1", '{"command": "ls"}'))
    harness.feed(tool_called("bash_tool", "call-2", '{"command": "pwd"}'))

    first, second = harness.steps()
    assert first["policy"]["decision"] == "allow"
    assert second["policy"] is None


def test_parallel_calls_each_get_their_own_policy_badge():
    harness = Harness()
    harness.feed(tool_called("bash_tool", "call-1", '{"command": "ls"}'))
    harness.feed(tool_called("bash_tool", "call-2", '{"command": "pwd"}'))

    for decision in ("allow", "review"):
        harness.observer.handle_policy_event(
            {"rule": "policy_check", "decision": decision, "tool": "bash_tool"}
        )

    assert [step["policy"]["decision"] for step in harness.steps()] == ["allow", "review"]


def test_parallel_verdicts_follow_their_call_id_not_arrival_order():
    harness = Harness()
    harness.observer.handle_policy_event(
        {"rule": "policy_check", "decision": "review", "tool": "bash_tool", "call_id": "call-2"}
    )
    harness.feed(tool_called("bash_tool", "call-1", '{"command": "ls"}'))
    harness.feed(tool_called("bash_tool", "call-2", '{"command": "rm x"}'))
    harness.observer.handle_policy_event(
        {"rule": "policy_check", "decision": "allow", "tool": "bash_tool", "call_id": "call-1"}
    )

    assert [step["policy"]["decision"] for step in harness.steps()] == ["allow", "review"]


def test_narration_before_an_action_moves_into_the_trace():
    harness = Harness()
    resets = []
    harness.observer._reset_answer = lambda: resets.append(True)
    harness.feed(
        raw("response.output_text.delta", "Delegating to a subagent."),
        tool_called("Agent", "call-1", '{"input": "analyze"}'),
        raw("response.output_text.delta", "Final answer."),
    )

    message, call = harness.steps()
    assert message["kind"] == StepKind.MESSAGE.value
    assert message["body"] == "Delegating to a subagent."
    assert call["title"] == "Delegate to agent"
    assert call["subtitle"] == "analyze"
    assert resets == [True]
    assert harness.tokens[-1] == "Final answer."


def test_subagent_work_lands_in_the_trace_but_not_in_the_answer():
    harness = Harness()
    harness.feed(tool_called("Agent", "call-1", '{"input": "analyze"}'))
    child = harness.observer.nested("general-purpose")
    child.handle_event(tool_called("bash_tool", "call-2", '{"command": "git diff"}'))
    child.handle_event(raw("response.output_text.delta", "sub-agent report"))
    harness.observer.handle_policy_event(
        {"rule": "policy_check", "decision": "allow", "tool": "bash_tool"}
    )

    parent, nested = harness.steps()
    assert nested["title"] == "Run command"
    assert nested["subtitle"] == "git diff"
    assert nested["parent_id"] == parent["id"]
    assert nested["policy"]["decision"] == "allow"
    assert parent["policy"] is None
    assert harness.tokens == []


def test_subagent_run_becomes_the_block_of_its_call():
    harness = Harness()
    harness.feed(tool_called("Agent", "call-1", '{"input": "analyze"}'))
    child = harness.observer.nested("general-purpose", call_id="call-1")
    child.handle_event(tool_called("bash_tool", "call-2", '{"command": "ls"}'))
    child.handle_event(tool_output("call-2", "files"))
    child.finish()
    harness.feed(tool_output("call-1", "sub-agent report"))

    block, nested = harness.steps()
    assert block["kind"] == StepKind.AGENT.value
    assert block["title"] == "general-purpose"
    assert block["tool"] == "Agent"  # the call keeps its name for scenario checks
    assert block["detail"]  # what the sub-agent was asked stays on its block
    assert block["body"] == "sub-agent report"
    assert block["status"] == StepStatus.DONE.value
    assert block["parent_id"] is None
    assert nested["parent_id"] == block["id"]


def test_subagent_block_opened_before_its_call_is_streamed_is_not_duplicated():
    harness = Harness()
    child = harness.observer.nested("general-purpose", call_id="call-1")
    harness.feed(tool_called("Agent", "call-1", '{"input": "analyze"}'))
    harness.observer.handle_policy_event(
        {"rule": "policy_check", "decision": "allow", "tool": "Agent", "call_id": "call-1"}
    )
    child.handle_event(tool_called("bash_tool", "call-2", '{"command": "ls"}'))
    harness.feed(tool_output("call-1", "report"))

    block, nested = harness.steps()
    assert block["kind"] == StepKind.AGENT.value
    assert '"analyze"' in block["detail"]
    assert block["policy"]["decision"] == "allow"
    assert block["body"] == "report"
    assert nested["parent_id"] == block["id"]


def test_subagent_with_mismatched_execution_id_adopts_its_streamed_call_row():
    # The stream showed the Agent call under one id; execution runs it under
    # another. The sub-agent must take over the streamed row as its block, not
    # open a second one beside a tool row that stays running forever.
    harness = Harness()
    harness.feed(tool_called("Agent", "streamed-1", '{"input": "analyze"}'))
    child = harness.observer.nested(
        "general-purpose", call_id="exec-1", tool_name="Agent"
    )
    child.handle_event(tool_called("bash_tool", "call-2", '{"command": "ls"}'))
    child.handle_event(tool_output("call-2", "files"))
    child.finish()
    harness.feed(tool_output("exec-1", "sub-agent report"))

    steps = harness.steps()
    agents = [step for step in steps if step["kind"] == StepKind.AGENT.value]
    assert len(agents) == 1
    block = agents[0]
    assert block["title"] == "general-purpose"
    assert block["tool"] == "Agent"  # the call keeps its name for scenario checks
    assert block["body"] == "sub-agent report"
    assert block["status"] == StepStatus.DONE.value
    assert block["parent_id"] is None
    nested = next(step for step in steps if step["kind"] == StepKind.TOOL.value)
    assert nested["parent_id"] == block["id"]
    assert [step for step in steps if step["status"] == StepStatus.RUNNING.value] == []


def test_parallel_block_with_mismatched_outer_id_adopts_its_streamed_row():
    # The parallel call itself was streamed under one id and executed under
    # another; its inner Agent call arrives under the synthetic batch id.
    harness = Harness()
    harness.feed(tool_called("parallel", "streamed-p", '{"calls": []}'))
    view = harness.observer.nested(
        "Parallel calls", call_id="exec-p", tool_name="parallel"
    )
    view.handle_event(tool_called("Agent", "exec-p:0", '{"input": "a"}'))
    child = view.nested("general-purpose", call_id="exec-p:0", tool_name="Agent")
    child.handle_event(tool_called("bash_tool", "call-9", '{"command": "ls"}'))
    child.handle_event(tool_output("call-9", "files"))
    child.finish()
    view.handle_event(tool_output("exec-p:0", "inner report"))
    harness.feed(tool_output("exec-p", "batch report"))

    steps = harness.steps()
    by_title = {step["title"]: step for step in steps if step["kind"] == StepKind.AGENT.value}
    assert set(by_title) == {"Parallel calls", "general-purpose"}
    parallel_block = by_title["Parallel calls"]
    assert parallel_block["body"] == "batch report"
    assert parallel_block["status"] == StepStatus.DONE.value
    assert by_title["general-purpose"]["parent_id"] == parallel_block["id"]
    assert [step for step in steps if step["status"] == StepStatus.RUNNING.value] == []


def test_mismatched_execution_id_adopts_nothing_when_the_tool_row_is_ambiguous():
    # Two Agent calls of one response are both still running: adopting either
    # row for a mismatched execution id could steal the other call's block.
    harness = Harness()
    harness.feed(
        tool_called("Agent", "streamed-a", '{"input": "a"}'),
        tool_called("Agent", "streamed-b", '{"input": "b"}'),
    )
    harness.observer.nested("general-purpose", call_id="exec-x", tool_name="Agent")

    steps = harness.steps()
    tools = [step for step in steps if step["kind"] == StepKind.TOOL.value]
    assert len(tools) == 2
    assert all(step["status"] == StepStatus.RUNNING.value for step in tools)
    agents = [step for step in steps if step["kind"] == StepKind.AGENT.value]
    assert len(agents) == 1 and agents[0]["parent_id"] is None


def test_parallel_subagents_think_in_their_own_steps():
    harness = Harness()
    harness.feed(
        tool_called("Agent", "call-a", '{"input": "a"}'),
        tool_called("Agent", "call-b", '{"input": "b"}'),
    )
    first = harness.observer.nested("alpha", call_id="call-a")
    second = harness.observer.nested("beta", call_id="call-b")
    first.handle_event(raw("response.reasoning_text.delta", "alpha thinks"))
    second.handle_event(raw("response.reasoning_text.delta", "beta thinks"))
    # One sub-agent acting must not cut the other one's thinking short.
    first.handle_event(tool_called("bash_tool", "call-c", '{"command": "ls"}'))
    second.handle_event(raw("response.reasoning_text.delta", " more"))
    harness.recorder.end_all_reasoning()

    blocks = {step["id"]: step["title"] for step in harness.steps() if step["kind"] == "agent"}
    thoughts = {
        blocks[step["parent_id"]]: step["body"]
        for step in harness.steps()
        if step["kind"] == StepKind.REASONING.value
    }
    assert thoughts == {"alpha": "alpha thinks", "beta": "beta thinks more"}


def test_nested_subagents_form_a_tree():
    harness = Harness()
    harness.feed(tool_called("Agent", "call-1", '{"input": "plan"}'))
    child = harness.observer.nested("planner", call_id="call-1")
    child.handle_event(tool_called("Agent", "call-2", '{"input": "code"}'))
    grandchild = child.nested("coder", call_id="call-2")
    grandchild.handle_event(tool_called("bash_tool", "call-3", '{"command": "ls"}'))

    outer, inner, leaf = harness.steps()
    assert (outer["kind"], inner["kind"]) == ("agent", "agent")
    assert inner["parent_id"] == outer["id"]
    assert leaf["parent_id"] == inner["id"]


def test_failed_subagent_run_does_not_spin_forever():
    harness = Harness()
    child = harness.observer.nested("general-purpose", call_id="call-1")
    child.handle_event(raw("response.reasoning_text.delta", "hmm"))
    child.finish(error="Max turns exceeded")

    block, thinking = harness.steps()
    assert block["status"] == StepStatus.ERROR.value
    assert block["body"] == "Max turns exceeded"
    assert thinking["status"] == StepStatus.DONE.value


def test_tool_steps_get_human_titles_and_argument_subtitles():
    harness = Harness()
    harness.feed(tool_called("search_files", "call-1", '{"pattern": "grid", "directory": "core"}'))
    harness.feed(tool_called("run_command", "call-2", '{"command": "pytest -q\\nmore"}'))
    harness.feed(tool_called("orchestrate", "call-3", '{"task": "Investigate the bug"}'))

    steps = harness.steps()
    assert [(s["title"], s["subtitle"]) for s in steps] == [
        ("Search files", "grid in core"),
        ("Run command", "pytest -q"),
        ("Delegate to agent", "Investigate the bug"),
    ]
    # The raw tool name (used for policy badges) is preserved on the wire.
    assert [s["tool"] for s in steps] == ["search_files", "run_command", "orchestrate"]
    # Full arguments stay available in the expandable detail.
    assert '"pattern": "grid"' in steps[0]["detail"]
    assert '"directory": "core"' in steps[0]["detail"]


def test_unknown_tool_keeps_raw_name_and_json_subtitle():
    harness = Harness()
    harness.feed(tool_called("mystery_tool", "call-1", '{"a": 1}'))
    step = harness.steps()[0]
    assert step["title"] == "mystery_tool"
    assert "a" in step["subtitle"]


def test_orphan_tool_output_uses_human_title():
    harness = Harness()
    harness.feed(tool_output("call-1", "ok"))
    # no matching call: a bare output carries no tool name, so it stays generic
    harness.feed(tool_called("read_file", "call-2", '{"filepath": "a.py"}'))
    harness.feed(tool_output("call-2", "contents"))

    steps = harness.steps()
    assert steps[0]["title"] == "tool"
    assert steps[-1]["title"] == "Read file"
    assert steps[-1]["subtitle"] == "a.py"


def test_malformed_arguments_fall_back_to_flat_json():
    harness = Harness()
    harness.feed(tool_called("read_file", "call-1", "not json"))
    step = harness.steps()[0]
    assert step["title"] == "Read file"
    # Formatter dropped the caption; the old summarize-based subtitle remains.
    assert step["subtitle"] == "not json"


def completed(input_tokens: int, output_tokens: int) -> RawResponsesStreamEvent:
    """A ``response.completed`` raw event carrying the model's usage report."""

    usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens)
    return RawResponsesStreamEvent(
        data=SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=usage))
    )


def test_usage_lands_on_the_thinking_step_of_its_own_response():
    harness = Harness()
    harness.feed(
        raw("response.reasoning_text.delta", "Let me check."),
        completed(120, 30),
    )

    reasoning = [
        step for step in harness.steps() if step["kind"] == StepKind.REASONING.value
    ]
    assert len(reasoning) == 1
    assert reasoning[0]["tokens_in"] == 120
    assert reasoning[0]["tokens_out"] == 30
    # The same totals roll up to the turn.
    assert harness.recorder.tokens_in == 120
    assert harness.recorder.tokens_out == 30


def test_usage_without_an_open_step_waits_for_the_next_one():
    harness = Harness()
    # A tool-calling model reports usage before its calls arrive, when no
    # reasoning step is open: the tokens wait for the tool step that follows.
    harness.feed(completed(10, 5), tool_called("read_file", "call-1", '{"path": "a.py"}'))

    step = harness.steps()[0]
    assert step["kind"] == StepKind.TOOL.value
    assert step["tokens_in"] == 10
    assert step["tokens_out"] == 5


def test_usage_accepts_prompt_and_completion_aliases():
    harness = Harness()
    usage = SimpleNamespace(prompt_tokens=7, completion_tokens=3)
    harness.recorder.record_usage(usage)

    assert harness.recorder.tokens_in == 7
    assert harness.recorder.tokens_out == 3


def test_last_input_is_the_newest_main_agent_prompt_not_the_turn_sum():
    harness = Harness()
    recorder = harness.recorder
    assert recorder.last_input_tokens == 0

    recorder.record_usage(SimpleNamespace(input_tokens=80, output_tokens=40))
    recorder.record_usage(SimpleNamespace(input_tokens=2100, output_tokens=20))

    # The turn sums every call; "the context now" is only the latest prompt,
    # because the earlier prompts are part of it, not added to it.
    assert recorder.tokens_in == 2180
    assert recorder.last_input_tokens == 2100


def test_a_subagent_call_does_not_replace_the_main_context_size():
    harness = Harness()
    recorder = harness.recorder
    recorder.record_usage(SimpleNamespace(input_tokens=1500, output_tokens=10))
    # A sub-agent runs in its own context: its prompt says nothing about the
    # size of the conversation the user is watching.
    recorder.record_usage(SimpleNamespace(input_tokens=99_999, output_tokens=10), parent_id="agent-1")

    assert recorder.tokens_in == 101_499
    assert recorder.last_input_tokens == 1500


def test_a_call_without_input_tokens_leaves_the_last_size_alone():
    harness = Harness()
    recorder = harness.recorder
    recorder.record_usage(SimpleNamespace(input_tokens=700, output_tokens=5))
    recorder.record_usage(SimpleNamespace(input_tokens=0, output_tokens=5))

    assert recorder.last_input_tokens == 700


def test_missing_usage_is_a_no_op():
    harness = Harness()
    harness.recorder.record_usage(None)
    harness.recorder.record_usage(SimpleNamespace())

    assert harness.recorder.tokens_in == 0
    assert harness.recorder.tokens_out == 0
    assert harness.recorder.last_input_tokens == 0
    assert harness.steps() == []


def test_usage_callback_fires_and_its_errors_never_break_accounting():
    seen: list[tuple[int, int]] = []
    recorder = TraceRecorder(lambda event: None, on_usage=lambda tin, tout: seen.append((tin, tout)))
    recorder.record_usage(SimpleNamespace(input_tokens=3, output_tokens=4))
    assert seen == [(3, 4)]

    def boom(tokens_in: int, tokens_out: int) -> None:
        raise RuntimeError("budget check blew up")

    recorder = TraceRecorder(lambda event: None, on_usage=boom)
    # A raising on_usage (e.g. a budget check) must not lose the count.
    recorder.record_usage(SimpleNamespace(input_tokens=1, output_tokens=2))
    assert recorder.tokens_in == 1
    assert recorder.tokens_out == 2


def test_a_compaction_shows_in_the_running_turn():
    harness = Harness()
    harness.observer.handle_compaction(9767, 808)
    [step] = harness.steps()
    assert step["kind"] == "compact" and step["status"] == "done"
    assert step["title"] == "Context compacted"
    assert step["subtitle"] == "~9.8k → ~808 tokens"


def test_left_out_tool_outputs_are_one_step_with_the_largest_count():
    harness = Harness()
    harness.observer.handle_outputs_cleared(2)
    harness.observer.handle_outputs_cleared(5)
    harness.observer.handle_outputs_cleared(3)
    [step] = harness.steps()
    assert step["kind"] == "compact" and step["title"] == "Context trimmed"
    assert step["subtitle"] == "5 old tool outputs left out of the request"


def call_started(name: str, call_id: str, item_id: str) -> RawResponsesStreamEvent:
    item = SimpleNamespace(type="function_call", id=item_id, call_id=call_id, name=name)
    return RawResponsesStreamEvent(data=SimpleNamespace(type="response.output_item.added", item=item))


def call_written(item_id: str, text: str) -> RawResponsesStreamEvent:
    return RawResponsesStreamEvent(
        data=SimpleNamespace(type="response.function_call_arguments.delta", item_id=item_id, delta=text)
    )


def test_a_call_shows_while_its_arguments_are_written_and_keeps_its_row():
    harness = Harness()
    harness.feed(call_started("file_write", "call-1", "fc_1"))
    (writing,) = harness.steps()
    assert writing["status"] == StepStatus.RUNNING.value
    assert writing["subtitle"] == "writing the call…"

    harness.feed(*[call_written("fc_1", "x" * 1000) for _ in range(5)])
    (writing,) = harness.steps()
    assert writing["subtitle"] == "writing the call: 4,000 characters so far"
    assert harness.tokens == []  # arguments never reach the answer

    harness.feed(
        tool_called("file_write", "call-1", '{"filepath": "report.md", "content": "..."}'),
        tool_output("call-1", "written"),
    )
    (step,) = harness.steps()
    assert step["id"] == writing["id"]
    assert step["status"] == StepStatus.DONE.value
    assert step["body"] == "written"


def test_narration_is_placed_before_the_call_in_real_stream_order():
    """Реальный порядок потока: текст, output_item.added вызова, completed, run item.

    Раньше narration сбрасывался только на run item tool_called — уже после
    открытия строки инструмента, и сообщение оказывалось позже него и по at_ms,
    и по порядку, деля с ним токены генерации. Теперь текст закрывается до
    открытия вызова, а run item не создаёт вторую строку.
    """
    harness = Harness()
    resets = []
    harness.observer._reset_answer = lambda: resets.append(True)
    harness.feed(
        created(),
        raw("response.output_text.delta", "Коммит 2 готов (68d2dd2). "),
        raw("response.output_text.delta", "Проверю дерево."),
        call_started("bash_tool", "call-1", "fc_1"),
        call_written("fc_1", '{"command": "git worktree list"}'),
        completed(56000, 372),
        tool_called("bash_tool", "call-1", '{"command": "git worktree list"}'),
    )

    message, call = harness.steps()
    assert message["kind"] == StepKind.MESSAGE.value
    assert message["body"] == "Коммит 2 готов (68d2dd2). Проверю дерево."
    assert call["kind"] == StepKind.TOOL.value
    assert message["at_ms"] <= call["at_ms"]
    # Обе строки — работа одного ответа: общий gid и одна shared-копия usage.
    assert message["generation_id"] == call["generation_id"] == "g1"
    assert message["usage_state"] == call["usage_state"] == "known"
    assert (message["tokens_in"], message["tokens_out"]) == (56000, 372)
    assert (call["tokens_in"], call["tokens_out"]) == (56000, 372)
    assert harness.recorder.tokens_in == 56000
    assert resets == [True]


def test_a_call_whose_writing_never_finished_does_not_spin_forever():
    harness = Harness()
    child = harness.observer.nested("Executor", call_id="call-0")
    child.handle_event(call_started("file_write", "call-1", "fc_1"))
    child.handle_event(call_written("fc_1", "x" * 10))
    child.finish(error="model 'm' generated more than its max_tokens")

    block, writing = harness.steps()
    assert block["status"] == StepStatus.ERROR.value
    assert writing["status"] == StepStatus.ERROR.value
    assert writing["parent_id"] == block["id"]


def test_a_subagent_call_written_first_becomes_its_block():
    harness = Harness()
    harness.feed(call_started("orchestrate", "call-1", "fc_1"), call_written("fc_1", '{"task": "a"}'))
    child = harness.observer.nested("Executor", call_id="call-1")
    harness.feed(tool_called("orchestrate", "call-1", '{"task": "a"}'))
    child.handle_event(tool_called("bash_tool", "call-2", '{"command": "ls"}'))
    child.finish()
    harness.feed(tool_output("call-1", "report"))

    block, nested = harness.steps()
    assert block["kind"] == StepKind.AGENT.value
    assert block["body"] == "report"
    assert nested["parent_id"] == block["id"]


def chat_call_started(name: str, call_id: str, index: int) -> RawResponsesStreamEvent:
    """A call over Chat Completions: every call of a response has the SDK's fake item id."""
    item = SimpleNamespace(type="function_call", id="__fake_id__", call_id=call_id, name=name)
    return RawResponsesStreamEvent(
        data=SimpleNamespace(type="response.output_item.added", item=item, output_index=index)
    )


def chat_call_written(index: int, text: str) -> RawResponsesStreamEvent:
    return RawResponsesStreamEvent(data=SimpleNamespace(
        type="response.function_call_arguments.delta", item_id="__fake_id__", output_index=index, delta=text,
    ))


def test_calls_written_together_keep_their_rows_and_their_order():
    """Four calls in one response (the screenshot): each becomes its own row, in
    the order they were written; none is left "writing" behind."""
    harness = Harness()
    harness.feed(raw("response.created", ""))
    calls = [("memory_recall", "c1"), ("glob_tool", "c2"), ("glob_tool", "c3"), ("beads_init", "c4")]
    for index, (name, call_id) in enumerate(calls):
        harness.feed(chat_call_started(name, call_id, index), chat_call_written(index, "x" * (10 + index)))
    rows = harness.steps()
    assert [row["subtitle"] for row in rows] == [f"writing the call: {10 + index} characters so far" for index in range(4)]

    # The response completes: its tokens belong to the calls it wrote.
    harness.feed(RawResponsesStreamEvent(data=SimpleNamespace(
        type="response.completed", response=SimpleNamespace(usage=SimpleNamespace(input_tokens=1200, output_tokens=150)),
    )))
    for name, call_id in calls:
        harness.feed(tool_called(name, call_id, '{"pattern": "*"}'))
    for _name, call_id in calls:
        harness.feed(tool_output(call_id, "ok"))

    after = harness.steps()
    assert [row["id"] for row in after] == [row["id"] for row in rows]
    assert all(row["status"] == StepStatus.DONE.value for row in after)
    assert not any("writing the call" in (row["subtitle"] or "") for row in after)
    assert [(row["tokens_in"], row["tokens_out"]) for row in after] == [(1200, 150)] * 4


def test_a_call_whose_id_changed_while_written_still_takes_its_row():
    harness = Harness()
    harness.feed(raw("response.created", ""))
    harness.feed(chat_call_started("glob_tool", "call_early_a", 0), chat_call_started("glob_tool", "call_early_b", 1))
    first, second = harness.steps()

    # The provider sent other ids by the time the calls were complete.
    harness.feed(tool_called("glob_tool", "call_final_a", '{"pattern": "*.py"}'),
                 tool_called("glob_tool", "call_final_b", '{"pattern": "*.md"}'))
    harness.feed(tool_output("call_final_a", "a"), tool_output("call_final_b", "b"))

    rows = harness.steps()
    assert [row["id"] for row in rows] == [first["id"], second["id"]]
    assert [row["body"] for row in rows] == ["a", "b"]


def test_the_observer_answers_its_live_plan_as_a_public_snapshot():
    """The map reads a running turn's plan through this, not private fields."""
    import json

    harness = Harness()
    assert harness.observer.plan_snapshot()["tasks"] == []

    harness.feed(
        tool_called("beads_plan", "c1", json.dumps(
            {"tasks": [{"key": "a", "title": "SECRET title", "description": "SECRET"}]}
        )),
        tool_output("c1", json.dumps({"ids": {"a": "grid-1"}})),
    )

    plan = harness.observer.plan_snapshot()
    assert [task["id"] for task in plan["tasks"]] == ["grid-1"]
    assert plan["tasks"][0]["turn"] is True
    assert plan["total"] == 1


def test_a_turn_reads_its_plan_through_a_public_snapshot():
    from web_chat.session import AgentTurn

    class Session:
        """What a turn asks of its session here: the manager and the context."""

        context_id = "c-1"

        def __init__(self, manager):
            self.manager = manager

    manager = SimpleNamespace(
        get_context_messages=lambda context_id, limit=40: {"messages": [
            {"role": "assistant", "metadata": {"trace": [{"kind": "plan", "plan": {"tasks": [
                {"id": "grid-1", "title": "One", "status": "open"},
            ]}}]}},
        ]}
    )
    turn = AgentTurn(Session(manager), "hi", system_key=None, agent_key=None)

    plan = turn.plan_snapshot()

    assert [task["id"] for task in plan["tasks"]] == ["grid-1"]
    # A continued plan starts as this turn's own: it touched nothing yet.
    assert plan["tasks"][0]["turn"] is False


def test_a_final_snapshot_freezes_the_interval_of_a_step_still_running():
    now = [0.0]
    recorder = TraceRecorder(lambda event: None, clock=lambda: now[0])
    done = recorder.open(StepKind.TOOL, "Read file")
    now[0] = 2.0
    recorder.close(done)
    running = recorder.open(StepKind.AGENT, "coder")
    now[0] = 5.0

    # A live snapshot is what the page replays: an open step has no interval yet.
    live = {step["id"]: step for step in recorder.snapshot()}
    assert live[running.id]["duration_ms"] is None

    stored = {step["id"]: step for step in recorder.snapshot(final=True)}
    assert stored[done.id]["duration_ms"] == 2000
    # Cut off mid-run: the interval is real, the status is not a success.
    assert stored[running.id]["status"] == StepStatus.RUNNING.value
    assert stored[running.id]["duration_ms"] == 3000


def test_a_final_snapshot_never_turns_a_failed_step_into_a_success():
    now = [0.0]
    recorder = TraceRecorder(lambda event: None, clock=lambda: now[0])
    failed = recorder.open(StepKind.TOOL, "bash_tool")
    now[0] = 1.0
    recorder.close(failed, status=StepStatus.ERROR)

    stored = recorder.snapshot(final=True)[0]
    assert stored["status"] == StepStatus.ERROR.value
    assert stored["duration_ms"] == 1000


def test_failed_models_before_the_answer_become_a_step():
    from core.fallback_model import ModelSelection, model_selection

    harness = Harness()
    selection = ModelSelection()
    selection.failed(
        "gpt-6.2-sol", "APIStatusError: Error code: 400 - model not on this route"
    )
    selection.selected("glm-5.3")

    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", "Answering."))

    failed = [
        step for step in harness.steps() if "failed before this answer" in step["title"]
    ]
    assert len(failed) == 1
    assert failed[0]["kind"] == StepKind.ERROR.value
    assert failed[0]["subtitle"] == "gpt-6.2-sol"
    assert "Error code: 400" in failed[0]["body"]

    # The step is noted once per switch, not again for every streamed event.
    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", " more"))
    assert len(
        [step for step in harness.steps() if "failed before this answer" in step["title"]]
    ) == 1


def test_a_turn_without_failed_models_shows_no_step():
    from core.fallback_model import ModelSelection, model_selection

    harness = Harness()
    selection = ModelSelection()
    selection.selected("glm-5.3")

    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", "Answering."))

    assert not [
        step for step in harness.steps() if "failed" in step["title"]
    ]


def test_the_model_that_answered_is_announced_and_a_switch_names_the_one_it_left():
    """The page's chip reads this frame: a label, and a switch marked as one.

    A request the first model cannot take (a picture it does not see, a route
    that fails) is served by the next one, so the reader must see which model
    actually read the picture, not guess it from the answer.
    """
    from core.fallback_model import ModelSelection, model_selection

    harness = Harness()
    selection = ModelSelection()
    selection.selected("glm-5.3")

    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", "A green square."))

    models = [frame for frame in harness.frames if frame["type"] == "model"]
    # The turn's first model is named once, with nothing before it.
    assert models == [{"type": "model", "key": "glm-5.3", "from": None}]

    # The same model keeps answering: no second frame, so the page's chip
    # does not blink on every streamed event.
    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", " Still."))
    assert len([frame for frame in harness.frames if frame["type"] == "model"]) == 1

    # The chain moves on: the frame says which model it left, so the chip can
    # mark the answer as a switch rather than a plain label.
    selection.failed("glm-5.3", "APIStatusError: Error code: 400 - no image support")
    selection.selected("gpt-6.2-sol")
    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", "It is a green square."))

    models = [frame for frame in harness.frames if frame["type"] == "model"]
    assert models[-1] == {"type": "model", "key": "gpt-6.2-sol", "from": "glm-5.3"}
    failed = [step for step in harness.steps() if "failed before this answer" in step["title"]]
    assert [step["subtitle"] for step in failed] == ["glm-5.3"]


def test_two_keys_of_one_model_fail_without_repeating_the_model_name():
    """A model reached by two keys fails twice with the same name. The summary
    names it once; the diagnostics keep each key and whether it needs a
    reconnect (credentials) or only time (cooldown)."""
    from core.fallback_model import ModelSelection, model_selection

    harness = Harness()
    selection = ModelSelection()
    selection.failed(
        "muse-spark",
        "AuthenticationError: Error code: 401 - Incorrect API key provided",
        label="primary-key",
        kind="credentials",
    )
    selection.failed(
        "muse-spark",
        "RateLimitError: Error code: 429 - rate limit reached",
        label="reserve-key",
        kind="cooldown",
    )
    selection.selected("muse-spark")

    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", "Answering."))

    failed = [step for step in harness.steps() if "failed before this answer" in step["title"]]
    assert len(failed) == 1
    step = failed[0]
    # Two attempts, one model: the summary says so and names it once.
    assert step["title"].startswith("2 attempts ")
    assert step["subtitle"] == "muse-spark"
    # Each key keeps its own verdict in the body.
    assert "[primary-key] (credentials)" in step["body"]
    assert "[reserve-key] (cooldown)" in step["body"]
    assert "401" in step["body"] and "429" in step["body"]


def test_a_failover_between_keys_of_the_same_model_is_shown_where_it_happens():
    """A model that answered, then failed on its key and answered on the reserve
    within the same turn is a notice of its own - not a model switch, and not a
    warning glued to whatever model answers next."""
    from core.fallback_model import ModelSelection, model_selection

    harness = Harness()
    selection = ModelSelection()
    selection.selected("muse-spark")

    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", "First answer."))

    # The model is not switched: only its key changes underneath.
    selection.failed(
        "muse-spark",
        "RateLimitError: Error code: 429 - rate limit reached",
        label="primary-key",
        kind="cooldown",
    )
    selection.selected("muse-spark")

    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", "Second answer."))

    notices = [
        step for step in harness.steps() if "answered on another key" in step["title"]
    ]
    assert len(notices) == 1
    assert notices[0]["subtitle"] == "muse-spark"
    assert "[primary-key] (cooldown)" in notices[0]["body"]
    # One model frame only: the page did not switch models.
    model_frames = [frame for frame in harness.frames if frame.get("type") == "model"]
    assert model_frames == [{"type": "model", "key": "muse-spark", "from": None}]


def test_identical_failed_attempts_are_counted_and_different_reasons_kept_apart():
    """The same refusal on every request of a turn is one line with ``×n``;
    another key's own reason keeps its own line."""
    from core.fallback_model import ModelSelection, model_selection

    harness = Harness()
    selection = ModelSelection()
    for _ in range(2):
        selection.failed(
            "muse-spark",
            "RateLimitError: Error code: 429 - rate limit reached",
            label="primary-key",
            kind="cooldown",
        )
    selection.failed(
        "muse-spark",
        "AuthenticationError: Error code: 401 - Incorrect API key provided",
        label="reserve-key",
        kind="credentials",
    )
    selection.selected("muse-spark")

    with model_selection(selection):
        harness.feed(raw("response.output_text.delta", "Answering."))

    failed = [step for step in harness.steps() if "failed before this answer" in step["title"]]
    assert len(failed) == 1
    step = failed[0]
    assert step["title"].startswith("3 attempts ")
    lines = step["body"].splitlines()
    assert len(lines) == 2
    assert lines[0].endswith("(×2)")
    assert "[primary-key] (cooldown)" in lines[0]
    assert "[reserve-key] (credentials)" in lines[1]
    assert "401" in lines[1]


def created() -> RawResponsesStreamEvent:
    """A ``response.created`` raw event: the one confirmed generation boundary."""
    return RawResponsesStreamEvent(data=SimpleNamespace(type="response.created"))


def test_two_generations_with_equal_usage_keep_separate_ids_and_counts():
    harness = Harness()
    harness.feed(created(), raw("response.reasoning_text.delta", "First."), completed(1200, 150))
    harness.feed(created(), raw("response.reasoning_text.delta", "Second."), completed(1200, 150))

    first, second = [step for step in harness.steps() if step["kind"] == StepKind.REASONING.value]
    assert first["generation_id"]
    assert second["generation_id"]
    assert first["generation_id"] != second["generation_id"]
    # Equal usage on two generations is two responses, not one answer counted twice.
    assert (first["tokens_in"], first["tokens_out"]) == (1200, 150)
    assert (second["tokens_in"], second["tokens_out"]) == (1200, 150)
    assert harness.recorder.tokens_in == 2400
    assert harness.recorder.tokens_out == 300


def test_parallel_calls_of_one_generation_share_its_id_and_take_its_usage_once_each():
    harness = Harness()
    harness.feed(created(), raw("response.reasoning_text.delta", "Writing the calls."))
    calls = [("glob_tool", "c1"), ("read_file", "c2")]
    for index, (name, call_id) in enumerate(calls):
        harness.feed(chat_call_started(name, call_id, index))
    harness.feed(completed(1200, 150))
    for name, call_id in calls:
        harness.feed(tool_called(name, call_id, '{"pattern": "*"}'))

    rows = [step for step in harness.steps() if step["kind"] == StepKind.TOOL.value]
    assert len(rows) == 2
    assert len({row["generation_id"] for row in rows}) == 1
    assert rows[0]["generation_id"]
    # One answer's usage is shown on each of its rows, never multiplied on one.
    assert [(row["tokens_in"], row["tokens_out"]) for row in rows] == [(1200, 150)] * 2
    assert harness.recorder.tokens_in == 1200


def test_a_step_opened_after_its_generations_usage_takes_it_once():
    recorder = TraceRecorder(lambda event: None)
    generation = recorder.start_generation()
    recorder.record_usage(
        SimpleNamespace(input_tokens=40, output_tokens=8), generation_id=generation
    )
    step = recorder.open(StepKind.TOOL, "Read file")
    assert step.generation_id == generation
    assert (step.tokens_in, step.tokens_out) == (40, 8)

    # Claiming a step that already took its generation's usage changes nothing.
    recorder.claim_usage(step)
    assert (step.tokens_in, step.tokens_out) == (40, 8)
    # Nor does reporting the same generation's usage again double the turn.
    recorder.record_usage(
        SimpleNamespace(input_tokens=40, output_tokens=8), generation_id=generation
    )
    assert (recorder.tokens_in, recorder.tokens_out) == (40, 8)
    # The id is part of the stored trace, not only the live frame.
    assert recorder.snapshot()[0]["generation_id"] == generation


def test_a_stream_without_a_confirmed_boundary_gets_a_synthetic_generation():
    harness = Harness()
    # No ``response.created``: the response still completes, and the recorder
    # mints it a synthetic legacy id. Its steps carry that id, so the client
    # deduplicates the shared copy instead of summing it per row.
    harness.feed(completed(10, 5), tool_called("read_file", "call-1", '{"path": "a.py"}'))

    [step] = harness.steps()
    assert step["generation_id"] and step["generation_id"].startswith("u")
    assert step["usage_state"] == "known"
    assert (step["tokens_in"], step["tokens_out"]) == (10, 5)


def test_a_response_that_never_confirmed_its_boundary_does_not_inherit_the_last_generation():
    harness = Harness()
    harness.feed(created(), raw("response.reasoning_text.delta", "One."), completed(10, 1))
    # A second response begins without ``response.created``: unknown, not the first.
    harness.feed(raw("response.reasoning_text.delta", "Two."), completed(20, 2))

    first, second = [step for step in harness.steps() if step["kind"] == StepKind.REASONING.value]
    assert first["generation_id"]
    # synthetic legacy id, and a different one: no inheritance across the boundary
    assert second["generation_id"] and second["generation_id"] != first["generation_id"]
    assert (first["tokens_in"], first["tokens_out"]) == (10, 1)
    assert (second["tokens_in"], second["tokens_out"]) == (20, 2)
    assert harness.recorder.tokens_in == 30


def test_a_subagents_answer_has_its_own_generation():
    harness = Harness()
    harness.feed(created(), raw("response.reasoning_text.delta", "Parent."))
    child = harness.observer.nested("Executor", call_id="call-1")
    child.handle_event(created())
    child.handle_event(raw("response.reasoning_text.delta", "Child."))
    child.handle_event(completed(10, 2))
    harness.feed(completed(100, 5))

    parent_step, child_step = [
        step for step in harness.steps() if step["kind"] == StepKind.REASONING.value
    ]
    assert parent_step["generation_id"]
    assert child_step["generation_id"]
    assert parent_step["generation_id"] != child_step["generation_id"]
    assert (parent_step["tokens_in"], parent_step["tokens_out"]) == (100, 5)
    assert (child_step["tokens_in"], child_step["tokens_out"]) == (10, 2)


def test_a_generation_without_usage_is_unknown_not_zero():
    # Провайдер ответил, но показаний не дал (usage=None): генерация существует
    # и обязана попасть в missing, а не молча стать нулём.
    recorder = TraceRecorder(lambda event: None)
    generation = recorder.start_generation()
    recorder.reasoning_delta("One.")
    recorder.record_usage(None, generation_id=generation)
    recorder.end_reasoning()

    [step] = recorder.snapshot()
    assert step["generation_id"] == generation
    assert step["usage_state"] == "unknown"
    assert (step["tokens_in"], step["tokens_out"]) == (0, 0)
    assert recorder.tokens_missing == 1
    assert recorder.generations_known == 0
    assert (recorder.tokens_in, recorder.tokens_out) == (0, 0)


def test_a_reported_zero_usage_is_known_not_unknown():
    # Usage пришёл и честно нулевой: known-zero закрывает генерацию,
    # в missing она не попадает, и строка это показывает состоянием.
    recorder = TraceRecorder(lambda event: None)
    generation = recorder.start_generation()
    recorder.reasoning_delta("One.")
    recorder.record_usage(
        SimpleNamespace(input_tokens=0, output_tokens=0), generation_id=generation
    )
    recorder.end_reasoning()

    [step] = recorder.snapshot()
    assert step["usage_state"] == "known"
    assert recorder.tokens_missing == 0
    assert recorder.generations_known == 1


def test_cached_and_reasoning_parts_are_recorded_when_reported():
    # Части usage (кэш промпта, reasoning-вывод) хранятся рядом с итогами
    # генерации на тех же строках, что и сами итоги.
    recorder = TraceRecorder(lambda event: None)
    generation = recorder.start_generation()
    recorder.reasoning_delta("One.")
    recorder.record_usage(
        {
            "input_tokens": 100,
            "output_tokens": 40,
            "input_tokens_details": {"cached_tokens": 30},
            "output_tokens_details": {"reasoning_tokens": 12},
        },
        generation_id=generation,
    )
    recorder.end_reasoning()

    [step] = recorder.snapshot()
    assert (step["tokens_in"], step["tokens_out"]) == (100, 40)
    assert (step["cached_in"], step["reasoning_out"]) == (30, 12)


def test_a_container_subtree_sums_distinct_child_generations():
    # Rollup agent-контейнера: своя породившая генерация + distinct генерации
    # потомков один раз каждая; unknown-ребёнок уходит в subtree_missing.
    recorder = TraceRecorder(lambda event: None)
    parent_generation = recorder.start_generation()
    agent = recorder.open(StepKind.AGENT, "Executor")
    recorder.record_usage(
        SimpleNamespace(input_tokens=100, output_tokens=10), generation_id=parent_generation
    )
    recorder.claim_usage(agent)

    child_generation = recorder.start_generation(parent_id=agent.id)
    child = recorder.open(StepKind.REASONING, "Child thinks", parent_id=agent.id)
    recorder.record_usage(
        SimpleNamespace(input_tokens=40, output_tokens=9),
        generation_id=child_generation,
        parent_id=agent.id,
    )
    recorder.close(child)

    grandchild_generation = recorder.start_generation(parent_id=agent.id)
    grandchild = recorder.open(StepKind.REASONING, "Silent child", parent_id=agent.id)
    recorder.record_usage(None, generation_id=grandchild_generation, parent_id=agent.id)
    recorder.close(grandchild)
    recorder.close(agent)

    [record] = [step for step in recorder.snapshot() if step["id"] == agent.id]
    assert (record["tokens_in"], record["tokens_out"]) == (100, 10)  # своя строка — только породившая
    assert (record["subtree_tokens_in"], record["subtree_tokens_out"]) == (140, 19)
    assert record["subtree_missing"] == 1
    # Итог хода — та же сумма по всем генерациям, без повторов shared-копий.
    assert (recorder.tokens_in, recorder.tokens_out) == (140, 19)


def test_the_final_generation_is_the_main_agents_last_one():
    # Финальная реплика показывает счётчик именно последней генерации главного
    # агента: дочерняя генерация его не перезаписывает, а итог хода — другое число.
    recorder = TraceRecorder(lambda event: None)
    first = recorder.start_generation()
    recorder.record_usage(SimpleNamespace(input_tokens=100, output_tokens=10), generation_id=first)

    child = recorder.start_generation(parent_id="block")
    recorder.record_usage(
        SimpleNamespace(input_tokens=999, output_tokens=999), generation_id=child, parent_id="block"
    )
    assert recorder.final_generation_usage == {
        "tokens_in": 100, "tokens_out": 10, "usage_state": "known",
    }

    second = recorder.start_generation()
    recorder.record_usage(SimpleNamespace(input_tokens=120, output_tokens=15), generation_id=second)
    assert recorder.final_generation_usage == {
        "tokens_in": 120, "tokens_out": 15, "usage_state": "known",
    }
    assert (recorder.tokens_in, recorder.tokens_out) == (1219, 1024)  # итог хода — сумма всех


def test_the_final_generation_without_usage_is_unknown_and_absent_is_none():
    recorder = TraceRecorder(lambda event: None)
    assert recorder.final_generation_usage is None

    generation = recorder.start_generation()
    recorder.record_usage(None, generation_id=generation)
    assert recorder.final_generation_usage == {
        "tokens_in": 0, "tokens_out": 0, "usage_state": "unknown",
    }


def test_a_step_without_a_model_call_is_none_not_unknown():
    # Prepare/host-строка без генерации: usage неприменим (none), не unknown —
    # иначе заголовок помечал бы частичным итог, где модель просто не звалась.
    recorder = TraceRecorder(lambda event: None)
    step = recorder.open(StepKind.PREPARE, "Checking the workspace")
    assert step.usage_state == "none"
    assert recorder.tokens_missing == 0


def test_a_stored_trace_without_generations_still_reads():
    steps = normalize_steps(
        [{"id": "s1", "kind": "tool", "title": "Read file", "at_ms": 0, "tokens_in": 4}]
    )
    assert steps[0]["title"] == "Read file"
    assert "generation_id" not in steps[0]


def test_the_slim_wire_and_stored_copy_keep_a_steps_generation():
    step = {
        "id": "s1", "kind": "tool", "title": "Read", "at_ms": 0,
        "generation_id": "g2", "body": "x" * 5000,
    }
    light = slim_step(step)
    assert light["generation_id"] == "g2"
    assert light["lazy"] is True and "body" not in light


# -- the host's own calls (start-up) ---------------------------------------


def test_a_host_call_is_marked_startup_and_joins_no_generation_or_usage():
    harness = Harness()
    harness.feed(created(), completed(1200, 150))
    harness.observer.tool_call_started("agent", "auto_run", {"tool": "ls"}, startup=True)
    harness.observer.tool_call_finished("agent", "auto_run", "ok")
    # A pending usage the next step under this parent would have claimed.
    harness.recorder.record_usage({"input_tokens": 7, "output_tokens": 1})
    harness.observer.tool_call_started("agent", "init", {"path": "."})
    harness.observer.tool_call_finished("agent", "init", "ready")

    auto_run, init = (slim_step(step) for step in harness.steps())
    assert auto_run["tool"] == "auto_run" and init["tool"] == "init"
    assert auto_run["startup"] is True and auto_run["generation_id"] is None
    # Not the model's work: none of the model's usage, neither the
    # generation's nor the pending bucket's.
    assert (auto_run["tokens_in"], auto_run["tokens_out"]) == (0, 0)
    # The caller's init_tools are an ordinary call: no mark, no legacy
    # set-up subtitle, and it takes the pending usage like any other step.
    assert init.get("startup") is not True and init["subtitle"] != "set-up step"
    assert (init["tokens_in"], init["tokens_out"]) == (7, 1)
    # The wire and the reload keep the mark where it was put.
    wire = normalize_steps([slim_step(auto_run), slim_step(init)])
    assert wire[0]["startup"] is True and wire[1].get("startup") is not True


def test_a_step_opened_with_startup_keeps_the_mark_on_the_wire():
    recorder = TraceRecorder(lambda event: None)
    step = recorder.open(StepKind.TOOL, "Warm", startup=True, tool="warm")
    assert slim_step(step.as_dict())["startup"] is True


def test_an_old_stored_set_up_step_is_read_by_its_explicit_subtitle():
    steps = normalize_steps([
        {"id": "s1", "kind": "tool", "title": "Warm agent", "at_ms": 0,
         "subtitle": "set-up step", "generation_id": "g1"},
        {"id": "s2", "kind": "tool", "title": "Read file", "at_ms": 5,
         "subtitle": "config.yaml", "generation_id": "g1"},
        {"id": "s3", "kind": "message", "title": "Note", "at_ms": 5,
         "subtitle": "set-up step"},
    ])
    assert steps[0]["startup"] is True and steps[0]["generation_id"] is None
    assert "startup" not in steps[1] and steps[1]["generation_id"] == "g1"
    # Only a tool row with exactly that subtitle: not a model's call that
    # happens to say something similar, nor another kind of step.
    assert "startup" not in steps[2]


def _init_row(h, bead):
    """The init_tool row whose INPUT names *bead*."""
    for step in h.steps():
        if step.get("tool") == "beads_update" and bead in str(step.get("detail") or ""):
            return step
    raise AssertionError(f"no init_tool row for {bead}")


def test_two_init_tools_with_one_tool_name_keep_their_own_rows_and_approvals():
    """Parallel executors' init_tools with the same name and different beads
    must not share a row, a badge or an approval."""
    h = Harness()
    h.observer.tool_call_started(
        "init", "beads_update", {"id": "bead-a", "claim": True}, call_id="init:a"
    )
    h.observer.tool_call_started(
        "init", "beads_update", {"id": "bead-b", "claim": True}, call_id="init:b"
    )
    h.observer.handle_policy_event(
        {
            "tool": "beads_update", "decision": "review", "rule": "policy_check",
            "awaiting": True, "approval_id": "ap-a", "source": "validator",
            "call_id": "init:a",
        }
    )
    row_a, row_b = _init_row(h, "bead-a"), _init_row(h, "bead-b")
    assert row_a["policy"]["approval_id"] == "ap-a"
    assert row_a["policy"]["label"] == "Waiting for you"
    assert not row_b.get("policy")

    # Allow on A turns its card into «Allowed by you» and never touches B.
    h.observer.handle_policy_event(
        {
            "tool": "beads_update", "decision": "allow", "rule": "policy_check",
            "source": "user", "call_id": "init:a",
        }
    )
    row_a, row_b = _init_row(h, "bead-a"), _init_row(h, "bead-b")
    assert row_a["policy"]["label"] == "Allowed by you"
    assert not row_a["policy"].get("approval_id")
    assert not row_b.get("policy")

    # B waits and is declined; A's card stays allowed.
    h.observer.handle_policy_event(
        {
            "tool": "beads_update", "decision": "review", "rule": "policy_check",
            "awaiting": True, "approval_id": "ap-b", "source": "validator",
            "call_id": "init:b",
        }
    )
    h.observer.handle_policy_event(
        {
            "tool": "beads_update", "decision": "deny", "rule": "policy_check",
            "source": "user", "call_id": "init:b",
        }
    )
    row_a, row_b = _init_row(h, "bead-a"), _init_row(h, "bead-b")
    assert row_b["policy"]["label"] == "Declined by you"
    assert not row_b["policy"].get("approval_id")
    assert row_a["policy"]["label"] == "Allowed by you"

    # Finishing B first closes B's row with B's blocked answer, A's with A's ok.
    h.observer.tool_call_finished(
        "init", "beads_update",
        json.dumps({"status": "blocked", "rule": "declined", "next_step": "ask"}),
        call_id="init:b",
    )
    h.observer.tool_call_finished(
        "init", "beads_update", json.dumps({"ok": True, "id": "bead-a"}),
        call_id="init:a",
    )
    row_a, row_b = _init_row(h, "bead-a"), _init_row(h, "bead-b")
    assert row_b["status"] == "error" and row_b["policy"]["label"] == "Declined by you"
    assert row_a["status"] == "done"
    assert "bead-a" in json.dumps(row_a["result_payload"])
    assert "review_timeout" not in json.dumps(row_b["result_payload"])


def test_an_unbound_approval_badge_never_lands_on_a_later_call():
    """A queued "Waiting for you" without a call id is not reusable."""
    h = Harness()
    h.observer.handle_policy_event(
        {
            "tool": "beads_update", "decision": "review", "rule": "policy_check",
            "awaiting": True, "approval_id": "ap-old", "source": "validator",
        }
    )
    h.feed(tool_called("beads_update", "call-new", '{"id": "bead-new", "claim": true}'))
    (row,) = h.steps()
    assert not row.get("policy")


def test_a_review_timeout_rule_reaches_the_init_tool_row_badge():
    """The terminal refusal is bound by call id and carries the actual rule."""
    h = Harness()
    h.observer.tool_call_started(
        "init", "beads_update", {"id": "bead-a", "claim": True}, call_id="init:t"
    )
    h.observer.handle_policy_event(
        {
            "tool": "beads_update", "decision": "review", "rule": "policy_check",
            "awaiting": True, "approval_id": "ap-t", "source": "validator",
            "call_id": "init:t",
        }
    )
    h.observer.handle_policy_event(
        {
            "tool": "beads_update", "decision": "deny", "rule": "policy_check",
            "source": "no_answer", "call_id": "init:t",
        }
    )
    h.observer.handle_policy_event(
        {
            "tool": "beads_update", "decision": "deny", "rule": "review_timeout",
            "source": "validator", "reasons": ["a claim outside the plan"],
            "call_id": "init:t",
        }
    )
    (row,) = h.steps()
    assert row["policy"]["label"] == "Not answered"
    assert row["policy"]["decision"] == "deny"
    assert "review_timeout" in row["policy"]["title"]
    assert not row["policy"].get("approval_id")
    assert h.observer.policy_blocks == 1


def test_an_early_nested_failure_is_not_overwritten_by_a_later_success():
    """A PreparationFailed executor block stays red after tool_output arrives."""
    h = Harness()
    h.feed(tool_called("orchestrate", "call-orch", '{"task": "x"}'))
    child = h.observer.nested(
        "Executor · [strong]", call_id="call-orch",
        author_key="exec", author_label="Executor", tool_name="orchestrate",
    )
    child.finish(error="❌ orchestrate: init_tools did not finish (rule: review_timeout)")
    assert h.steps()[0]["status"] == "error"
    # A late successful finish() must not reopen a closed failed block.
    child.finish()
    assert h.steps()[0]["status"] == "error"
    # Nor may the tool output of the orchestrate call turn it green.
    h.feed(tool_output("call-orch", "❌ orchestrate: init_tools did not finish"))
    assert h.steps()[0]["status"] == "error"


# -- credit строк, открытых до completed; unknown-окно; replay (dq) -------


def test_commentary_opened_before_completed_gets_its_generation_credit():
    # Дефект 1: commentary/message-строка пишется посреди ответа, usage приходит
    # только в response.completed. Раньше такая строка навсегда оставалась
    # unknown при известном usage генерации (кредитовалась лишь reasoning).
    harness = Harness()
    harness.observer.events = EventLog(turn_id="t1")
    child = harness.observer.nested("knowledge/reader")
    child.handle_event(created())
    child.handle_event(raw("response.reasoning_text.delta", "thinking"))
    child.record_commentary("step one")
    child.handle_event(completed(100, 10))

    [message] = [s for s in harness.steps() if s["kind"] == StepKind.MESSAGE.value]
    assert (message["tokens_in"], message["tokens_out"]) == (100, 10)
    assert message["usage_state"] == "known"
    assert message["generation_id"]


def test_legacy_commentary_before_completed_gets_the_minted_credit():
    # Тот же дефект без подтверждённой границы: строка, открытая до completed
    # legacy-ответа, получает его синтетический gid и показания.
    harness = Harness()
    harness.observer.events = EventLog(turn_id="t1")
    child = harness.observer.nested("knowledge/reader")
    child.handle_event(raw("response.reasoning_text.delta", "thinking"))
    child.record_commentary("step one")
    child.handle_event(completed(40, 5))

    [message] = [s for s in harness.steps() if s["kind"] == StepKind.MESSAGE.value]
    assert (message["tokens_in"], message["tokens_out"]) == (40, 5)
    assert message["usage_state"] == "known"
    assert message["generation_id"] and message["generation_id"].startswith("u")


def test_legacy_unknown_marks_rows_before_and_after_completed_unknown():
    # Дефект 3: legacy-ответ без usage. Строки, открытые до completed, и строки
    # после него (pending-окно этого ответа) — unknown, а не «без вызова модели».
    recorder = TraceRecorder(lambda event: None)
    before = recorder.note(StepKind.MESSAGE, "halfway")
    recorder.record_usage(None)
    assert before.usage_state == "unknown" and before.generation_id

    tool = recorder.open(StepKind.TOOL, "Read")
    assert tool.usage_state == "unknown"
    assert tool.generation_id == before.generation_id


def test_replayed_generations_do_not_move_the_final_chip():
    # Латентный дубль: replay старой генерации не должен перезаписывать
    # final-chip главной реплики (known — другими цифрами, unknown — понижением).
    recorder = TraceRecorder(lambda event: None)

    def usage(tokens_in, tokens_out):
        return SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out)

    generation = recorder.start_generation()
    recorder.record_usage(usage(100, 10), generation_id=generation)
    assert recorder.final_generation_usage == {
        "tokens_in": 100, "tokens_out": 10, "usage_state": "known",
    }

    recorder.record_usage(usage(1, 1), generation_id=generation)  # replay known
    recorder.record_usage(None, generation_id=generation)  # replay без usage
    assert recorder.final_generation_usage["tokens_in"] == 100
    assert recorder.tokens_in == 100

    newer = recorder.start_generation()
    recorder.record_usage(None, generation_id=newer)
    assert recorder.final_generation_usage["usage_state"] == "unknown"
    # Replay первой генерации не возвращает чип к её показаниям.
    recorder.record_usage(usage(100, 10), generation_id=generation)
    assert recorder.final_generation_usage["usage_state"] == "unknown"


def test_a_stacked_legacy_bucket_counts_every_generation_in_the_subtree():
    # Строка забрала сумму двух pending-генераций, но несёт только первый gid:
    # subtree контейнера обязан видеть обе (delegate-подсчёт — по наборам строки).
    recorder = TraceRecorder(lambda event: None)

    def usage(tokens_in, tokens_out):
        return SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out)

    agent = recorder.open(StepKind.AGENT, "Agent")
    recorder.record_usage(usage(10, 2), parent_id=agent.id)
    recorder.record_usage(usage(20, 3), parent_id=agent.id)
    tool = recorder.open(StepKind.TOOL, "Read", parent_id=agent.id)
    assert (tool.tokens_in, tool.tokens_out) == (30, 5)
    recorder.close(tool)
    recorder.close(agent)

    assert (agent.subtree_tokens_in, agent.subtree_tokens_out) == (30, 5)
    assert agent.delegate_generations == 2
    assert (agent.delegate_tokens_in, agent.delegate_tokens_out) == (30, 5)
    assert agent.delegate_missing == 0


def test_a_known_zero_delegate_is_stamped_as_zero_not_absent():
    # Нулевой дочерний расход — известное отсутствие, а не отсутствие данных:
    # UI по delegate_generations > 0 / delegate_missing == 0 показывает ↑0 ↓0.
    recorder = TraceRecorder(lambda event: None)

    def usage(tokens_in, tokens_out):
        return SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out)

    generation = recorder.start_generation()
    agent = recorder.open(StepKind.AGENT, "Agent")
    recorder.record_usage(usage(100, 10), generation_id=generation)
    child_generation = recorder.start_generation(agent.id)
    recorder.record_usage(usage(0, 0), generation_id=child_generation)
    tool = recorder.open(StepKind.TOOL, "Read", parent_id=agent.id)
    recorder.close(tool)
    recorder.close(agent)

    assert tool.usage_state == "known"  # честный ноль дочерней генерации
    assert agent.delegate_generations == 1
    assert (agent.delegate_tokens_in, agent.delegate_tokens_out) == (0, 0)
    assert agent.delegate_missing == 0
    assert (agent.subtree_tokens_in, agent.subtree_tokens_out) == (100, 10)


def test_parallel_delegate_calls_adopt_their_blocks_by_call_id():
    # Дефект 2: при двух бегущих вызовах system_delegate блок обязан встать
    # именно на строку своего вызова (call_id), а не открываться соседней
    # AGENT-строкой — иначе subtree на строке вызова нет.
    harness = Harness()
    harness.feed(
        created(),
        raw("response.reasoning_text.delta", "thinking"),
        completed(100, 10),
        tool_called(
            "system_delegate", "call-1",
            '{"system": "knowledge", "agent": "reader", "task": "a"}',
        ),
        tool_called(
            "system_delegate", "call-2",
            '{"system": "knowledge", "agent": "reader", "task": "b"}',
        ),
    )
    call_rows = [s for s in harness.steps() if s["kind"] == StepKind.TOOL.value]
    assert len(call_rows) == 2
    adopted_id = call_rows[1]["id"]  # call-2: строка именно этого вызова

    child = harness.observer.nested(
        "knowledge/reader", call_id="call-2", tool_name="system_delegate"
    )
    child.handle_event(created())
    child.handle_event(raw("response.reasoning_text.delta", "Child thinking."))
    child.handle_event(completed(10, 2))

    steps = harness.steps()
    # Блок встал на строку call-2: работа ребёнка лежит внутри неё.
    assert any(
        s["kind"] == StepKind.REASONING.value and s["parent_id"] == adopted_id
        for s in steps
    )
    # Первый вызов блоком не стал: внутри него никто не работал.
    assert not any(s["parent_id"] == call_rows[0]["id"] for s in steps)
