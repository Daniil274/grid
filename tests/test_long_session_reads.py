"""Регрессии чтения длинных сессий: повторные полные чтения и сохранность истории."""
import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import agents
import pytest
import yaml
from agents import SQLiteSession

from core.agent_factory import AgentFactory
from core.config import Config
from core.factory.sessions import SessionUpkeep, _install_read_cache
from core.managers.session_manager import FileSQLiteSession
from schemas import CompactConfig


class SpyFileSession(FileSQLiteSession):
    """Сессия с cursor API: считает фактические чтения из БД (sync _get_items)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.reads = []

    def _get_items(self, limit=None):
        self.reads.append(limit)
        return super()._get_items(limit)


class SpyPlainSession(SQLiteSession):
    """Обычная SDK Session без cursor API: считает вызовы get_items, дошедшие до БД."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.reads = []

    async def get_items(self, limit=None):
        self.reads.append(limit)
        return await super().get_items(limit)


class ScriptedRunner:
    """Заглушка SDK Runner: читает историю и дописывает ход диалога."""

    def __init__(self, *replies):
        self.replies = list(replies)

    async def run(self, agent, run_input, *, context, max_turns, session, run_config=None):
        await session.get_items()
        reply = self.replies.pop(0)
        await session.add_items([
            {"role": "user", "content": str(run_input)},
            {"role": "assistant", "content": reply},
        ])
        return SimpleNamespace(final_output=reply, new_items=[])


def _long_history(rounds=500):
    """История с границами tool calls и их результатами."""
    history = []
    for i in range(rounds):
        history.append({"role": "user", "content": f"q{i} " + "x" * 100})
        history.append({"role": "assistant", "content": f"a{i} " + "y" * 100})
        history.append({"type": "function_call", "name": "t", "call_id": f"c{i}", "arguments": "{}"})
        history.append({"type": "function_call_output", "call_id": f"c{i}", "output": "z" * 100})
    return history


def _make_factory(tmp_path, session_cls):
    (tmp_path / "work").mkdir(parents=True, exist_ok=True)
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    config = {
        "settings": {
            "default_agent": "worker", "max_turns": 5, "agent_timeout": 30,
            "working_directory": str(tmp_path / "work"),
            "logs_directory": str(tmp_path / "logs"),
            "mcp_enabled": False, "agent_logging": {"enabled": False},
        },
        "providers": {"p": {"name": "p", "base_url": "https://llm.test/v1", "api_key": "test"}},
        "models": {"m": {"name": "m", "provider": "p", "context_window": 100000}},
        "prompt_templates": {"base": "You help."},
        "agents": {"worker": {"name": "Worker", "model": "m", "tools": [], "base_prompt": "base"}},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    factory = AgentFactory(Config(str(path)), tracing_level=None)
    sessions = {}

    def get_session(agent_key, context_id):
        key = (agent_key, context_id)
        if key not in sessions:
            sessions[key] = session_cls(
                f"{agent_key}-{context_id}",
                str(tmp_path / "logs" / "agent_sessions.db"),
            )
        return sessions[key]

    factory._get_agent_session = get_session
    return factory, get_session


async def _two_turns(tmp_path, session_cls, *, disable_cache):
    """Два обычных хода на длинной сессии; возвращает счётчики полных чтений."""
    factory, get_session = _make_factory(tmp_path, session_cls)
    cm = factory.context_manager
    context_id = cm.get_current_context_id()
    session = get_session("worker", context_id)
    history = _long_history()
    await session.add_items(history)
    for i in range(300):
        cm.add_message("user", f"conversation q{i}", context_id=context_id)
        cm.add_message("assistant", f"conversation a{i}", context_id=context_id)
    session.reads.clear()
    no_cache = (
        patch("core.factory.sessions._install_read_cache", return_value=None)
        if disable_cache
        else nullcontext()
    )
    with no_cache, patch.object(agents, "Runner", ScriptedRunner("ok", "ok2")):
        await factory.run_agent("worker", "next", context_id=context_id)
        first = [limit for limit in session.reads if limit is None]
        session.reads.clear()
        await factory.run_agent("worker", "next2", context_id=context_id)
        second = [limit for limit in session.reads if limit is None]
    return len(first), len(second), session, factory, context_id


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cursor", "plain"])
async def test_ordinary_turns_do_not_reload_long_history(tmp_path, kind):
    """Повтор полного чтения на обычном ходе убран, а история и tool calls целы."""
    session_cls = SpyFileSession if kind == "cursor" else SpyPlainSession

    before_first, before_second, _, _, _ = await _two_turns(
        tmp_path / "before", session_cls, disable_cache=True
    )
    after_first, after_second, session, factory, context_id = await _two_turns(
        tmp_path / "after", session_cls, disable_cache=False
    )

    # Замеры: до правки каждый ход делал полное чтение, после - только первый (прогрев).
    assert before_second >= 1
    assert after_second == 0
    assert after_first + after_second < before_first + before_second

    # Кэшированное чтение совпадает с прямым чтением из БД.
    cached = await session.get_items()
    fresh = session_cls(session.session_id, session.db_path)
    direct = await fresh.get_items()
    assert cached == direct
    assert len(direct) == len(_long_history()) + 4
    tool_calls = [i for i in direct if i.get("type") == "function_call"]
    tool_outputs = [i for i in direct if i.get("type") == "function_call_output"]
    assert len(tool_calls) == 500 and len(tool_outputs) == 500
    assert all(call["call_id"] == output["call_id"] for call, output in zip(tool_calls, tool_outputs))
    assert direct[-2:] == [
        {"role": "user", "content": "next2"},
        {"role": "assistant", "content": "ok2"},
    ]


@pytest.mark.asyncio
async def test_read_cache_tracks_add_pop_clear_and_external_writes(tmp_path):
    """Кэш следует add/pop/clear, ловит запись другим соединением и не отдаёт stale."""
    db = str(tmp_path / "sessions.db")
    session = SpyFileSession("s1", db)
    assert _install_read_cache(session) is not None

    history = _long_history(rounds=20)
    await session.add_items(history)
    session.reads.clear()
    first = await session.get_items()
    assert first == history
    assert session.reads == [None]  # первое полное чтение прогревает кэш

    # Выданный список - копия: правка вызывающим не портит кэш.
    first.append({"role": "user", "content": "mutated"})
    session.reads.clear()
    assert await session.get_items() == history
    assert session.reads == []

    # Дописывание продолжает кэш без нового полного чтения.
    added = [
        {"type": "function_call", "name": "t", "call_id": "new", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "new", "output": "done"},
    ]
    await session.add_items(added)
    assert await session.get_items() == history + added
    assert session.reads == []

    # pop_item снимает последний элемент и в кэше, и в БД.
    assert await session.pop_item() == added[-1]
    assert await session.get_items() == history + added[:-1]
    fresh = SpyFileSession("s1", db)
    assert await fresh.get_items() == history + added[:-1]

    # Запись из другого соединения сбрасывает кэш по отметке строк.
    other = SpyFileSession("s1", db)
    external = {"role": "user", "content": "external"}
    await other.add_items([external])
    session.reads.clear()
    assert await session.get_items() == history + added[:-1] + [external]
    assert session.reads == [None]
    session.reads.clear()
    assert await session.get_items() == history + added[:-1] + [external]
    assert session.reads == []

    # clear_session очищает и кэш; последующая запись снова ложится в кэш.
    await session.clear_session()
    session.reads.clear()
    assert await session.get_items() == []
    assert await fresh.get_items() == []
    await session.add_items([{"role": "user", "content": "after-clear"}])
    assert await session.get_items() == [{"role": "user", "content": "after-clear"}]
    assert session.reads == []

    # limit=0 пуст, limit>0 отдаёт хвост из кэша без чтения БД.
    await session.add_items(added)
    assert await session.get_items(0) == []
    assert await session.get_items(2) == added
    assert session.reads == []


@pytest.mark.asyncio
async def test_read_cache_keeps_sessions_isolated(tmp_path):
    """У разных сессий (агент/контекст) свои кэши: запись одной не видна другой."""
    db = str(tmp_path / "sessions.db")
    a = SpyFileSession("agent-a", db)
    b = SpyFileSession("agent-b", db)
    _install_read_cache(a)
    _install_read_cache(b)
    await a.add_items([{"role": "user", "content": "a-history"}])
    await b.add_items([{"role": "user", "content": "b-history"}])
    assert await a.get_items() == [{"role": "user", "content": "a-history"}]
    assert await b.get_items() == [{"role": "user", "content": "b-history"}]
    await a.add_items([{"role": "user", "content": "a-more"}])
    assert (await a.get_items())[-1] == {"role": "user", "content": "a-more"}
    assert await b.get_items() == [{"role": "user", "content": "b-history"}]


@pytest.mark.asyncio
async def test_forced_compaction_updates_cache_and_matches_db(tmp_path):
    """Принудительная компакция переписывает сессию: кэш равен БД, повторного чтения нет."""
    db = str(tmp_path / "sessions.db")
    session = SpyFileSession("compact-me", db)
    _install_read_cache(session)
    history = _long_history(rounds=60)
    await session.add_items(history)

    upkeep = SessionUpkeep()
    upkeep.config = SimpleNamespace(get_memory_config=lambda: SimpleNamespace(enabled=False))
    upkeep.compact_config = CompactConfig(enabled=True)
    upkeep.models = SimpleNamespace(
        context_window=lambda key: 100_000,
        compact_threshold=lambda key, cfg: 50_000,
        compact_request=lambda key: (object(), "m", False),
    )
    upkeep._get_agent_session = lambda agent, ctx: session
    upkeep._summary_of = AsyncMock(return_value=[{"role": "user", "content": "summary"}])
    upkeep.context_manager = SimpleNamespace(append_message_to=lambda *a, **kw: True)
    upkeep._bump_session_epoch = lambda *a, **kw: None

    result = await upkeep.compact_session("worker", "ctx", force=True)
    assert result is not None and result["tokens_after"] < result["tokens_before"]
    assert "summary" in result["summary"]

    session.reads.clear()
    cached = await session.get_items()
    fresh = SpyFileSession("compact-me", db)
    direct = await fresh.get_items()
    assert cached == direct
    assert cached[0] == {"role": "user", "content": "summary"}
    assert session.reads == []  # после замены кэш обновлён без полного чтения
    # Диалог пользователя/агента сохранён, границы tool calls не порваны.
    contents = [i.get("content") for i in cached if i.get("role") == "assistant"]
    assert any(str(c).startswith("a") for c in contents)
    call_ids = {i["call_id"] for i in cached if i.get("type") == "function_call"}
    output_ids = {i["call_id"] for i in cached if i.get("type") == "function_call_output"}
    assert output_ids <= call_ids or not output_ids
