import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from core import revisions
from core.context import ContextManager
from core.conversation_store import ConversationStore
from schemas import AgentExecution


@pytest.fixture
def store(tmp_path):
    store = ConversationStore(tmp_path / 'conversations')
    yield store
    store.close()


def manager_for(store):
    return ContextManager(max_history=2, store=store, create_initial_context=False)


def record(i):
    return AgentExecution(agent_name='agent', input_message=str(i), start_time=i,
                          turn_id=f'turn-{i}', tools_used=['tool'], token_usage={'input_tokens': i})


def test_full_history_and_execution_metadata_survive_restart(store):
    manager = manager_for(store)
    chat = manager.create_context()
    for i in range(6):
        manager.add_message('user', f'message {i}', {'marker': i}, context_id=chat)
        manager.add_execution(record(i), context_id=chat)
    manager.save(strict=True)
    reopened = manager_for(store)
    with reopened.bound(chat):
        assert [m['metadata']['marker'] for m in reopened.get_conversation_history()] == list(range(6))
        assert [m['content'] for m in reopened.get_conversation_history_as_sdk_messages()] == [
            'message 4', 'message 5',
        ]
        assert reopened.get_recent_executions(limit=6) == [record(i) for i in range(6)]


def test_model_window_does_not_limit_browser_export_or_fork(store):
    from web_chat.export import document_markdown, document_of
    from web_chat.views import serialize_message

    manager = manager_for(store)
    chat = manager.create_context()
    contents = [f'turn {i}' for i in range(6)]
    for text in contents:
        manager.add_message('user', text, context_id=chat)
    manager.save(strict=True)
    reopened = manager_for(store)

    view = reopened.conversation_view(chat)
    assert [serialize_message(m)['content'] for m in view['messages']] == contents
    markdown = document_markdown(document_of(view))
    assert all(text in markdown for text in contents)

    # Cut at an old turn outside the current two-message model window.
    fork = reopened.copy_context(chat, 3)
    assert [m.content for m in reopened.conversation_view(fork)['messages']] == contents[:3]
    assert [m.content for m in reopened.conversation_view(chat)['messages']] == contents


def test_revision_durable_wait_holds_no_shared_manager_lock(store, monkeypatch):
    manager = manager_for(store)
    a = manager.create_context()
    b = manager.create_context()
    manager.save(strict=True)
    manifest = revisions.build_manifest(a, revisions.environment_of(None))
    entered, release = Event(), Event()
    sync = store._sync_directory

    def pause():
        entered.set()
        assert release.wait(10)
        sync()

    monkeypatch.setattr(store, '_sync_directory', pause)

    def write_during_checkpoint():
        assert manager.revision_manifest(a) is None
        manager.add_message('user', 'parallel chat', context_id=b)
        manager.add_message('user', 'same chat', context_id=a)
        manager.add_execution(record(1), context_id=a)

    with ThreadPoolExecutor(max_workers=2) as workers:
        pin = workers.submit(manager.pin_revision, a, manifest)
        try:
            assert entered.wait(5)
            workers.submit(write_during_checkpoint).result(timeout=3)
            assert not pin.done()
        finally:
            release.set()
        assert pin.result(timeout=5)
    assert manager_for(store).revision_manifest(a) == manifest
    manager.save(strict=True)
    reopened = manager_for(store)
    with reopened.bound(a):
        assert reopened.get_last_user_message() == 'same chat'
        assert reopened.get_recent_executions() == [record(1)]
    with reopened.bound(b):
        assert reopened.get_last_user_message() == 'parallel chat'


def test_checkpoint_finishes_before_unrelated_queued_writes(store, monkeypatch):
    busy, release_busy, backlog, release_backlog = (Event() for _ in range(4))
    write = store._write

    def pause(path, data):
        if path == store.path_of('busy'):
            busy.set()
            assert release_busy.wait(10)
        if path == store.path_of('backlog'):
            backlog.set()
            assert release_backlog.wait(10)
        write(path, data)

    monkeypatch.setattr(store, '_write', pause)
    try:
        store.put('busy', '{}')
        assert busy.wait(5)
        store.put('backlog', '{}')
        store.put('target', '{"old": true}')
        done = store.checkpoint('target', '{"new": true}', {'version': 1})
        release_busy.set()
        assert backlog.wait(5)
        done.result(timeout=1)
        assert store.read_all()[1]['target'] == '{"new": true}'
    finally:
        release_busy.set()
        release_backlog.set()
    assert store.flush()
    assert store.read_all()[1]['target'] == '{"new": true}'


@pytest.mark.skipif(os.name != 'posix', reason='directory fsync is POSIX-only')
def test_checkpoint_syncs_new_store_ancestry_after_ordinary_write(tmp_path, monkeypatch):
    parent = tmp_path / 'logs'
    store = ConversationStore(parent / 'conversations')
    synced = []
    fsync = store._fsync_directory

    def track(path):
        fsync(path)
        synced.append(path)

    monkeypatch.setattr(store, '_fsync_directory', track)
    try:
        store.put('ordinary', '{}')
        assert store.flush()
        assert not synced
        store.checkpoint('target', '{}', {'version': 1}).result(timeout=5)
        assert synced == [store.directory, parent, tmp_path]
        synced.clear()
        assert store.flush(durable=True)
        assert synced == [store.directory]
    finally:
        store.close()


def test_failed_revision_checkpoint_keeps_previous_pin(store, monkeypatch):
    manager = manager_for(store)
    chat = manager.create_context()
    original = revisions.build_manifest(chat, revisions.environment_of(None))
    assert manager.pin_revision(chat, original)
    proposed = {**original, 'grid_version': 'test-version'}
    del proposed['digest']
    proposed['digest'] = revisions.digest_of(proposed)

    def fail():
        raise OSError('test fsync failure after replace')

    with monkeypatch.context() as patch:
        patch.setattr(store, '_sync_directory', fail)
        with pytest.raises(OSError, match='test fsync failure'):
            manager.repin_revision(chat, proposed, code='upgrade', expected_digest=original['digest'])
    assert manager.revision_manifest(chat) == original
    assert manager.revision_history(chat) == []
    manager.save(strict=True)
    assert manager_for(store).revision_manifest(chat) == original
    assert manager.repin_revision(chat, proposed, code='upgrade', expected_digest=original['digest'])
    reopened = manager_for(store)
    assert reopened.revision_manifest(chat) == proposed
    assert [entry['manifest'] for entry in reopened.revision_history(chat)] == [original]
