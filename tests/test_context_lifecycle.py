"""One conversation at a time - and a manager that lets go when its space goes.

Three things are pinned here, all of them about memory rather than behaviour:

- the store can answer for one conversation (``read``/``ids``/``stat``) and a
  read after a put sees the put, not the file it has not reached yet;
- a manager over a store keeps no second copy of what it wrote: no ``_encoded``
  JSON of every conversation, no ``_parts`` of one already on disk;
- closing a manager stops its saver thread, its store's writer and its
  ``atexit`` hooks, so a retired space is collectable instead of living until
  the process ends.
"""

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

import core.context
import core.conversation_store
from core.context import ContextManager
from core.conversation_store import ConversationCodec, ConversationStore


@pytest.fixture
def secrets_key():
    return ConversationCodec.from_secrets("test-key-for-lifecycle")


def store_at(tmp_path, codec=None):
    return ConversationStore(tmp_path / "conversations", codec)


def manager_at(tmp_path, codec=None):
    return ContextManager(
        persist_path=str(tmp_path / "conversations.json"),
        store=store_at(tmp_path, codec),
    )


class FakeAtexit:
    """Records what a module registers and unregisters, and nothing else."""

    def __init__(self) -> None:
        self.registered: List[Any] = []
        self.unregistered: List[Any] = []

    def register(self, callback, *args, **kwargs) -> None:
        self.registered.append(callback)

    def unregister(self, callback) -> None:
        self.unregistered.append(callback)


# -- the store: one conversation at a time ------------------------------------


def test_read_sees_a_queued_write_before_it_reaches_the_disk(tmp_path, secrets_key):
    store = store_at(tmp_path, secrets_key)
    store.set_manifest({"active_context_id": None})
    store.put("ctx-1", '{"messages": ["one"]}')
    try:
        # Nothing is on disk yet: the answer comes from the queue.
        assert not (tmp_path / "conversations" / "ctx-1.grc").exists()
        assert store.read("ctx-1") == '{"messages": ["one"]}'

        store.put("ctx-1", '{"messages": ["one", "two"]}')
        assert store.read("ctx-1") == '{"messages": ["one", "two"]}'

        assert store.flush()
        assert store.read("ctx-1") == '{"messages": ["one", "two"]}'
        assert store.read("ctx-unknown") is None
    finally:
        store.close()


def test_a_queued_removal_reads_as_gone(tmp_path):
    store = store_at(tmp_path)
    store.set_manifest({"active_context_id": None})
    store.put("ctx-1", "{}")
    assert store.flush()
    assert store.read("ctx-1") == "{}"

    store.remove("ctx-1")
    try:
        assert store.read("ctx-1") is None  # read after delete: not the old file
        assert store.ids() == set()
        assert store.stat("ctx-1") is None
        assert store.flush()
        assert store.read("ctx-1") is None
    finally:
        store.close()


def test_read_unpacks_a_sealed_conversation(tmp_path, secrets_key):
    store = store_at(tmp_path, secrets_key)
    store.set_manifest({"active_context_id": None})
    store.put("ctx-1", '{"hello": "мир"}')
    assert store.flush()
    (tmp_path / "conversations" / "ctx-1.grc").read_bytes()
    assert b"hello" not in (tmp_path / "conversations" / "ctx-1.grc").read_bytes()
    try:
        assert store.read("ctx-1") == '{"hello": "мир"}'
    finally:
        store.close()


def test_ids_lists_files_and_queued_writes_without_unpacking(tmp_path):
    store = store_at(tmp_path)
    store.set_manifest({"active_context_id": None})
    store.put("ctx-1", "{}")
    assert store.flush()

    store.put("ctx-2", "{}")  # queued, not on disk
    store.remove("ctx-1")  # queued removal
    try:
        assert store.ids() == {"ctx-2"}
        assert not (tmp_path / "conversations" / "ctx-2.grc").exists()
        assert store.flush()
        assert store.ids() == {"ctx-2"}
    finally:
        store.close()


def test_stat_tells_an_unwritten_conversation_from_a_written_one(tmp_path):
    store = store_at(tmp_path)
    store.set_manifest({"active_context_id": None})
    try:
        assert store.stat("ctx-1") is None
        store.put("ctx-1", "{}")
        assert store.flush()
        size, mtime_ns = store.stat("ctx-1")
        assert size > 0 and isinstance(mtime_ns, int)
        assert store.stat("ctx-unknown") is None
    finally:
        store.close()


def test_closing_the_store_takes_its_exit_hook_off(tmp_path, monkeypatch):
    fake = FakeAtexit()
    monkeypatch.setattr(core.conversation_store, "atexit", fake)
    store = store_at(tmp_path)
    store.put("ctx-1", "{}")
    assert len(fake.registered) == 1
    try:
        store.close()
    finally:
        pass
    assert fake.unregistered == fake.registered
    assert store._atexit_cb is None


def test_closing_the_store_twice_keeps_the_hook_off(tmp_path, monkeypatch):
    fake = FakeAtexit()
    monkeypatch.setattr(core.conversation_store, "atexit", fake)
    store = store_at(tmp_path)
    store.put("ctx-1", "{}")
    store.close()
    store.close()
    assert fake.unregistered == fake.registered  # unregistered once, not twice


# -- the manager: no second copy of the corpus --------------------------------


def test_a_stored_conversation_keeps_no_encoded_copy_in_memory(tmp_path):
    manager = manager_at(tmp_path)
    try:
        context_id = manager.start_new_context()
        manager.append_message_to(context_id, "user", "hello")
        manager.save(strict=True)

        # No whole-JSON copy of the corpus, and no encoded parts but the few
        # hot ones (MAX_ENCODED_PARTS): the file is the copy.
        assert manager._encoded == {}
        assert len(manager._parts) <= core.context.MAX_ENCODED_PARTS

        # And a manager that loaded the store does not cache the files either.
        reloaded = manager_at(tmp_path)
        try:
            assert context_id in reloaded._contexts
            assert reloaded._encoded == {}
            assert reloaded._parts == {}
            assert [m.content for m in reloaded.conversation_view(context_id)["messages"]] == ["hello"]
        finally:
            reloaded.close()
    finally:
        manager.close()


def test_the_encoded_parts_of_old_conversations_are_let_go(tmp_path):
    manager = manager_at(tmp_path)
    try:
        kept = []
        for index in range(core.context.MAX_ENCODED_PARTS + 2):
            context_id = manager.start_new_context()
            manager.append_message_to(context_id, "user", f"chat {index}")
            manager.save(strict=True)
            kept.append(context_id)

        # Bounded: only the most recently written conversations keep their parts.
        assert len(manager._parts) == core.context.MAX_ENCODED_PARTS
        assert set(manager._parts) == set(kept[-core.context.MAX_ENCODED_PARTS:])
        assert manager._encoded == {}
    finally:
        manager.close()


def test_a_conversation_that_changed_during_the_write_is_not_forgotten(tmp_path):
    manager = manager_at(tmp_path)
    try:
        context_id = manager.start_new_context()
        manager.append_message_to(context_id, "user", "first")
        manager.save(strict=True)
        # A write captured at an older version does not settle the newer one.
        with manager._parts_lock:
            version = manager._versions[context_id]
            manager._parts[context_id] = {"metadata": "{}"}
        manager._settle_parts(context_id, version - 1)
        assert manager._versions[context_id] == version
        manager._settle_parts(context_id, version)
        assert manager._versions[context_id] == version + 1
    finally:
        manager.close()


# -- closing a manager --------------------------------------------------------


def test_close_stops_the_saver_and_the_writer_and_frees_the_maps(tmp_path, monkeypatch):
    fake = FakeAtexit()
    monkeypatch.setattr(core.context, "atexit", fake)
    monkeypatch.setattr(core.conversation_store, "atexit", fake)

    manager = manager_at(tmp_path)
    store = manager.store
    context_id = manager.start_new_context()
    manager.append_message_to(context_id, "user", "keep me")
    saver = manager._saver
    writer = store._thread
    assert saver is not None and saver.is_alive()
    assert writer is not None and writer.is_alive()

    manager.close()

    assert not saver.is_alive()
    assert not writer.is_alive()
    assert fake.unregistered == fake.registered
    assert fake.registered, "the exit hooks were registered before close"
    assert manager._contexts == {}
    assert manager._parts == {} and manager._encoded == {}
    assert manager._dirty == set()
    assert manager._atexit_cb is None

    # What the turns wrote last is on disk, not lost with the manager.
    reopened = manager_at(tmp_path)
    try:
        assert [m.content for m in reopened.conversation_view(context_id)["messages"]] == ["keep me"]
    finally:
        reopened.close()


def test_close_is_idempotent_and_writes_nothing_afterwards(tmp_path, monkeypatch):
    fake = FakeAtexit()
    monkeypatch.setattr(core.context, "atexit", fake)
    manager = manager_at(tmp_path)
    context_id = manager.start_new_context()
    manager.append_message_to(context_id, "user", "once")
    manager.close()
    manager.close()

    assert fake.unregistered == fake.registered
    assert manager._closed
    # A late change is dropped instead of waking a writer whose store is closed.
    manager.append_message_to(context_id, "user", "too late")
    assert manager._saver is None or not manager._saver.is_alive()


def test_close_without_persistence_is_harmless():
    manager = ContextManager()
    manager.start_new_context()
    manager.close()
    assert manager._closed


# -- a retired space closes its manager ---------------------------------------


class FakeTurnBoard:
    async def close(self) -> None:
        return None


class FakeRegistry:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_a_space_closes_its_context_manager(tmp_path, monkeypatch):
    from web_chat.space import UserSpace

    manager = manager_at(tmp_path)
    context_id = manager.start_new_context()
    manager.append_message_to(context_id, "user", "the space is going")

    space: Dict[str, Any] = {
        "user_id": "u1",
        "turns": FakeTurnBoard(),
        "conversations": manager,
        "_background": set(),
        "_chosen": {},
        "_chat_runtimes": {},
        "_runtime_used": {},
        "registry": FakeRegistry(),
        "container_id": None,
        "_container_manager": None,
    }

    await UserSpace.close(SimpleNamespace(**space))

    assert manager._closed
    assert space["registry"].closed
    assert manager._saver is None or not manager._saver.is_alive()
    assert manager._contexts == {}


@pytest.mark.asyncio
async def test_retiring_a_space_returns_the_freed_heap(monkeypatch):
    import web_chat.spaces as spaces

    trimmed = []
    monkeypatch.setattr(spaces, "release_memory", lambda: trimmed.append(True))

    class Space:
        user_id = "u1"
        idle = True

        async def close(self) -> None:
            return None

    pool = spaces.SpacePool(lambda user_id: Space())
    async with pool.use("u1"):
        pass
    await pool.close()
    assert trimmed, "closing the pool's spaces asks for the heap back"


def test_release_memory_is_safe_where_there_is_no_glibc(monkeypatch):
    import web_chat.spaces as spaces

    monkeypatch.setattr(spaces, "_malloc_trim_known", True)
    monkeypatch.setattr(spaces, "_malloc_trim", None)
    assert spaces.release_memory() is None
