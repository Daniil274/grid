"""The tracker tools are coroutines on the server's loop: a command must not block it."""

import asyncio
import time

from tools import beads_tools


async def test_a_slow_command_leaves_the_event_loop_free(monkeypatch):
    def slow(args, **kwargs):
        time.sleep(0.3)
        return {"success": True, "output": "", "error": "", "data": [], "exit_code": 0}

    monkeypatch.setattr(beads_tools, "_run_command", slow)
    ticks = 0

    async def other_users():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(other_users())
    try:
        await beads_tools._bd(["list"])
    finally:
        ticker.cancel()

    assert ticks >= 10


async def test_a_command_answers_in_process_without_a_container(tmp_path):
    """No run's container, no program: the project's own tracker answers."""
    result = await beads_tools.run_tracker(["init", "--prefix", "t"], cwd=str(tmp_path))
    assert result["success"], result

    created = await beads_tools.run_tracker(
        ["create", "--title", "in process", "--json"], cwd=str(tmp_path))
    assert created["success"], created
    assert created["data"]["id"].startswith("t-")
