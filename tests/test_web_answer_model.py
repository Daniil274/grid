"""The chip that names the model answering the turn, after the turn is over.

A turn's answer carries ``answer_model`` - ``{"key", "from"}``, the model that
answered and, after a switch, the one it left - once the turn's record keeps it
(web_chat.observer.WebStreamObserver.answer_model, web_chat.session). The
history API hands it to the page (web_chat.server.stored_answer_model), which
shows the chip the live ``model`` frames showed; a socket attaching mid-turn
gets the same chip as one frame (web_chat.session.AgentTurn._snapshot_frames).

The live frames come from the turn's own raw model stream only. The key of
the live stream is one record for the whole turn (core.fallback_model.ModelSelection)
and a sub-agent's stream writes its key into it too, so a nested view and the
turn's view on item events once named a sub-agent's model for the answer.
"""

from types import SimpleNamespace

import pytest
from agents import RawResponsesStreamEvent, RunItemStreamEvent

from core.fallback_model import ModelSelection

from web_chat.observer import WebStreamObserver
from web_chat.server import stored_answer_model
from web_chat.trace import TraceRecorder


def raw(data_type: str, delta: str = "") -> RawResponsesStreamEvent:
    return RawResponsesStreamEvent(data=SimpleNamespace(type=data_type, delta=delta))


def tool_output(call_id: str, output: str) -> RunItemStreamEvent:
    item = SimpleNamespace(
        raw_item=SimpleNamespace(call_id=call_id, type="function_call_output"),
        output=output,
    )
    return RunItemStreamEvent(name="tool_output", item=item)


def message_with(metadata: dict) -> SimpleNamespace:
    return SimpleNamespace(metadata=metadata)


def test_a_stored_answer_names_its_model_and_the_one_it_switched_from():
    assert stored_answer_model(message_with({"answer_model": {"key": "glm-4.6", "from": None}})) == {
        "key": "glm-4.6", "from": None,
    }
    assert stored_answer_model(message_with({"answer_model": {"key": "gpt-5", "from": "glm-4.6"}})) == {
        "key": "gpt-5", "from": "glm-4.6",
    }


def test_an_answer_without_a_usable_model_record_has_none():
    # Stored before the model was kept, or by a message that is not an answer.
    assert stored_answer_model(message_with({})) is None
    assert stored_answer_model(SimpleNamespace()) is None
    # A switch onto the same model is no switch; a nameless key is no model.
    assert stored_answer_model(message_with({"answer_model": {"key": "gpt-5", "from": "gpt-5"}})) == {
        "key": "gpt-5", "from": None,
    }
    assert stored_answer_model(message_with({"answer_model": {"key": "", "from": "glm-4.6"}})) is None
    assert stored_answer_model(message_with({"answer_model": {"from": "glm-4.6"}})) is None
    assert stored_answer_model(message_with({"answer_model": "glm-4.6"})) is None
    assert stored_answer_model(message_with({"answer_model": {"key": "gpt-5", "from": 7}})) == {
        "key": "gpt-5", "from": None,
    }


def _turn():
    from core.fallback_model import ModelSelection

    frames: list[dict] = []
    recorder = TraceRecorder(lambda _event: None)
    selection = ModelSelection()
    observer = WebStreamObserver(
        recorder, emit_token=lambda _text: None, agent_label="Agent",
        emit_event=frames.append, events=None,
    )
    return selection, observer, frames


def test_a_subagents_model_is_not_the_model_of_the_answer():
    """The turn answers on one model, a sub-agent works on another, the turn
    answers on its own again: one frame, naming the turn's model."""
    from core.fallback_model import model_selection

    selection, observer, frames = _turn()
    selection.selected("glm-5.3")
    with model_selection(selection):
        observer.handle_event(raw("response.output_text.delta", "Let me ask."))
        child = observer.nested("Executor", call_id="call-1")
        selection.selected("claude-sonnet")
        child.handle_event(raw("response.output_text.delta", "Working."))
        # The turn's own view reads the call's output while the sub-agent's
        # key is still the one reported.
        observer.handle_event(tool_output("call-1", "done"))
        selection.selected("glm-5.3")
        observer.handle_event(raw("response.output_text.delta", "The answer."))

    assert [frame for frame in frames if frame.get("type") == "model"] == [
        {"type": "model", "key": "glm-5.3", "from": None},
    ]


def test_the_turn_keeps_the_model_of_its_answer_for_history():
    from core.fallback_model import model_selection

    selection, observer, _frames = _turn()
    selection.selected("glm-5.3")
    with model_selection(selection):
        observer.handle_event(raw("response.output_text.delta", "First."))
        child = observer.nested("Executor", call_id="call-1")
        selection.selected("claude-sonnet")
        child.handle_event(raw("response.output_text.delta", "Working."))
        selection.failed("glm-5.3", "APIStatusError: Error code: 400")
        selection.selected("gpt-6.2-sol")
        observer.handle_event(raw("response.output_text.delta", "Second."))

    assert observer.answer_model() == {"key": "gpt-6.2-sol", "from": "glm-5.3"}
    assert child.answer_model() == {"key": "gpt-6.2-sol", "from": "glm-5.3"}


def test_the_same_key_on_both_sides_is_no_switch_and_the_first_key_is_the_origin():
    """A sub-agent on the turn's own model is nothing new; a switch after it
    names the model the turn started on, not the sub-agent's."""
    from core.fallback_model import model_selection

    selection, observer, frames = _turn()
    with model_selection(selection):
        selection.selected("glm-5.3")
        observer.handle_event(raw("response.output_text.delta", "First."))
        child = observer.nested("Executor", call_id="call-1")
        child.handle_event(raw("response.output_text.delta", "Working."))
        observer.handle_event(tool_output("call-1", "done"))
        selection.failed("glm-5.3", "APIStatusError: Error code: 400")
        selection.selected("glm-5.3")
        child = observer.nested("Executor", call_id="call-2")
        selection.selected("gpt-6.2-sol")
        child.handle_event(raw("response.output_text.delta", "Working."))
        observer.handle_event(tool_output("call-2", "done"))
        selection.selected("gpt-6.2-sol")
        observer.handle_event(raw("response.output_text.delta", "Second."))
        selection.selected("glm-5.3")
        observer.handle_event(raw("response.output_text.delta", "Third."))

    assert [frame for frame in frames if frame.get("type") == "model"] == [
        {"type": "model", "key": "glm-5.3", "from": None},
        {"type": "model", "key": "gpt-6.2-sol", "from": "glm-5.3"},
        {"type": "model", "key": "glm-5.3", "from": "gpt-6.2-sol"},
    ]
    assert observer.answer_model() == {"key": "glm-5.3", "from": None}
    assert child.answer_model() == {"key": "glm-5.3", "from": None}


def test_a_view_that_named_no_model_has_no_answer_model():
    _selection, observer, _frames = _turn()
    assert observer.answer_model() is None


def _turn_with_a_trace():
    """A real AgentTurn over an empty conversation, for its stored record."""
    from core.context import ContextManager
    from web_chat.session import AgentTurn

    class Session:
        context_id = "ctx"
        space = SimpleNamespace()

    manager = ContextManager()
    manager.ensure_context("ctx")
    session = Session()
    session.manager = manager
    return AgentTurn(session, "hello", system_key="s", agent_key="a")


def test_persisting_a_turn_keeps_the_model_of_its_answer():
    from core.fallback_model import model_selection

    turn = _turn_with_a_trace()
    turn._session.manager.append_message_to("ctx", "assistant", "done")
    observer = turn._observer
    observer._emit_event = None
    selection = ModelSelection()
    with model_selection(selection):
        selection.selected("glm-5.3")
        observer.handle_event(raw("response.output_text.delta", "First."))
        selection.failed("glm-5.3", "APIStatusError: Error code: 400")
        selection.selected("gpt-6.2-sol")
        observer.handle_event(raw("response.output_text.delta", "Second."))

    turn._persist_trace()

    stored = turn._session.manager.get_context_messages("ctx")["messages"][-1]["metadata"]
    assert stored["answer_model"] == {"key": "gpt-6.2-sol", "from": "glm-5.3"}


def test_persisting_a_turn_before_any_model_stores_no_answer_model():
    turn = _turn_with_a_trace()
    turn._session.manager.append_message_to("ctx", "assistant", "done")
    turn._persist_trace()
    stored = turn._session.manager.get_context_messages("ctx")["messages"][-1]["metadata"]
    assert "answer_model" not in stored


def test_a_page_attaching_mid_turn_gets_the_chip_as_one_frame():
    from core.fallback_model import model_selection

    turn = _turn_with_a_trace()
    observer = turn._observer
    observer._emit_event = None
    selection = ModelSelection()
    with model_selection(selection):
        selection.selected("glm-5.3")
        observer.handle_event(raw("response.output_text.delta", "First."))
        child = observer.nested("Executor", call_id="call-1")
        selection.selected("claude-sonnet")
        child.handle_event(raw("response.output_text.delta", "Working."))

    frames = [frame for frame in turn._snapshot_frames() if frame["type"] == "model"]
    assert frames == [{"type": "model", "key": "glm-5.3", "from": None, "run_id": turn.run_id}]
