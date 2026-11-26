"""The heavy half of a turn's trace lives beside the conversation, not in it.

A step keeps its identity, labels and timings in the message; the payloads a
reader opens on demand are rows of ``trace_steps.sqlite`` (web_chat.trace_store).
These tests hold the store to its promises: a step is read by key, a write that
fails leaves the step exactly where it was, a fork and a delete carry the rows
with them, and a chat written before the store is lightened when it is opened.
"""

import asyncio
from types import SimpleNamespace

import pytest

from core.context import ContextManager
from tests.test_web_space import MINIMAL_CONFIG
from tests.test_wire_lazy import big_output, tool_called, tool_output
from web_chat.deployment import Deployment
from web_chat.space import SpaceLayout, UserSpace
from web_chat.trace import LAZY_FIELD_BYTES, slim_step
from web_chat.trace_store import TraceStepStore, migrate_conversation


@pytest.fixture
def store(tmp_path):
    store = TraceStepStore(tmp_path / "trace_steps.sqlite")
    yield store
    store.close()


@pytest.fixture
def manager():
    manager = ContextManager()
    yield manager
    manager.close()


def heavy_step(step_id="s1") -> dict:
    """A tool step the wire leaves out and a reader may open: a big output."""
    text = big_output(LAZY_FIELD_BYTES * 4)
    return {"id": step_id, "kind": "tool", "title": "read", "status": "done", "body": text}


def light_step(step_id="s2") -> dict:
    return {"id": step_id, "kind": "tool", "title": "ls", "status": "done", "body": "a b"}


def answer_with_trace(manager, context_id, trace):
    """An assistant answer carrying *trace*, and the id the chat shows for it."""
    manager.append_message_to(context_id, "assistant", "answer", {"type": "assistant_message"})
    manager.update_last_message_metadata(
        context_id, {"trace": list(trace)}, when=lambda last: last.role == "assistant"
    )
    return manager.conversation_view(context_id)["messages"][-1].metadata["message_id"]


def stored_trace(manager, context_id, message_id):
    for message in manager.conversation_view(context_id)["messages"]:
        if (message.metadata or {}).get("message_id") == message_id:
            return message.metadata.get("trace")
    raise AssertionError("message is gone")


# -- writing a turn's steps ---------------------------------------------------
def test_a_heavy_step_is_stored_and_the_slim_copy_returned(store):
    step = heavy_step()
    light = store.put_steps("ctx", "msg", [step, light_step()])

    assert [s["id"] for s in light] == ["s1", "s2"]
    assert light[0]["lazy"] is True and "body" not in light[0]
    # A step that lost nothing is handed back as it is, untouched.
    assert light[1] is not step and light[1] == light_step()
    assert store.count("ctx") == 1
    assert store.get_step("ctx", "msg", "s1")["body"] == step["body"]
    # A light step is not stored at all: it is read from its message.
    assert store.get_step("ctx", "msg", "s2") is None


def test_a_light_trace_comes_back_as_the_same_list(store):
    steps = [light_step()]
    assert store.put_steps("ctx", "msg", steps) is steps
    assert store.count() == 0


def test_a_step_a_reader_could_not_ask_for_stays_whole(store):
    """No id, no key to open it by: the step keeps its payload where it is."""
    steps = [{"kind": "tool", "title": "read", "status": "done", "body": "x" * (LAZY_FIELD_BYTES * 4)}]
    result = store.put_steps("ctx", "msg", steps)
    assert result is steps and "body" in result[0]
    assert store.count() == 0


def test_a_write_that_fails_leaves_every_step_where_it_was(store, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk is full")

    monkeypatch.setattr(store, "_write", broken)
    steps = [heavy_step()]
    # The very list it was given: a full step inline beats a payload lost.
    assert store.put_steps("ctx", "msg", steps) is steps
    assert store.get_step("ctx", "msg", "s1") is None


def test_a_step_is_read_by_its_whole_key_only(store):
    step = heavy_step()
    store.put_steps("ctx", "msg", [step])
    assert store.get_step("other", "msg", "s1") is None
    assert store.get_step("ctx", "other", "s1") is None
    assert store.get_step("ctx", "msg", "nope") is None
    assert store.get_message_steps("ctx", "msg")["s1"]["body"] == step["body"]


def test_a_closed_store_reads_nothing_and_closes_twice(store):
    store.put_steps("ctx", "msg", [heavy_step()])
    store.close()
    store.close()  # idempotent: a space may be closed more than once
    assert store.get_step("ctx", "msg", "s1") is None
    assert store.get_message_steps("ctx", "msg") == {} and store.count() == 0
    # Nothing is written after the file is closed; the caller keeps its steps.
    steps = [heavy_step()]
    assert store.put_steps("ctx", "msg", steps) is steps


# -- a branch, a fork, a deleted chat ----------------------------------------
def test_a_fork_copies_only_the_messages_it_inherits(store):
    store.put_steps("root", "kept", [heavy_step("s1")])
    store.put_steps("root", "dropped", [heavy_step("s2")])

    assert store.copy_context("root", "fork", {"kept"}) == 1
    assert store.get_step("fork", "kept", "s1") is not None
    assert store.get_step("fork", "dropped", "s2") is None
    # The original is untouched by a copy.
    assert store.count("root") == 2


def test_a_whole_context_is_copied_when_no_message_is_named(store):
    store.put_steps("root", "a", [heavy_step("s1")])
    store.put_steps("root", "b", [heavy_step("s2")])
    assert store.copy_context("root", "fork") == 2
    assert store.count("fork") == 2


def test_deleting_a_chat_deletes_its_steps_only(store):
    store.put_steps("doomed", "m", [heavy_step("s1")])
    store.put_steps("kept", "m", [heavy_step("s1")])

    assert store.delete_contexts(["doomed"]) == 1
    assert store.count("doomed") == 0
    assert store.count("kept") == 1


# -- a chat written before the store existed ----------------------------------
def test_a_stored_chat_is_lightened_in_place(store, manager):
    context_id = manager.start_new_context()
    big = heavy_step()
    message_id = answer_with_trace(manager, context_id, [big, light_step()])

    assert migrate_conversation(store, manager, context_id) is True

    trace = stored_trace(manager, context_id, message_id)
    assert trace[0] == slim_step(big) and trace[0]["lazy"] is True
    assert trace[1] == light_step()
    assert store.get_step(context_id, message_id, "s1")["body"] == big["body"]
    # A second open finds nothing left to move and writes nothing.
    assert migrate_conversation(store, manager, context_id) is False


def test_a_chat_without_heavy_steps_is_left_alone(store, manager):
    context_id = manager.start_new_context()
    message_id = answer_with_trace(manager, context_id, [light_step()])
    assert migrate_conversation(store, manager, context_id) is False
    assert stored_trace(manager, context_id, message_id) == [light_step()]


# -- the turn itself ----------------------------------------------------------
class TurnSession:
    """What an AgentTurn needs from a chat session, and nothing more."""

    def __init__(self, manager, context_id, trace_store) -> None:
        self.manager = manager
        self.context_id = context_id
        self.space = SimpleNamespace(trace_store=trace_store, limits=None)
        self.send_lock = asyncio.Lock()
        self.sent = []

    async def send(self, event):
        self.sent.append(event)

    async def send_unlocked(self, event):
        self.sent.append(event)

    def release(self, turn):
        pass

    def agent_label(self, system, agent):
        return f"{system}/{agent}"


def test_a_finished_turn_leaves_only_slim_steps_in_the_message(store, manager):
    from web_chat.session import AgentTurn

    context_id = manager.start_new_context()
    turn = AgentTurn(TurnSession(manager, context_id, store), "hello", system_key=None, agent_key=None)
    turn._observer.handle_event(tool_called("bash_tool", "c1", '{"command": "ls"}'))
    turn._observer.handle_event(tool_output("c1", big_output()))
    answer = answer_with_trace(manager, context_id, [])
    manager.update_message_metadata_by_id(context_id, answer, {"turn_id": turn.run_id})

    turn._persist_trace()

    trace = stored_trace(manager, context_id, answer)
    tool = [step for step in trace if step["kind"] == "tool"][-1]
    assert tool["lazy"] is True and not tool.get("body")
    full = store.get_step(context_id, answer, tool["id"])
    assert full["result_payload"]["parts"][0]["data"] == big_output()


# -- the step endpoint --------------------------------------------------------
def test_the_step_endpoint_reads_the_store_then_the_message(tmp_path, manager):
    from fastapi.testclient import TestClient

    from tests.test_web_ui_routes import SAME_SITE, _DummySpace, _server

    store = TraceStepStore(tmp_path / "trace_steps.sqlite")
    context_id = manager.start_new_context()
    heavy = heavy_step()
    message_id = answer_with_trace(manager, context_id, [heavy, light_step()])
    # What _persist_trace does at the end of a turn: the payloads move out, the
    # message keeps the slim copy.
    slim = store.put_steps(context_id, message_id, [heavy, light_step()])
    manager.update_message_metadata_by_id(context_id, message_id, {"trace": slim})

    space = _DummySpace()
    space._context_manager = manager
    space.trace_store = store
    client = TestClient(_server(space).app, headers=SAME_SITE)

    from_store = client.get(
        f"/api/chat/conversations/{context_id}/messages/{message_id}/steps/s1"
    )
    assert from_store.status_code == 200
    assert from_store.json()["body"] == heavy["body"]
    # A small step was never moved: the message itself answers for it.
    inline = client.get(f"/api/chat/conversations/{context_id}/messages/{message_id}/steps/s2")
    assert inline.status_code == 200 and inline.json()["body"] == "a b"
    missing = client.get(f"/api/chat/conversations/{context_id}/messages/{message_id}/steps/nope")
    assert missing.status_code == 404
    store.close()


# -- a space owns the store ---------------------------------------------------
@pytest.fixture
def space(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_OPENROUTER_KEY", "test-key")
    config_file = tmp_path / "config.yaml"
    config_file.write_text(MINIMAL_CONFIG, encoding="utf-8")
    root = tmp_path / "users" / "u1"
    space = UserSpace(Deployment(config_path=str(config_file)), user_id="u1", layout=SpaceLayout.under(root))
    yield space, root


async def test_a_space_keeps_its_steps_beside_its_conversations(space):
    space, root = space
    assert space.trace_store.path == root / "trace_steps.sqlite"
    context_id = space.context_manager().start_new_context()
    message_id = answer_with_trace(space.context_manager(), context_id, [heavy_step()])

    assert await space.lighten_traces(context_id) is True
    trace = stored_trace(space.context_manager(), context_id, message_id)
    assert trace[0]["lazy"] is True and "body" not in trace[0]
    assert space.trace_store.count(context_id) == 1
    # It is a one-time job: a chat already looked at costs nothing.
    assert await space.lighten_traces(context_id) is False

    await space.close()
    assert space.trace_store.get_step(context_id, message_id, "s1") is None


async def test_a_branch_of_a_space_carries_the_steps_it_shows(space):
    space, _root = space
    manager = space.context_manager()
    source = manager.start_new_context()
    manager.append_message_to(source, "user", "first", {"type": "user_input"})
    first = manager.conversation_view(source)["messages"][-1].metadata["message_id"]
    store = space.trace_store
    store.put_steps(source, first, [heavy_step("s1")])
    manager.append_message_to(source, "user", "second", {"type": "user_input"})

    branch, _slot = manager.fork_context(source, manager.conversation_view(source)["messages"][-1].metadata["message_id"])

    assert space.copy_trace_steps(source, branch) == 1
    assert store.get_step(branch, first, "s1") is not None

    assert space.forget_trace_steps([source, branch]) == 2
    assert store.count() == 0
    await space.close()
