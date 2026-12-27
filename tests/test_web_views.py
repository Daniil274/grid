"""How a stored message serializes: a carried-context seed becomes a card.

The chat draws the "Context carried from <source>" card when a message
serializes with ``kind`` "context" and a ``context`` object (see
web_chat/js/ui/message.js and transcript.js). These tests pin that mapping.

A ``source_id`` naming a project (``project:<id>``) is the old automatic notes
seed: it is no longer written, and ``serialize_message``'s callers - the page,
an export, a public snapshot - leave it out before this point. What is pinned
below is the marker's shape, not a path a project seed still takes.
"""

from types import SimpleNamespace

from web_chat.views import CONTEXT_SEED_TYPE, serialize_message


def test_the_stored_turn_token_total_serializes_validated():
    # Серверный итог хода из metadata доезжает до API как есть; отрицательные
    # и bool значения (битый стор) обнуляются как у context_tokens.
    good = SimpleNamespace(
        role="assistant", content="done",
        metadata={
            "tokens_in": 1200, "tokens_out": 150, "tokens_missing": 1,
            "final_tokens_in": 300, "final_tokens_out": 40, "final_usage_state": "known",
        },
    )
    record = serialize_message(good)
    assert record["tokens_in"] == 1200
    assert record["tokens_out"] == 150
    assert record["tokens_missing"] == 1
    assert record["final_tokens_in"] == 300
    assert record["final_tokens_out"] == 40
    assert record["final_usage_state"] == "known"

    bad = SimpleNamespace(
        role="assistant", content="done",
        metadata={
            "tokens_in": -5, "tokens_out": True, "tokens_missing": "x",
            "final_tokens_in": -1, "final_tokens_out": 0, "final_usage_state": "reported",
        },
    )
    record = serialize_message(bad)
    assert record["tokens_in"] is None
    assert record["tokens_out"] is None
    assert record["tokens_missing"] == 0
    assert record["final_tokens_in"] is None
    assert record["final_tokens_out"] == 0
    assert record["final_usage_state"] is None


def test_a_context_seed_serializes_as_a_context_card():
    message = SimpleNamespace(
        role="user",
        content="Context carried from the source chat.",
        metadata={"type": CONTEXT_SEED_TYPE, "source_id": "ctx-source", "source_title": "Source chat"},
    )
    view = serialize_message(message)
    assert view["kind"] == "context"
    assert view["context"] == {"source_title": "Source chat", "source_id": "ctx-source", "project": None}
    # The card shows the seed text; a user bubble would have shown it raw.
    assert view["content"] == "Context carried from the source chat."


def test_a_seed_that_names_a_project_is_still_mapped_as_a_context_card():
    # Not reachable from a page any more (see the module docstring): kept so a
    # later reader of the marker does not have to guess its shape.
    message = SimpleNamespace(
        role="user",
        content="Project context: notes",
        metadata={"type": CONTEXT_SEED_TYPE, "source_id": "project:p1", "source_title": "Roadmap"},
    )
    view = serialize_message(message)
    assert view["kind"] == "context"
    assert view["context"]["source_title"] == "Roadmap"
    assert view["context"]["source_id"] == "project:p1"


def test_a_context_seed_carries_an_explicit_project_when_present():
    message = SimpleNamespace(
        role="user",
        content="seed",
        metadata={"type": CONTEXT_SEED_TYPE, "source_title": "t", "project_id": "p1"},
    )
    assert serialize_message(message)["context"]["project"] == "p1"


def test_an_ordinary_message_has_no_context():
    message = SimpleNamespace(role="user", content="hello", metadata={})
    view = serialize_message(message)
    assert view["kind"] is None
    assert view["context"] is None


def test_other_marker_kinds_do_not_become_context():
    message = SimpleNamespace(role="assistant", content="", metadata={"type": "compaction_marker"})
    view = serialize_message(message)
    assert view["kind"] is None
    assert view["context"] is None


def test_a_long_trace_leaves_its_payloads_for_later():
    from web_chat.views import LAZY_FIELD_BYTES, slim_steps

    big = "x" * (LAZY_FIELD_BYTES + 1)
    steps = [
        {"id": "s1", "kind": "tool", "title": "read", "result_payload": {"parts": [big]}, "detail": "{}"},
        {"id": "s2", "kind": "agent", "title": "coder", "detail": big, "body": "done"},
        {"id": "s3", "kind": "tool", "title": "ls", "body": "a b"},
    ]
    slim = slim_steps(steps)
    assert slim[0]["lazy"] and "result_payload" not in slim[0] and slim[0]["detail"] == "{}"
    assert slim[1]["lazy"] and slim[1]["detail"] == big[:400] and slim[1]["body"] == "done"
    assert slim[2] == steps[2]  # small: left as it was
    assert "result_payload" in steps[0]  # the stored trace is untouched


def test_a_stored_turn_duration_travels_with_its_message():
    message = SimpleNamespace(
        role="assistant", content="done", metadata={"duration_ms": 90_000, "trace": []}
    )
    assert serialize_message(message)["duration_ms"] == 90_000


def test_an_unknown_or_invalid_turn_duration_stays_unknown():
    for value in (None, True, "90000", -5, float("nan")):
        message = SimpleNamespace(role="assistant", content="", metadata={"duration_ms": value})
        assert serialize_message(message)["duration_ms"] is None, value


def test_a_stored_context_size_travels_with_its_message():
    message = SimpleNamespace(
        role="assistant", content="done", metadata={"context_tokens": 1500, "trace": []}
    )
    assert serialize_message(message)["context_tokens"] == 1500


def test_an_unknown_or_invalid_context_size_stays_unknown():
    # Nothing, a flag, a string, zero, a negative or a fraction: the chat shows
    # no number rather than a made-up one (>0 integer only).
    for value in (None, True, False, "1500", 0, -3, 1500.5):
        message = SimpleNamespace(role="assistant", content="", metadata={"context_tokens": value})
        assert serialize_message(message)["context_tokens"] is None, value
    assert serialize_message(SimpleNamespace(role="assistant", content="", metadata={}))[
        "context_tokens"
    ] is None
