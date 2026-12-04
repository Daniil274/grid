"""A project's notes used to be pushed into a new chat as an automatic seed.

That auto-seed is gone (prj-fd2a1edf-5k). A seed left in a stored chat is
recognized strictly by its metadata - ``type`` "context_seed" and a
``source_id`` of ``project:<id>`` - never by its words. Every reader that would
show the stored message to someone has to leave it out: the page, the model's
history, the search index, an export, a published snapshot and the tail a
Continue copies. A Continue's own seed names the source chat instead, so it is
not matched and manual transfers keep working.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.context import ContextManager
from core.interruption import (
    CONTEXT_SEED_TYPE,
    is_legacy_project_context_seed,
)
from schemas.schemas import ContextMessage
from web_chat.export import document_of, snapshot_of
from web_chat.project_shares import build_public_project_chat_snapshot
from web_chat.views import conversation_title


def project_seed(text: str = "Project context: Launch\n\nShip on Monday") -> dict:
    return {"type": CONTEXT_SEED_TYPE, "source_id": "project:prj-1", "source_title": "Launch"}


def continue_seed(source: str) -> dict:
    return {"type": CONTEXT_SEED_TYPE, "source_id": source, "source_title": "Earlier chat"}


# -- the predicate ------------------------------------------------------------------


def test_only_a_project_notes_seed_is_matched():
    assert is_legacy_project_context_seed(project_seed()) is True
    assert is_legacy_project_context_seed({"type": CONTEXT_SEED_TYPE, "source_id": "ctx-source"}) is False
    assert is_legacy_project_context_seed({"type": "user_input", "source_id": "project:prj-1"}) is False
    assert is_legacy_project_context_seed({"type": CONTEXT_SEED_TYPE}) is False
    assert is_legacy_project_context_seed(SimpleNamespace(metadata=project_seed())) is True
    assert is_legacy_project_context_seed(SimpleNamespace(metadata=None)) is False


def test_the_words_are_not_the_marker():
    """A user may type the same words; only the metadata says where it came from."""
    typed = {"type": "user_input", "source_id": "project:prj-1"}
    assert is_legacy_project_context_seed(typed) is False
    assert is_legacy_project_context_seed({"content": "Project context: Launch"}) is False


# -- the model's history ------------------------------------------------------------


def test_the_model_history_does_not_read_a_legacy_seed():
    manager = ContextManager(max_history=50)
    context_id = manager.start_new_context()
    manager.append_message_to(
        context_id, "user", "Project context: Launch\n\nShip on Monday", project_seed()
    )
    manager.append_message_to(context_id, "user", "a real question", {"type": "user_input"})
    manager.append_message_to(context_id, "assistant", "a real answer", {"type": "assistant"})

    history = manager.get_conversation_history_as_sdk_messages(context_id=context_id)
    assert [item["content"] for item in history] == ["a real question", "a real answer"]


def test_a_continue_seed_still_reaches_the_model():
    manager = ContextManager(max_history=50)
    context_id = manager.start_new_context()
    manager.append_message_to(context_id, "user", "Continuing from the earlier chat.", continue_seed("ctx-old"))
    assert is_legacy_project_context_seed(manager.conversation_view(context_id)["messages"][0]) is False
    history = manager.get_conversation_history_as_sdk_messages(context_id=context_id)
    assert history == [{"role": "user", "content": "Continuing from the earlier chat."}]


# -- search -------------------------------------------------------------------------


def _catalog_manager(tmp_path):
    from core.conversation_store import ConversationStore

    return ContextManager(
        persist_path=str(tmp_path / "conversations.json"),
        store=ConversationStore(tmp_path / "conversations"),
        create_initial_context=False,
    )


def test_search_does_not_find_a_chat_by_its_legacy_seed(tmp_path):
    manager = _catalog_manager(tmp_path)
    context_id = manager.start_new_context()
    manager.append_message_to(
        context_id, "user", "Project context: Launch\n\nUnmistakable note words", project_seed()
    )
    manager.append_message_to(context_id, "user", "a real question", {"type": "user_input"})
    manager.update_context_metadata(context_id, {"title": "A chat"})
    manager.save(strict=True)
    manager.close()

    reopened = _catalog_manager(tmp_path)
    try:
        assert reopened.search_conversations("Unmistakable") == []
        # The real message and the title still find it.
        assert [row["id"] for row in reopened.search_conversations("a real question")] == [context_id]
        assert [row["id"] for row in reopened.search_conversations("A chat")] == [context_id]
        # Nor does the rail's preview show the seed.
        row = reopened.conversation_summary(context_id)
        assert [message.content for message in row["messages"]] == ["a real question"]
        assert row["visible_count"] == 1
    finally:
        reopened.close()


def _old_catalog_row(tmp_path, context_id, seed_text, *, marker=None, version=0):
    """Rewrite the catalog row the way a build before version 2 left it."""
    import json
    import sqlite3

    from core.conversation_catalog import catalog_path
    from core.conversation_store import ConversationStore

    size, mtime_ns = ConversationStore(tmp_path / "conversations").stat(context_id)
    first = {"role": "user", "content": seed_text, "timestamp": "2026-12-04T10:00:00"}
    if marker:
        first.update(marker)
    path = catalog_path(tmp_path / "conversations")
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE chats SET first_user = ?, visible_count = 2, text = ?, size = ?, mtime_ns = ?"
            " WHERE context_id = ?",
            (json.dumps(first), f"a real question\n{seed_text}", size, mtime_ns, context_id),
        )
        try:
            db.execute(
                "UPDATE chats_fts SET body = ? WHERE context_id = ?", (f"a real question\n{seed_text}", context_id)
            )
        except sqlite3.OperationalError:
            pass  # a SQLite without FTS5: the text column is what search reads
        db.execute(f"PRAGMA user_version = {int(version)}")


def _seed_and_question(tmp_path):
    manager = _catalog_manager(tmp_path)
    context_id = manager.start_new_context()
    seed_text = "Project context: Launch\n\nUnmistakable note words"
    manager.append_message_to(context_id, "user", seed_text, project_seed())
    manager.append_message_to(context_id, "user", "a real question", {"type": "user_input"})
    manager.save(strict=True)
    manager.close()
    return context_id, seed_text


def test_an_old_catalog_row_is_reindexed_once_and_the_seed_leaves_it(tmp_path, monkeypatch):
    """A row an older build wrote still has the seed; it is cleared before a read."""
    context_id, seed_text = _seed_and_question(tmp_path)
    _old_catalog_row(tmp_path, context_id, seed_text)

    reopened = _catalog_manager(tmp_path)
    try:
        # The first read after the open already sees no seed.
        assert reopened.search_conversations("Unmistakable") == []
        row = reopened.conversation_summary(context_id)
        assert [message.content for message in row["messages"]] == ["a real question"]
        assert row["visible_count"] == 1
    finally:
        reopened.close()

    reads = []

    def count(self, context_id):
        reads.append(context_id)
        raise AssertionError("an up-to-date catalog must not be rebuilt")

    from core.conversation_store import ConversationStore

    monkeypatch.setattr(ConversationStore, "read", count)
    again = _catalog_manager(tmp_path)
    try:
        assert again.search_conversations("Unmistakable") == []
        assert [m.content for m in again.conversation_summary(context_id)["messages"]] == ["a real question"]
        assert reads == []
    finally:
        monkeypatch.undo()  # closing an inspect-mode manager saves, and that reads
        again.close()


def test_a_cold_row_marks_its_first_words_so_a_seed_is_not_shown(tmp_path, monkeypatch):
    """The row keeps type/source_id: a seed preview is hidden without reading the chat."""
    context_id, seed_text = _seed_and_question(tmp_path)
    _old_catalog_row(tmp_path, context_id, seed_text, marker=project_seed(), version=2)

    reads = []

    def count(self, context_id):
        reads.append(context_id)
        raise AssertionError("a stamped row must not be read")

    from core.conversation_store import ConversationStore

    monkeypatch.setattr(ConversationStore, "read", count)
    manager = _catalog_manager(tmp_path)
    try:
        assert manager.conversation_summary(context_id)["messages"] == []
        assert reads == []
    finally:
        monkeypatch.undo()
        manager.close()


def test_the_catalog_migration_keeps_the_conversation_itself(tmp_path):
    """Only the derived index is rewritten; the chat is not touched."""
    context_id, seed_text = _seed_and_question(tmp_path)
    _old_catalog_row(tmp_path, context_id, seed_text)

    manager = _catalog_manager(tmp_path)
    try:
        view = manager.conversation_view(context_id)
        assert [message.content for message in view["messages"]] == [seed_text, "a real question"]
    finally:
        manager.close()


# -- the daily digest and a review's evidence ---------------------------------------


def test_the_daily_digest_does_not_make_an_episode_of_a_legacy_seed():
    from web_chat.digest import collect

    manager = ContextManager(max_history=50)
    context_id = manager.start_new_context()
    manager.append_message_to(context_id, "user", "Project context: Launch\n\nShip on Monday", project_seed())
    manager.append_message_to(context_id, "user", "a real question", {"type": "user_input"})
    space = SimpleNamespace(
        context_manager=lambda: manager,
        project_store=SimpleNamespace(list=list),
    )

    episodes, coverage = collect(space)
    assert [episode.text for episode in episodes] == ["a real question"]
    assert coverage["excluded_non_dialogue_messages"] == 1


def test_a_reviews_evidence_leaves_a_legacy_seed_out(tmp_path):
    from tests.test_review import Space
    from web_chat.review.evidence import collect as collect_evidence
    from web_chat.review.redact import Redactor

    space = Space(tmp_path)
    space.say("user", "Project context: Launch\n\nShip on Monday", **project_seed())
    space.say("user", "a real question", type="user_input")
    answer = space.say("assistant", "a real answer", agent="coder")

    found = collect_evidence(space, space.context_id, answer, redactor=Redactor({}))
    assert [item["content"] for item in found["conversation"]["messages"]] == ["a real question", "a real answer"]


# -- export and a published snapshot ------------------------------------------------


def _message(role: str, text: str, **metadata) -> ContextMessage:
    return ContextMessage(role=role, content=text, timestamp="2026-12-04T10:00:00", metadata=metadata)


def _view(*messages: ContextMessage) -> dict:
    return {
        "id": "ctx-1",
        "messages": list(messages),
        "metadata": {"title": "A chat", "agent_key": "coder"},
        "updated_at": "2026-12-04T10:00:00",
    }


def test_an_export_and_a_snapshot_leave_the_legacy_seed_out():
    view = _view(
        _message("user", "Project context: Launch\n\nShip on Monday", **project_seed()),
        _message("user", "a real question", type="user_input"),
        _message("assistant", "a real answer", type="assistant"),
    )
    document = document_of(view)
    assert [item.text for item in document.messages] == ["a real question", "a real answer"]

    _, snapshot = snapshot_of(view)
    assert [item["content"] for item in snapshot["messages"]] == ["a real question", "a real answer"]


def test_a_seed_is_not_the_chats_name():
    view = _view(
        _message("user", "Project context: Launch\n\nShip on Monday", **project_seed()),
        _message("user", "a real question", type="user_input"),
    )
    view["metadata"]["title"] = "New chat"
    assert conversation_title(view) == "a real question"


def test_a_public_project_chat_leaves_the_legacy_seed_out():
    manager = ContextManager(max_history=50)
    context_id = manager.start_new_context()
    manager.append_message_to(
        context_id, "user", "Project context: Launch\n\nShip on Monday", project_seed()
    )
    manager.append_message_to(context_id, "user", "a real question", {"type": "user_input"})
    manager.append_message_to(context_id, "assistant", "a real answer", {"type": "assistant"})
    space = SimpleNamespace(conversations=manager)

    snapshot = build_public_project_chat_snapshot(space, context_id, "a" * 24)
    assert snapshot is not None
    assert [item["content"] for item in snapshot["messages"]] == ["a real question", "a real answer"]


# -- the page -----------------------------------------------------------------------


@pytest.fixture
def space(tmp_path):
    from tests.test_web_ui_routes import _DummySpace

    dummy = _DummySpace()
    manager = ContextManager(persist_path=str(tmp_path / "conversations.json"))
    dummy._context_manager = manager
    dummy.conversations_path = tmp_path / "conversations.json"

    def update(context_id, **updates):
        manager.update_context_metadata(context_id, {k: v for k, v in updates.items() if v is not None})

    dummy.update_conversation_metadata = update
    return dummy


def test_the_page_does_not_render_a_legacy_seed(space):
    from fastapi.testclient import TestClient

    from tests.test_web_ui_routes import _server

    manager = space.context_manager()
    context_id = manager.start_new_context()
    manager.update_context_metadata(context_id, {"created_by_web": True, "title": "A chat"})
    manager.append_message_to(
        context_id, "user", "Project context: Launch\n\nShip on Monday", project_seed()
    )
    manager.append_message_to(context_id, "user", "a real question", {"type": "user_input", "message_id": "m2"})
    manager.append_message_to(
        context_id, "assistant", "a real answer", {"type": "assistant", "message_id": "m3"}
    )

    client = TestClient(_server(space).app, headers={"Origin": "http://testserver"})
    body = client.get(f"/api/chat/conversations/{context_id}").json()
    assert [message["content"] for message in body["messages"]] == ["a real question", "a real answer"]
