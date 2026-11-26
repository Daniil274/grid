"""The chat catalog: the list answers without parsing every conversation.

A space of a few hundred chats is gigabytes if every message object is parsed at
start. The catalog holds each chat's row - full metadata, exact counts, its first
user message - and the conversations are read one at a time, whole, when opened.
Nothing is shortened.
"""

import gc
import threading
import weakref

from core.context import ContextManager
from core.conversation_store import ConversationStore


def manager_at(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    return ContextManager(
        persist_path=str(tmp_path / "conversations.json"),
        store=store,
        create_initial_context=False,
    )


def seed(tmp_path, chats=3):
    manager = manager_at(tmp_path)
    ids = []
    for index in range(chats):
        context_id = manager.start_new_context()
        manager.append_message_to(context_id, "user", f"question {index}")
        manager.append_message_to(context_id, "assistant", f"answer {index}")
        manager.update_context_metadata(context_id, {"title": f"Chat {index}"})
        ids.append(context_id)
    manager.save(strict=True)
    manager.close()
    return ids


def test_a_start_parses_no_conversation_and_the_list_is_complete(tmp_path):
    ids = seed(tmp_path)

    manager = manager_at(tmp_path)
    try:
        # Nothing is parsed: the rows come from the catalog on disk.
        assert manager._hot_buckets() == {}
        assert len(manager._contexts) == len(ids)

        rows = {row["id"]: row for row in manager.conversation_rows()}
        assert set(rows) == set(ids)
        for index, context_id in enumerate(ids):
            row = rows[context_id]
            assert row["message_count"] == 2
            assert row["visible_count"] == 2
            # The metadata is the chat's own, not a trimmed copy of it.
            assert row["metadata"]["title"] == f"Chat {index}"
            assert row["messages"][0].content == f"question {index}"
    finally:
        manager.close()


def test_opening_a_chat_reads_that_chat_whole(tmp_path):
    ids = seed(tmp_path)
    manager = manager_at(tmp_path)
    try:
        view = manager.conversation_view(ids[1])
        assert [message.content for message in view["messages"]] == ["question 1", "answer 1"]
        # Only the opened chat is parsed.
        assert list(manager._hot_buckets()) == [ids[1]]
        assert manager.get_context_metadata(ids[1])["title"] == "Chat 1"
    finally:
        manager.close()


def test_a_change_reaches_the_catalog_and_the_next_start_reads_it(tmp_path):
    ids = seed(tmp_path)
    manager = manager_at(tmp_path)
    manager.append_message_to(ids[0], "user", "a third one")
    manager.update_context_metadata(ids[0], {"title": "Renamed"})
    manager.save(strict=True)
    manager.close()

    again = manager_at(tmp_path)
    try:
        row = again.conversation_summary(ids[0])
        assert row["message_count"] == 3
        assert row["metadata"]["title"] == "Renamed"
    finally:
        again.close()


def test_an_up_to_date_catalog_reads_no_file_at_start(tmp_path, monkeypatch):
    ids = seed(tmp_path)
    # A first start indexes whatever the writer had not stamped yet.
    manager_at(tmp_path).close()

    def refuse(*args, **kwargs):
        raise AssertionError("a start with an up-to-date catalog must not read a conversation")

    monkeypatch.setattr(ConversationStore, "read_one", refuse)
    manager = manager_at(tmp_path)
    try:
        assert {row["id"] for row in manager.conversation_rows()} == set(ids)
    finally:
        manager.close()


def test_a_deleted_chat_is_not_resurrected_by_a_read(tmp_path):
    ids = seed(tmp_path)
    manager = manager_at(tmp_path)
    try:
        assert manager.delete_context(ids[0]) is True
        assert manager.conversation_view(ids[0]) is None
        assert ids[0] not in {row["id"] for row in manager.conversation_rows()}
        manager.save(strict=True)
        assert ids[0] not in {row["id"] for row in manager.conversation_rows()}
    finally:
        manager.close()
    assert ids[0] not in {row["id"] for row in manager_at(tmp_path).conversation_rows()}


def test_close_stops_the_saver_so_a_retired_space_leaves_memory(tmp_path):
    ids = seed(tmp_path)
    manager = manager_at(tmp_path)
    manager.append_message_to(ids[0], "user", "one more")
    manager.save(strict=True)  # starts the saver
    saver = manager._saver
    assert saver is not None and saver.is_alive()
    reference = weakref.ref(manager)
    manager.close()
    assert not saver.is_alive(), "the saver of a closed manager must end"
    del manager
    gc.collect()
    assert reference() is None, "a closed manager must be collectable"


def test_the_list_its_metadata_and_its_open_branch_read_no_chat(tmp_path, monkeypatch):
    """What a chat list asks of a row must never parse the chat behind it.

    The list asks for every chat's metadata and for the branch it opens; asking
    the parsed conversations made one list request read every cold chat of the
    space, which is why the panel crawled and its lock timed out.
    """
    ids = seed(tmp_path)
    manager_at(tmp_path).close()  # an up-to-date catalog: a start reads no chat

    def refuse(*args, **kwargs):
        raise AssertionError("a row, a metadata copy and an open branch must not read a conversation")

    monkeypatch.setattr(ConversationStore, "read_one", refuse)
    manager = manager_at(tmp_path)
    try:
        rows = manager.conversation_rows()
        assert {row["id"] for row in rows} == set(ids)
        for row in rows:
            assert manager.open_branch(row["id"]) == row["id"]
            assert manager.get_context_metadata(row["id"])["title"] == row["metadata"]["title"]
            assert manager.get_metadata("title", context_id=row["id"]) == row["metadata"]["title"]
        assert manager.get_all_metadata(context_id=rows[0]["id"])["title"]
        assert manager._hot_buckets() == {}, "the list left every chat cold"
    finally:
        manager.close()


def test_the_open_branch_of_a_branch_is_the_root_s_active_branch(tmp_path):
    ids = seed(tmp_path)
    root, branch = ids[0], ids[1]
    manager = manager_at(tmp_path)
    try:
        manager.update_context_metadata(branch, {"branch_root": root})
        manager.update_context_metadata(root, {"active_branch": branch})
        assert manager.open_branch(root) == branch
        assert manager.open_branch(branch) == branch
        # A branch id that no longer exists falls back to the conversation.
        manager.update_context_metadata(root, {"active_branch": "ctx-gone"})
        assert manager.open_branch(root) == root
    finally:
        manager.close()


def test_a_chat_let_go_of_memory_opens_whole_again(tmp_path):
    """Eviction is not a loss: the chat comes back from its file, message for message."""
    ids = seed(tmp_path)
    manager = manager_at(tmp_path)
    try:
        assert manager.conversation_view(ids[0])["messages"]
        assert ids[0] in manager._hot_buckets()

        assert ids[0] in manager.evict(limit=0, idle_seconds=0)
        assert ids[0] not in manager._hot_buckets()
        row = manager.conversation_summary(ids[0])
        assert row["cold"] is True
        assert row["message_count"] == 2

        again = manager.conversation_view(ids[0])
        assert [message.content for message in again["messages"]] == ["question 0", "answer 0"]
    finally:
        manager.close()


def test_a_chat_a_turn_holds_is_never_let_go(tmp_path):
    ids = seed(tmp_path)
    manager = manager_at(tmp_path)
    try:
        manager.conversation_view(ids[0])
        assert manager.evict(limit=0, idle_seconds=0, busy=lambda context_id: context_id == ids[0]) == []
        assert ids[0] in manager._hot_buckets()
    finally:
        manager.close()


def test_a_chat_with_a_change_not_yet_written_stays(tmp_path):
    """The bucket of an unwritten change is the only copy of it: it must not go."""
    ids = seed(tmp_path)
    manager = manager_at(tmp_path)
    try:
        manager.conversation_view(ids[0])
        # What _mark_changed records; the write itself would race the assertion.
        with manager._lock:
            manager._dirty.add(ids[0])
        assert manager.evict(limit=0, idle_seconds=0) == []
        assert ids[0] in manager._hot_buckets()
    finally:
        manager.close()


def test_the_hot_limit_lets_go_of_the_least_recently_used(tmp_path):
    ids = seed(tmp_path, chats=4)
    manager = manager_at(tmp_path)
    try:
        for context_id in ids[:3]:
            manager.conversation_view(context_id)
        assert list(manager._hot_buckets()) == ids[:3]

        assert manager.evict(limit=1) == ids[:2]
        assert list(manager._hot_buckets()) == [ids[2]]
        assert manager.conversation_summary(ids[0])["cold"] is True
    finally:
        manager.close()


def test_search_finds_a_chat_by_its_first_words_without_reading_it(tmp_path, monkeypatch):
    """Finding a chat reads the catalog's index, not the conversations."""
    ids = seed(tmp_path)
    manager_at(tmp_path).close()  # an up-to-date catalog: a start reads no chat

    def refuse(*args, **kwargs):
        raise AssertionError("a search over the catalog must not read a conversation")

    monkeypatch.setattr(ConversationStore, "read_one", refuse)
    manager = manager_at(tmp_path)
    try:
        found = manager.search_conversations("question 1")
        assert [row["id"] for row in found] == [ids[1]]
        assert found[0]["messages"][0].content == "question 1"
        assert manager._hot_buckets() == {}
    finally:
        manager.close()
