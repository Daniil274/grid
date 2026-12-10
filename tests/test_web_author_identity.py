"""Who said it: the executor identity behind every replica in chat.

The badge beside a message is coloured by a stable executor identity, and a
replica nobody named must stay unnamed - never credited to "Grid" or to
"system". These tests pin that identity through the live observer, the
stored events, the history derivation and the history serializer.
"""

from types import SimpleNamespace

from agents import RunItemStreamEvent

from web_chat.observer import EVENTS_KEY, EventLog, WebStreamObserver, message_events
from web_chat.trace import TraceRecorder
from web_chat.views import serialize_message


def commentary(text, item_id="msg-1"):
    return RunItemStreamEvent(
        name="message_output_created",
        item=SimpleNamespace(
            raw_item=SimpleNamespace(
                type="message",
                id=item_id,
                phase="commentary",
                content=[SimpleNamespace(text=text)],
            )
        ),
    )


class Harness:
    def __init__(self, *, agent_label="Coder", author_key="grid/coder"):
        self.trace = []
        self.frames = []
        self.recorder = TraceRecorder(self.trace.append)
        self.observer = WebStreamObserver(
            self.recorder,
            emit_token=lambda _text: None,
            agent_label=agent_label,
            author_key=author_key,
            emit_event=self.frames.append,
            turn_id="run-1",
        )

    def call_parent(self, call_id="call-1"):
        self.observer.handle_event(
            RunItemStreamEvent(
                name="tool_called",
                item=SimpleNamespace(
                    raw_item=SimpleNamespace(
                        name="Agent", call_id=call_id, arguments='{"input": "look"}', type="function_call"
                    )
                ),
            )
        )


def test_the_turns_own_words_carry_the_executor_identity():
    harness = Harness()
    harness.observer.record_message("Let me look into it.", step_id="m1")
    events = harness.observer.turn_events(public_only=True)
    assert events[0]["author"] == "Coder"
    assert events[0]["author_key"] == "grid/coder"
    # The same identity rides the live frame, so the stream colours it alike.
    assert harness.frames[0]["event"]["author_key"] == "grid/coder"


def test_an_executor_keeps_its_identity_when_its_title_changes():
    harness = Harness()
    harness.call_parent()
    first = harness.observer.nested("Executor: routing [fast]", call_id="call-1", author_key="ctx-abc123")
    first.handle_event(commentary("First leg done."))
    second = harness.observer.nested("Executor: completely renamed", author_key="ctx-abc123")
    second.handle_event(commentary("Back again, renamed.", item_id="msg-2"))
    events = harness.observer.turn_events(public_only=True)
    assert [e["author"] for e in events] == ["Executor: routing [fast]", "Executor: completely renamed"]
    assert [e["author_key"] for e in events] == ["ctx-abc123", "ctx-abc123"]


def test_two_executors_sharing_a_title_do_not_share_an_identity():
    harness = Harness()
    harness.call_parent()
    one = harness.observer.nested("Researcher", call_id="call-1", author_key="ctx-one")
    one.handle_event(commentary("From the first.", item_id="m-one"))
    two = harness.observer.nested("Researcher", author_key="ctx-two")
    two.handle_event(commentary("From the second.", item_id="m-two"))
    events = harness.observer.turn_events(public_only=True)
    assert [e["author_key"] for e in events] == ["ctx-one", "ctx-two"]


def test_a_container_view_titles_its_block_without_becoming_an_author():
    harness = Harness()
    harness.call_parent()
    view = harness.observer.nested("Parallel calls", call_id="call-1", author_key="", author_label="")
    view.handle_event(commentary("A remark inside the batch."))
    events = harness.observer.turn_events(public_only=True)
    assert events[0]["author"] == ""
    assert events[0]["author_key"] == ""


def test_an_unnamed_speaker_stays_unnamed_in_the_log_and_in_commentary():
    log = EventLog(turn_id="t0")
    event = log.message("Words with nobody named behind them.", step_id="m0")
    assert event.author == ""
    assert event.author_key == ""

    harness = Harness(agent_label="", author_key="")
    harness.call_parent()
    child = harness.observer.nested("Worker", call_id="call-1", author_key="")
    # The child's title is its block's, not a name to credit its words with
    # when the caller said it speaks for nobody.
    child.agent_label = ""
    child.handle_event(commentary("Unattributed remark."))
    events = harness.observer.turn_events(public_only=True)
    assert events[0]["author"] == ""
    assert events[0]["author_key"] == ""


def stored_message(metadata, text="All set."):
    return SimpleNamespace(role="assistant", content=text, metadata=metadata, timestamp="2026-01-01T00:00:00Z")


def test_history_derives_the_author_the_turn_stored():
    msg = stored_message({
        "author_name": "Coder",
        "author_key": "grid/coder",
        "trace": [
            {"id": "m1", "kind": "message", "title": "", "subtitle": "", "body": "Let me look.",
             "status": "done", "at_ms": 1, "parent_id": None},
        ],
    })
    events = message_events(msg)
    assert {e.author for e in events} == {"Coder"}
    assert {e.author_key for e in events} == {"grid/coder"}


def test_history_without_a_stored_author_derives_no_author():
    msg = stored_message({"trace": [
        {"id": "m1", "kind": "message", "title": "", "subtitle": "", "body": "Let me look.",
         "status": "done", "at_ms": 1, "parent_id": None},
    ]})
    events = message_events(msg)
    assert all(e.author == "" for e in events)
    assert all(e.author_key == "" for e in events)


def test_stored_events_gain_the_turn_identity_they_were_recorded_without():
    stored = EventLog(turn_id="t1")
    stored.message("Early words, before routing named anyone.", step_id="s1")
    child_words = EventLog(turn_id="t1", author="Researcher", author_key="ctx-res")
    child_words.message("The researcher's own words.", step_id="s2")
    msg = stored_message({
        EVENTS_KEY: stored.snapshot(public_only=True) + child_words.snapshot(public_only=True),
        "author_name": "Coder",
        "author_key": "grid/coder",
        "trace": [],
    })
    events = message_events(msg)
    early, child = events[0], events[1]
    assert (early.author, early.author_key) == ("Coder", "grid/coder")
    assert (child.author, child.author_key) == ("Researcher", "ctx-res")


def test_serialize_message_sends_the_stored_author_only_for_an_answer():
    answered = SimpleNamespace(
        role="assistant", content="Done.",
        metadata={"author_name": "Coder", "author_key": "grid/coder", "agent": "coder"},
    )
    view = serialize_message(answered)
    assert view["author"] == "Coder"
    assert view["author_key"] == "grid/coder"

    legacy = SimpleNamespace(role="assistant", content="Done.", metadata={"agent": "coder"})
    view = serialize_message(legacy)
    assert view["author"] == "coder"
    assert view["author_key"] == "coder"

    unknown = SimpleNamespace(role="assistant", content="Done.", metadata={})
    view = serialize_message(unknown)
    assert view["author"] is None
    assert view["author_key"] == ""

    asked = SimpleNamespace(
        role="user", content="Hi",
        metadata={"author_name": "Coder", "author_key": "grid/coder", "agent": "coder"},
    )
    view = serialize_message(asked)
    assert view["author"] is None
    assert view["author_key"] == ""


def factory_for(system_key):
    """A factory bound to one system, as the registry binds it on build."""
    from core.agent_factory import AgentFactory

    factory = AgentFactory.__new__(AgentFactory)
    factory._system_access_key = system_key
    return factory


def test_delegate_and_direct_paths_share_the_configured_agents_key():
    # Direct path: routing names the turn's executor ``system/agent``.
    harness = Harness()
    harness.observer.record_message("Answered directly.", step_id="m1")
    direct_key = harness.observer.turn_events(public_only=True)[0]["author_key"]
    assert direct_key == "grid/coder"
    # Delegate path: the same configured agent of the same factory, reached
    # through a nested view, must carry that very key.
    harness.call_parent()
    child = harness.observer.nested(
        "coder", call_id="call-1", author_key=factory_for("grid").agent_author_key("coder")
    )
    child.handle_event(commentary("Answered as a delegate."))
    keys = [e["author_key"] for e in harness.observer.turn_events(public_only=True)]
    assert keys == ["grid/coder", "grid/coder"]


def test_a_same_named_agent_of_another_system_gets_a_different_key():
    assert factory_for("grid").agent_author_key("coder") == "grid/coder"
    assert factory_for("other").agent_author_key("coder") == "other/coder"
    assert factory_for("grid").agent_author_key("coder") != factory_for("other").agent_author_key("coder")
    # An unbound factory keeps the bare configured key - still the agent's
    # own key, and still distinct from any system-qualified one.
    assert factory_for("").agent_author_key("coder") == "coder"


def test_identity_is_never_derived_from_a_display_name():
    harness = Harness()
    harness.call_parent()
    child = harness.observer.nested("researcher", call_id="call-1")
    child.handle_event(commentary("Named, but keyless."))
    events = harness.observer.turn_events(public_only=True)
    assert events[0]["author"] == "researcher"
    assert events[0]["author_key"] == ""
