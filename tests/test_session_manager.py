"""Closing an agent factory must preserve the durable conversation session."""

import asyncio

from agents import SQLiteSession

from core.managers.session_manager import SessionManager, agent_session_id


def test_cleanup_preserves_file_backed_session(tmp_path):
    database = tmp_path / "sessions.db"
    make_session = lambda session_id: SQLiteSession(session_id, db_path=database)

    async def run():
        first = SessionManager(make_session)
        session = first.get_agent_session("writer", "conversation")
        item = {"role": "user", "content": "Keep this turn"}
        await session.add_items([item])
        await first.cleanup_sessions()

        reopened = SessionManager(make_session).get_agent_session("writer", "conversation")
        assert await reopened.get_items() == [item]
        reopened.close()

    asyncio.run(run())


def test_same_agent_and_conversation_are_isolated_by_system(tmp_path):
    database = tmp_path / "sessions.db"
    make_session = lambda session_id: SQLiteSession(session_id, db_path=database)

    async def run():
        first = SessionManager(make_session, namespace="system-a")
        second = SessionManager(make_session, namespace="system-b")
        original = first.get_agent_session("writer", "conversation")
        other = second.get_agent_session("writer", "conversation")
        await original.add_items([{"role": "user", "content": "system A"}])
        assert await other.get_items() == []
        await first.cleanup_sessions()
        reopened = SessionManager(make_session, namespace="system-a")
        assert await reopened.get_agent_session("writer", "conversation").get_items() == [
            {"role": "user", "content": "system A"}
        ]
        await reopened.cleanup_sessions()
        await second.cleanup_sessions()

    asyncio.run(run())
    assert agent_session_id("writer", "conversation") == "agent_writer_conversation"
    assert agent_session_id("writer", "conversation", "system-a") != agent_session_id(
        "writer", "conversation", "system-b"
    )


def test_file_session_close_releases_every_thread_connection(tmp_path):
    """Worker threads open their own connections; close() must release them
    all, or the file stays locked (Windows cannot delete it then)."""
    import asyncio
    import os

    from core.managers.session_manager import FileSQLiteSession

    path = tmp_path / "sessions.db"

    async def scenario():
        session = FileSQLiteSession("s", str(path))
        await session.add_items([{"role": "user", "content": "hi"}])
        await asyncio.gather(*[
            asyncio.to_thread(lambda: session._get_connection().execute("select 1").fetchall())
            for _ in range(4)
        ])
        session.close()
        # Usable again after close: new connections, not the closed ones.
        assert len(await session.get_items()) == 1
        session.close()

    asyncio.run(scenario())
    for name in os.listdir(tmp_path):
        os.remove(tmp_path / name)


# -- the cursor API: measuring a session without loading it -------------------


def _turns(count: int) -> list[dict]:
    return [
        {"role": "user" if index % 2 == 0 else "assistant", "content": f"turn {index} of the run"}
        for index in range(count)
    ]


def test_a_session_is_counted_and_sliced_without_loading_it(tmp_path):
    """count_items/items_since/items_slice read the rows they need, not the session."""
    from core.context_budget import request_tokens
    from core.managers.session_manager import FileSQLiteSession

    async def scenario():
        session = FileSQLiteSession("agent_writer_chat", str(tmp_path / "sessions.db"))
        items = _turns(6)
        await session.add_items(items)

        assert session.count_items() == 6
        assert await session.acount_items() == 6
        assert session.max_row_id() == await session.amax_row_id() > 0

        # The token estimate is the full read's, bit for bit, at the cost of the row count.
        tokens, rows = session.token_estimate_and_count()
        assert rows == 6 and tokens == request_tokens(items)
        assert await session.atoken_estimate_and_count() == (tokens, 6)

        # Appending keeps the count going without re-reading the old rows.
        await session.add_items([{"role": "user", "content": "and one more turn"}])
        tokens_after, rows_after = await session.atoken_estimate_and_count()
        assert (tokens_after, rows_after) == (
            request_tokens(items + [{"role": "user", "content": "and one more turn"}]),
            7,
        )

        first_id = int(await session.amax_row_id())
        await session.add_items([{"role": "user", "content": "after the mark"}])
        since = await session.aitems_since(first_id)
        assert [item["content"] for item in since] == ["after the mark"]
        assert [item["content"] for item in await session.aitems_slice(0, 2)] == [
            "turn 0 of the run",
            "turn 1 of the run",
        ]

        # A popped row invalidates a count taken before it.
        popped = await session.pop_item()
        assert popped["content"] == "after the mark"
        assert session.count_items() == 7
        assert session.token_estimate_and_count()[1] == 7
        session.close()

    asyncio.run(scenario())


def test_a_session_copies_its_prefix_in_the_database(tmp_path):
    """copy_prefix_to is an INSERT ... SELECT: the items never cross the process."""
    from core.managers.session_manager import FileSQLiteSession

    async def scenario():
        source = FileSQLiteSession("agent_writer_chat", str(tmp_path / "sessions.db"))
        target = FileSQLiteSession("agent_writer_branch", str(tmp_path / "sessions.db"))
        await source.add_items(_turns(5))

        copied = await source.acopy_prefix_to(target.session_id, 3)

        assert copied == 3
        assert [item["content"] for item in await target.get_items()] == [
            "turn 0 of the run",
            "turn 1 of the run",
            "turn 2 of the run",
        ]
        # The source is untouched, and a copy of nothing copies nothing.
        assert source.count_items() == 5
        assert await source.acopy_prefix_to(target.session_id, 0) == 0
        assert target.count_items() == 0
        source.close()
        target.close()

    asyncio.run(scenario())


def test_a_session_mark_reads_only_the_rows_appended_since_it(tmp_path):
    from core.managers.session_manager import FileSQLiteSession, session_mark

    def result(call_id: str) -> dict:
        return {"type": "function_call_output", "call_id": call_id, "output": "ok"}

    async def scenario():
        session = FileSQLiteSession("agent_writer_chat", str(tmp_path / "sessions.db"))
        await session.add_items([result("call-a"), result("call-b")])
        first = await session_mark(session)
        assert (first.count, first.cursor, first.outputs) == (2, True, {"call-a", "call-b"})

        await session.add_items([result("call-c")])
        second = await session_mark(session, first)
        assert second.count == 3
        # The mark compares outputs: only the new one is uncertain.
        assert second.outputs - first.outputs == {"call-c"}
        session.close()

    asyncio.run(scenario())


def test_a_session_mark_falls_back_to_a_full_read_for_an_sdk_session(tmp_path):
    """A session without the cursor API is read whole, exactly as before."""
    from core.managers.session_manager import session_mark

    class Plain:
        def __init__(self):
            self.items = [
                {"type": "function_call_output", "call_id": "call-a", "output": "x"},
                {"type": "function_call_output", "call_id": "call-b", "output": "y"},
                {"role": "user", "content": "z"},
            ]

        async def get_items(self, limit=None):
            return self.items if limit is None else self.items[-limit:]

    async def scenario():
        mark = await session_mark(Plain())
        assert (mark.count, mark.cursor, mark.outputs) == (3, False, {"call-a", "call-b"})

    asyncio.run(scenario())


# -- a deleted chat takes its sessions with it -------------------------------


def test_deleting_a_chat_deletes_its_sessions_from_the_file(tmp_path):
    from core.managers.session_manager import FileSQLiteSession

    database = tmp_path / "sessions.db"

    async def scenario():
        kept = SessionManager(lambda session_id: FileSQLiteSession(session_id, str(database)))
        gone = SessionManager(
            lambda session_id: FileSQLiteSession(session_id, str(database)), db_path=str(database)
        )
        await kept.get_agent_session("writer", "kept-chat").add_items(_turns(2))
        await gone.get_agent_session("writer", "gone-chat").add_items(_turns(3))
        await gone.get_agent_session("reviewer", "gone-chat").add_items(_turns(1))
        await kept.cleanup_sessions()
        await gone.cleanup_sessions()

        removed = gone.delete_context_sessions(["gone-chat"])
        assert removed == 6  # 3 + 1 messages and 2 session rows

        reopened = SessionManager(lambda session_id: FileSQLiteSession(session_id, str(database)))
        assert await reopened.get_agent_session("writer", "kept-chat").get_items() == _turns(2)
        assert await reopened.get_agent_session("writer", "gone-chat").get_items() == []
        await reopened.cleanup_sessions()
        assert gone.delete_context_sessions(["unknown-chat"]) == 0

    asyncio.run(scenario())


def test_a_manager_closes_what_it_no_longer_caches(tmp_path):
    """A server with many chats keeps a bounded number of sessions open."""
    from core.managers.session_manager import FileSQLiteSession

    database = tmp_path / "sessions.db"
    manager = SessionManager(lambda session_id: FileSQLiteSession(session_id, str(database)), max_cached=2)

    async def scenario():
        for chat in ("chat-1", "chat-2", "chat-3"):
            await manager.get_agent_session("writer", chat).add_items([{"role": "user", "content": chat}])
        assert manager.stats()["cached"] == 2
        # The one let go is only closed: its history is the file's, and it reopens whole.
        assert await manager.get_agent_session("writer", "chat-1").get_items() == [
            {"role": "user", "content": "chat-1"}
        ]
        assert manager.stats() == {"cached": 2, "max_cached": 2, "idle_seconds": None}
        await manager.cleanup_sessions()

    asyncio.run(scenario())


# -- the fast reads reach the callers that run on every turn -------------------


def test_compacting_a_session_within_the_threshold_never_reads_it():
    """The common turn asks whether there is anything to do - a count, not the
    history. A session whose get_items() would blow up is still left alone."""
    from types import SimpleNamespace

    from core.factory.sessions import SessionUpkeep

    class CountedOnly:
        """A session that answers its cheap count and forbids the full read."""

        async def atoken_estimate_and_count(self):
            return 12, 2

        async def get_items(self, limit=None):
            raise AssertionError("compact_session read a session under the threshold")

    class Upkeep(SessionUpkeep):
        def __init__(self):
            self.sessions_seen = []

        def _get_agent_session(self, agent_key, context_id):
            self.sessions_seen.append((agent_key, context_id))
            return CountedOnly()

        def _bump_session_epoch(self, *args, **kwargs):
            raise AssertionError("nothing was compacted, so no epoch may move")

    upkeep = Upkeep()
    upkeep.models = SimpleNamespace(compact_threshold=lambda key, compact: 100_000)
    upkeep.compact_config = SimpleNamespace(
        enabled=True, auto=SimpleNamespace(enabled=True, max_consecutive_failures=3)
    )

    # Nothing to compact: a falsy answer, and the session was only counted.
    assert asyncio.run(upkeep.compact_session("writer", "chat")) is None
    assert upkeep.sessions_seen == [("writer", "chat")]


def test_the_timeline_keeps_the_recent_past_and_cuts_huge_payloads(tmp_path):
    """A timeline grows by every step ever taken: it is pruned by age and by
    count, and one step may not put a whole file into the database."""
    from datetime import datetime, timedelta, timezone

    from core.tracing.tracer import (
        MAX_SPAN_PAYLOAD_CHARS,
        TRUNCATED_SUFFIX,
        ExecutionTracer,
    )

    tracer = ExecutionTracer(tmp_path / "timeline.db")
    now = datetime.now(timezone.utc)

    def record(trace_id: str, days_ago: float) -> None:
        tracer._handle_trace(
            {
                "id": trace_id,
                "workflow_name": "run",
                "started_at": (now - timedelta(days=days_ago)).isoformat(),
            }
        )

    def stored() -> list[str]:
        return sorted(trace["id"] for trace in tracer.get_traces())

    record("ancient", 30)
    record("older", 2)
    record("newest", 0)
    assert stored() == ["ancient", "newest", "older"]

    # Age first: what is past the retention goes, the rest stays.
    pruned = tracer.prune(max_age_days=7, max_traces=0)
    assert pruned["traces"] == 1
    assert stored() == ["newest", "older"]
    assert isinstance(pruned["bytes"], int)

    # Then count: only the newest N survive, oldest dropped first.
    tracer.prune(max_age_days=0, max_traces=1)
    assert stored() == ["newest"]

    # A span's payload is cut at the limit, keeping the shape of the exchange.
    huge = "x" * (MAX_SPAN_PAYLOAD_CHARS + 5_000)
    tracer._handle_span(
        {
            "id": "span-1",
            "trace_id": "newest",
            "span_data": {"type": "function", "name": "read", "input": {"path": huge}, "output": huge},
        }
    )
    node = tracer.get_node("span-1")
    assert node["input_data"].endswith(TRUNCATED_SUFFIX)
    assert len(node["input_data"]) == MAX_SPAN_PAYLOAD_CHARS + len(TRUNCATED_SUFFIX)
    assert node["output_data"].endswith(TRUNCATED_SUFFIX)
    assert len(node["output_data"]) == MAX_SPAN_PAYLOAD_CHARS + len(TRUNCATED_SUFFIX)


def test_a_pruned_timeline_gives_its_space_back(tmp_path):
    """Deleting traces must free the file too: the compaction is not cosmetic.

    The database is made for an incremental vacuum while it is still empty
    (auto_vacuum=INCREMENTAL); set later, SQLite ignores it, and a pruned
    timeline kept every byte it ever wrote.
    """
    import sqlite3
    from datetime import datetime, timedelta, timezone

    from core.tracing.tracer import ExecutionTracer

    database = tmp_path / "timeline.db"
    tracer = ExecutionTracer(database)
    assert sqlite3.connect(database).execute("PRAGMA auto_vacuum").fetchone()[0] == 2

    now = datetime.now(timezone.utc)
    blob = "y" * 60_000
    for index in range(40):
        tracer._handle_trace({
            "id": f"trace-{index}",
            "workflow_name": "run",
            "started_at": (now - timedelta(days=30 - index // 4)).isoformat(),
        })
        tracer._handle_span({
            "id": f"span-{index}",
            "trace_id": f"trace-{index}",
            "span_data": {"type": "function", "name": "read", "input": {"path": blob}, "output": blob},
        })
    before = tracer.prune(max_age_days=0, max_traces=40)["bytes"]
    assert before > 1_000_000

    pruned = tracer.prune(max_age_days=5, max_traces=0)
    assert pruned["traces"] == 40
    assert tracer.get_traces() == []
    # What is left is the schema, not the traces.
    assert pruned["bytes"] < before // 10


def test_the_admin_page_measures_the_process_it_runs_in(tmp_path):
    """``/api/admin/server`` answers with real telemetry, not a placeholder."""
    import os
    from types import SimpleNamespace

    from web_chat.server import WebChatServer

    database = tmp_path / "agent_sessions.db"
    database.write_bytes(b"x" * 4096)

    def runtime_stats() -> dict:
        return {
            "user": "user-1",
            "chats": {"chats_known": 4, "chats_loaded": 1, "chats_hot": 1, "max_hot": 24},
            "sessions": {"open": 2, "max_cached": 32},
            "databases": {"agent_sessions": str(database)},
        }

    space = SimpleNamespace(runtime_stats=runtime_stats)
    server = SimpleNamespace(spaces=SimpleNamespace(live=lambda: [space]), auth=None)

    runtime = WebChatServer._runtime_status(server)

    assert {"memory", "process", "databases", "spaces", "measured_at"} <= set(runtime)
    # Memory is the kernel's and the allocator's view, never a fixed number.
    assert {"rss", "peak", "heap"} <= set(runtime["memory"])
    assert runtime["memory"]["rss"] is None or runtime["memory"]["rss"] > 0
    # The process knows how many spaces, chats and sessions it is holding.
    process = runtime["process"]
    assert process["pid"] == os.getpid()
    assert (process["spaces"], process["chats_open"], process["sessions_open"]) == (1, 1, 2)
    # The database a space writes is measured where it lies.
    assert runtime["databases"]["agent_sessions:user-1"] >= 4096
    # And the per-space numbers come back without their (now global) paths.
    assert runtime["spaces"] == [
        {
            "user": "user-1",
            "chats": {"chats_known": 4, "chats_loaded": 1, "chats_hot": 1, "max_hot": 24},
            "sessions": {"open": 2, "max_cached": 32},
        }
    ]
