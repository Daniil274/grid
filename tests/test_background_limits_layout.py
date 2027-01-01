"""Границы состояния BackgroundAgentSupervisor: перегрузка, очистка, отмена."""

import asyncio
from types import SimpleNamespace

import pytest

from core.background_agents import (
    BackgroundAgentOverloadedError,
    BackgroundAgentSupervisor,
    AgentStatus,
)


class FakeCatalog:
    def model_keys(self):
        return ["worker-model"]

    def tool_names(self):
        return ["file_read", "file_write"]

    def require_model(self, model):
        if model not in self.model_keys():
            raise ValueError("unknown model")

    def require_tools(self, tools):
        selected = list(tools)
        unknown = set(selected) - set(self.tool_names())
        if unknown:
            raise ValueError("unknown tools")
        return selected

    def system_info(self, *, constraints):
        return {"constraints": constraints}


class FakeFactory:
    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.started = asyncio.Event()
        self.cleaned_up = False

    async def create_dynamic_agent(self, *, name, instructions, model_key, tool_names):
        del name, instructions, model_key
        return SimpleNamespace(
            tools=[SimpleNamespace(name=tool_name) for tool_name in tool_names]
        )

    async def run_agent_object_simple(self, worker, task, *, context_id, timeout=None):
        del worker, context_id
        assert timeout == 0
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.started.set()
        try:
            if task.startswith("hold"):
                await asyncio.Event().wait()
            if task.startswith("delay"):
                await asyncio.sleep(0.02)
            return f"done: {task}"
        finally:
            self.active -= 1

    async def cleanup(self):
        self.cleaned_up = True


def make_supervisor(**kwargs):
    factory = FakeFactory()
    supervisor = BackgroundAgentSupervisor(
        factory=factory,
        catalog=FakeCatalog(),
        default_timeout_seconds=5,
        max_timeout_seconds=10,
        **kwargs,
    )
    return supervisor, factory


async def start(supervisor, task, **kwargs):
    return await supervisor.start_agent(
        model="worker-model", task=task, tools=["file_read"], **kwargs
    )


async def wait_running(factory):
    await asyncio.wait_for(factory.started.wait(), timeout=1)
    # Дать _run_agent отметиться как RUNNING в реестре.
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_overload_rejects_extra_run_and_interrupt_frees_slot():
    supervisor, factory = make_supervisor(
        max_concurrency=1, max_queued=1, max_terminal_runs=4
    )
    first = await start(supervisor, "hold one")
    await wait_running(factory)
    second = await start(supervisor, "hold two")

    assert {first["agent_id"], second["agent_id"]} <= set(supervisor._runs)
    with pytest.raises(BackgroundAgentOverloadedError) as excinfo:
        await start(supervisor, "hold three")
    assert excinfo.value.active == 2
    assert excinfo.value.limit == 2
    assert excinfo.value.max_queued == 1
    assert len(supervisor._runs) == 2
    assert factory.max_active == 1

    # Отмена ожидающего запуска освобождает место в очереди.
    cancelled = await supervisor.interrupt_agent(
        second["agent_id"], reason="снять из очереди"
    )
    assert cancelled["status"] == AgentStatus.INTERRUPTED.value
    assert cancelled["error"] == "снять из очереди"
    assert supervisor._runs[second["agent_id"]].handle is None

    third = await start(supervisor, "hold three")
    assert third["agent_id"] in supervisor._runs
    assert len(supervisor._runs) == 3  # first + отменённый second + third

    await supervisor.shutdown()
    assert factory.cleaned_up is True
    assert supervisor._pins == {}


@pytest.mark.asyncio
async def test_task_text_is_bounded():
    supervisor, _factory = make_supervisor(max_task_chars=10)
    with pytest.raises(ValueError, match="at most 10 characters"):
        await start(supervisor, "x" * 11)
    assert supervisor._runs == {}

    accepted = await start(supervisor, "x" * 10)
    waited = await supervisor.wait_agents([accepted["agent_id"]], timeout_seconds=1)
    assert waited["agents"][0]["status"] == "completed"
    await supervisor.shutdown()


@pytest.mark.asyncio
async def test_completed_runs_are_evicted_by_count_and_ttl():
    supervisor, _factory = make_supervisor(
        max_terminal_runs=2, terminal_ttl_seconds=None
    )
    ids = []
    for index in range(3):
        started = await start(supervisor, f"quick {index}")
        ids.append(started["agent_id"])
        waited = await supervisor.wait_agents([started["agent_id"]], timeout_seconds=1)
        assert waited["agents"][0]["status"] == "completed"

    # Хранятся только два последних завершённых запуска.
    assert len(supervisor._runs) == 2
    assert ids[0] not in supervisor._runs
    assert set(ids[1:]) == set(supervisor._runs)
    with pytest.raises(ValueError, match="Unknown agent IDs"):
        await supervisor.get_agents([ids[0]])
    snapshot = await supervisor.get_agents()
    assert [item["agent_id"] for item in snapshot["agents"]] == ids[1:]
    await supervisor.shutdown()

    # TTL=0: терминальный запуск вытесняется сразу после снятия закрепления,
    # но активный потребитель (wait_agents) успевает получить его статус.
    ttl_supervisor, _factory2 = make_supervisor(
        max_terminal_runs=10, terminal_ttl_seconds=0
    )
    started = await start(ttl_supervisor, "quick ttl")
    waited = await ttl_supervisor.wait_agents(
        [started["agent_id"]], timeout_seconds=1
    )
    assert waited["agents"][0]["status"] == "completed"
    assert waited["agents"][0]["result"] == "done: quick ttl"
    assert ttl_supervisor._runs == {}
    snapshot = await ttl_supervisor.get_agents()
    assert snapshot["agents"] == []
    await ttl_supervisor.shutdown()


@pytest.mark.asyncio
async def test_wait_keeps_terminal_statuses_of_active_consumers():
    supervisor, _factory = make_supervisor(
        max_concurrency=2,
        max_queued=2,
        max_terminal_runs=1,
        terminal_ttl_seconds=None,
    )
    first = await start(supervisor, "delay first")
    second = await start(supervisor, "delay second")

    waited = await supervisor.wait_agents(
        [first["agent_id"], second["agent_id"]],
        timeout_seconds=2,
        return_when="all",
    )
    assert waited["reason"] == "agent_event"
    assert [item["status"] for item in waited["agents"]] == [
        "completed",
        "completed",
    ]
    assert [item["result"] for item in waited["agents"]] == [
        "done: delay first",
        "done: delay second",
    ]

    # Закрепление снято; лимит терминальных запусков применён уже после ответа.
    assert supervisor._pins == {}
    assert len(supervisor._runs) == 1
    assert first["agent_id"] not in supervisor._runs
    assert second["agent_id"] in supervisor._runs
    await supervisor.shutdown()


@pytest.mark.asyncio
async def test_interrupt_and_shutdown_finalize_cancelled_runs_without_leaks():
    supervisor, factory = make_supervisor(max_concurrency=1, max_queued=1)
    running = await start(supervisor, "hold running")
    await wait_running(factory)
    queued = await start(supervisor, "hold queued")

    interrupted = await supervisor.interrupt_agent(
        running["agent_id"], reason="остановить"
    )
    assert interrupted["status"] == "interrupted"
    assert supervisor._runs[running["agent_id"]].handle is None

    # После отмены running ожидающий запуск получает слот и исполняется.
    await asyncio.sleep(0.05)
    assert supervisor._runs[queued["agent_id"]].status in {
        AgentStatus.RUNNING,
        AgentStatus.QUEUED,
    }

    await supervisor.shutdown()
    for run in supervisor._runs.values():
        assert run.status in {
            AgentStatus.COMPLETED,
            AgentStatus.FAILED,
            AgentStatus.TIMED_OUT,
            AgentStatus.INTERRUPTED,
        }
        assert run.handle is None
    assert supervisor._pins == {}
    assert factory.active == 0
    assert factory.cleaned_up is True


@pytest.mark.asyncio
async def test_failed_waiter_does_not_leak_pins():
    supervisor, _factory = make_supervisor()
    with pytest.raises(ValueError, match="Unknown agent IDs"):
        await supervisor.wait_agents(["agent-missing"], timeout_seconds=0)
    assert supervisor._pins == {}
    await supervisor.shutdown()
