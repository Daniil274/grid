"""Гарантии сохранения памяти чатов: профили, компакция, embeddings, выгрузка."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from core.compact import AutoCompactTrackingState, CompactMessage
from core.config.config import Config
from core.context import ContextManager
from core.factory.sessions import SessionUpkeep
from schemas import CompactConfig, MemoryConfig
from web_chat.space import UserSpace


def _host_config(tmp_path, **options):
    config = Config.__new__(Config)
    config._config = SimpleNamespace(memory=MemoryConfig(**options))
    config.get_working_directory = lambda: str(tmp_path)
    config.get_config_directory = lambda: str(tmp_path)
    return config


def test_sync_model_profiles_reapplies_inherited_memory_after_reload():
    events: list[tuple[str, str]] = []

    class Cfg:
        def __init__(self, name: str):
            self.name = name
            self.memory_inherited = name == "base"

        def reload(self) -> None:
            events.append(("reload", self.name))
            self.memory_inherited = False

    class Factory:
        config = Cfg("system")

    class Space:
        config = Cfg("base")

        def _built_factories(self):
            return [("system", Factory())]

        def _attach_model_profiles(self, cfg) -> None:
            events.append(("attach", cfg.name))

        def _inherit_memory(self, cfg, system_key) -> None:
            events.append(("inherit", cfg.name))
            cfg.memory_inherited = True

        sync_model_profiles = UserSpace.sync_model_profiles

    space = Space()
    space.sync_model_profiles()
    assert events == [
        ("attach", "base"), ("reload", "base"), ("inherit", "base"),
        ("attach", "system"), ("reload", "system"), ("inherit", "system"),
    ]
    assert Factory.config.memory_inherited is True


@pytest.mark.asyncio
async def test_compaction_restores_session_when_add_items_fails_after_clear(tmp_path):
    upkeep = SessionUpkeep()
    upkeep.config = _host_config(tmp_path, enabled=True, extract_with_model=False)
    upkeep.compact_config = CompactConfig()
    upkeep._compact_tracking = AutoCompactTrackingState()
    upkeep.models = SimpleNamespace(
        context_window=lambda key: 10000,
        compact_request=lambda key: (object(), "model", False),
        compact_threshold=lambda key, cfg: 100_000,
    )
    original = [{"role": "user", "content": "Decision: preserve original fact"}]
    session = SimpleNamespace(
        get_items=AsyncMock(return_value=original),
        clear_session=AsyncMock(),
        add_items=AsyncMock(side_effect=[RuntimeError("write failed"), None]),
    )
    upkeep._get_agent_session = lambda *args: session
    upkeep._bump_session_epoch = Mock()
    upkeep.context_manager = SimpleNamespace(append_message_to=Mock())
    maintenance = SessionUpkeep()
    maintenance.get_memory_manager = lambda: Mock()
    upkeep.sync_memory_from_context = Mock(return_value=[])
    result = SimpleNamespace(
        success=lambda: True,
        summary_messages=[CompactMessage(role="user", content="summary")],
    )
    with patch(
        "core.factory.sessions.compact_conversation", new=AsyncMock(return_value=result)
    ):
        assert await upkeep.compact_session("agent", "ctx", force=True) is None
    # Первая запись упала, после чего прежняя история возвращена в сессию.
    assert session.add_items.await_args_list[-1].args == (original,)
    assert upkeep.context_manager.append_message_to.call_count == 0
    assert upkeep._bump_session_epoch.call_count == 0


@pytest.mark.asyncio
async def test_summarize_restores_session_when_add_items_fails(tmp_path):
    upkeep = SessionUpkeep()
    upkeep.config = _host_config(tmp_path, enabled=True, extract_with_model=False)
    original = [{"role": "user", "content": "long executor history"}]
    session = SimpleNamespace(
        get_items=AsyncMock(return_value=original),
        clear_session=AsyncMock(),
        add_items=AsyncMock(side_effect=[RuntimeError("write failed"), None]),
    )
    maintenance = SessionUpkeep()
    maintenance._summary_of = AsyncMock(return_value=[{"role": "user", "content": "summary"}])
    upkeep._summary_of = maintenance._summary_of
    assert await upkeep.summarize_session(session, "model", above_tokens=0) is None
    assert session.add_items.await_args_list[-1].args == (original,)


@pytest.mark.asyncio
async def test_memory_works_without_embeddings(tmp_path):
    from core.factory.memory import MemoryUpkeep

    upkeep = MemoryUpkeep()
    upkeep.config = _host_config(
        tmp_path, enabled=True, extract_on_turn=True, extract_with_model=False
    )
    upkeep.context_manager = SimpleNamespace()
    manager = upkeep.config.create_memory_manager()
    try:
        upkeep.get_memory_manager = lambda: manager
        stored = upkeep.remember_turn("ctx-1", "Decision: use SQLite FTS fallback", "ok")
        assert stored
        hits = await upkeep.memory_search_levels([("user", manager)], "SQLite")
        assert any("SQLite" in record.content for _, record, _ in hits)
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_drain_memory_tasks_waits_for_pending_writes():
    done = asyncio.Event()

    async def write():
        await asyncio.sleep(0)
        done.set()

    task = asyncio.create_task(write())
    factory = SimpleNamespace(_memory_tasks={task})
    registry = SimpleNamespace(built_factories=lambda: {"sys": factory})
    await UserSpace._drain_memory_tasks(SimpleNamespace(), registry)
    assert done.is_set() and task.done()


def test_copy_context_keeps_project_id_for_memory_levels():
    manager = ContextManager(create_initial_context=False)
    source = manager.create_context()
    manager.update_context_metadata(source, {"project_id": "prj-1"})
    copied = manager.copy_context(source, 0)
    assert manager.get_context_metadata(copied).get("project_id") == "prj-1"
