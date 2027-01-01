"""Background lifecycle manager for Codex-launched Grid agents."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Literal, Optional

from core.agent_catalog import AgentCatalog
from core.deadlines import Deadline


class AgentStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    INTERRUPTED = "interrupted"


TERMINAL_STATUSES = {
    AgentStatus.COMPLETED,
    AgentStatus.FAILED,
    AgentStatus.TIMED_OUT,
    AgentStatus.INTERRUPTED,
}

# Пределы хранения состояния фоновых агентов. Активные запуски ограничены
# max_concurrency (исполнение) + max_queued (ожидание слота), терминальные —
# max_terminal_runs и terminal_ttl_seconds, текст задачи — max_task_chars.
DEFAULT_MAX_QUEUED = 32
DEFAULT_MAX_TERMINAL_RUNS = 128
DEFAULT_TERMINAL_TTL_SECONDS = 3600.0
DEFAULT_MAX_TASK_CHARS = 100_000


class BackgroundAgentOverloadedError(ValueError):
    """Приём запусков отклонён: все слоты исполнения и очереди заняты."""

    def __init__(self, *, active: int, limit: int, max_queued: int) -> None:
        super().__init__(
            f"Background agent queue is full: {active} active runs "
            f"(limit {limit}, max_queued={max_queued}); "
            "wait for completion or interrupt an agent before starting another."
        )
        self.active = active
        self.limit = limit
        self.max_queued = max_queued


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class BackgroundAgentRun:
    agent_id: str
    model: str
    task_text: str
    tools: List[str]
    timeout_seconds: int
    created_at: datetime
    deadline_at: datetime
    status: AgentStatus = AgentStatus.QUEUED
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    final_output: Optional[str] = None
    error: Optional[str] = None
    interrupt_reason: Optional[str] = None
    handle: Optional[asyncio.Task[Any]] = field(default=None, repr=False)
    finished: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


class BackgroundAgentSupervisor:
    """Start, observe, wait for, and interrupt independent Grid agents."""

    def __init__(
        self,
        *,
        factory: Any,
        catalog: AgentCatalog,
        max_concurrency: int = 4,
        default_timeout_seconds: int = 300,
        max_timeout_seconds: int = 900,
        result_max_chars: int = 20_000,
        max_queued: int = DEFAULT_MAX_QUEUED,
        max_terminal_runs: int = DEFAULT_MAX_TERMINAL_RUNS,
        terminal_ttl_seconds: Optional[float] = DEFAULT_TERMINAL_TTL_SECONDS,
        max_task_chars: int = DEFAULT_MAX_TASK_CHARS,
        worker_instructions: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        if default_timeout_seconds < 1 or max_timeout_seconds < default_timeout_seconds:
            raise ValueError("Invalid timeout limits")
        if max_queued < 0:
            raise ValueError("max_queued must be at least 0")
        if max_terminal_runs < 0:
            raise ValueError("max_terminal_runs must be at least 0")
        if terminal_ttl_seconds is not None and terminal_ttl_seconds < 0:
            raise ValueError("terminal_ttl_seconds must be at least 0")
        if max_task_chars < 1:
            raise ValueError("max_task_chars must be at least 1")
        self.factory = factory
        self.catalog = catalog
        self.max_concurrency = max_concurrency
        self.default_timeout_seconds = default_timeout_seconds
        self.max_timeout_seconds = max_timeout_seconds
        self.result_max_chars = result_max_chars
        self.max_queued = max_queued
        # Сколько завершённых запусков хранится для последующих запросов.
        self.max_terminal_runs = max_terminal_runs
        # Возраст завершённого запуска от finished_at, после которого он
        # вытесняется, даже если лимит по количеству ещё не превышен.
        self.terminal_ttl_seconds = terminal_ttl_seconds
        self.max_task_chars = max_task_chars
        # The user these workers act for. A launched worker inherits it so its
        # tools (the tracker, a workspace) see the same owner; None leaves the
        # run without a user, as a CLI launcher has none.
        self.user_id = user_id
        self.worker_instructions = worker_instructions or (
            "You are an execution subagent launched by Codex through Grid. "
            "Complete the assigned task using only the provided tools. "
            "Do not delegate to other agents. Report the concrete result, "
            "changed files, checks performed, and any unresolved blockers."
        )
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._runs: Dict[str, BackgroundAgentRun] = {}
        self._lock = asyncio.Lock()
        # Закреплённые запуски: их ещё читает активный потребитель
        # (wait_agents / interrupt_agent), поэтому вытеснять их нельзя.
        self._pins: Dict[str, int] = {}

    @property
    def constraints(self) -> Dict[str, Any]:
        return {
            "max_concurrency": self.max_concurrency,
            "default_timeout_seconds": self.default_timeout_seconds,
            "max_timeout_seconds": self.max_timeout_seconds,
            "result_max_chars": self.result_max_chars,
            "max_queued": self.max_queued,
            "max_active_runs": self.max_concurrency + self.max_queued,
            "max_terminal_runs": self.max_terminal_runs,
            "terminal_ttl_seconds": self.terminal_ttl_seconds,
            "max_task_chars": self.max_task_chars,
            "terminal_statuses": sorted(status.value for status in TERMINAL_STATUSES),
        }

    def get_system_info(self) -> Dict[str, Any]:
        return self.catalog.system_info(constraints=self.constraints)

    async def start_agent(
        self,
        *,
        model: str,
        task: str,
        tools: Iterable[str],
        timeout_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        model = str(model).strip()
        task = str(task).strip()
        if not task:
            raise ValueError("task must be a non-empty string")
        if len(task) > self.max_task_chars:
            raise ValueError(
                f"task must be at most {self.max_task_chars} characters "
                f"(got {len(task)})"
            )
        self.catalog.require_model(model)
        selected_tools = self.catalog.require_tools(tools)

        effective_timeout = (
            self.default_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        effective_timeout = int(effective_timeout)
        if effective_timeout < 1 or effective_timeout > self.max_timeout_seconds:
            raise ValueError(
                f"timeout_seconds must be between 1 and {self.max_timeout_seconds}"
            )

        created_at = _utc_now()
        run = BackgroundAgentRun(
            agent_id=f"agent-{uuid.uuid4().hex[:10]}",
            model=model,
            task_text=task,
            tools=selected_tools,
            timeout_seconds=effective_timeout,
            created_at=created_at,
            deadline_at=created_at + timedelta(seconds=effective_timeout),
        )
        async with self._lock:
            self._prune_runs_locked()
            active = sum(
                1
                for existing in self._runs.values()
                if existing.status not in TERMINAL_STATUSES
            )
            active_limit = self.max_concurrency + self.max_queued
            if active >= active_limit:
                # Перегрузка — явный отказ до создания задачи: иначе
                # обречённые на ожидание запуски копят память и дедлайны.
                raise BackgroundAgentOverloadedError(
                    active=active,
                    limit=active_limit,
                    max_queued=self.max_queued,
                )
            self._runs[run.agent_id] = run
            try:
                run.handle = asyncio.create_task(
                    self._execute(run),
                    name=f"grid-background-{run.agent_id}",
                )
            except Exception:
                self._runs.pop(run.agent_id, None)
                raise
        return self._serialize(run, include_result=False)

    async def _execute(self, run: BackgroundAgentRun) -> None:
        try:
            # The deadline starts at launch, not when a queued run acquires a
            # worker slot: timeout_seconds is wall-clock time, except the time
            # the run waits for the user's approval (core.deadlines).
            async with Deadline(run.timeout_seconds):
                await self._run_agent(run)
        except asyncio.TimeoutError:
            run.status = AgentStatus.TIMED_OUT
            run.error = f"Agent exceeded its {run.timeout_seconds}s deadline."
        except asyncio.CancelledError:
            run.status = AgentStatus.INTERRUPTED
            run.error = run.interrupt_reason or "Agent was interrupted."
        except Exception as exc:
            run.status = AgentStatus.FAILED
            run.error = str(exc)
        finally:
            run.finished_at = _utc_now()
            # Ссылка на задачу больше не нужна и не должна удерживать её объект.
            run.handle = None
            run.finished.set()
            # Терминальный запуск сразу становится кандидатом на вытеснение,
            # но закреплённые активными потребителями не удаляются.
            await self._prune_runs()

    async def _run_agent(self, run: BackgroundAgentRun) -> None:
        async with self._semaphore:
            run.status = AgentStatus.RUNNING
            run.started_at = _utc_now()
            worker = await self.factory.create_dynamic_agent(
                name=run.agent_id,
                instructions=self.worker_instructions,
                model_key=run.model,
                tool_names=list(run.tools),
            )
            reported = getattr(worker, "_grid_missing_tools", None)
            missing = list(reported) if isinstance(reported, (list, tuple)) else []
            if missing:
                raise RuntimeError(
                    "AgentFactory did not resolve requested tools: "
                    + ", ".join(missing)
                )

            run_kwargs: Dict[str, Any] = {
                "context_id": f"ctx-{uuid.uuid4().hex[:12]}",
                # Bounded by the run's own timeout_seconds (_execute), not agent_timeout.
                "timeout": 0,
            }
            if self.user_id:
                # The worker acts for the user the host launched it for: its
                # tools must not fall back to another workspace's identity.
                run_kwargs["user_id"] = self.user_id
            result = await self.factory.run_agent_object_simple(
                worker,
                run.task_text,
                **run_kwargs,
            )
            run.final_output = self._truncate(str(result or ""))
            run.status = AgentStatus.COMPLETED

    def _truncate(self, text: str) -> str:
        if len(text) <= self.result_max_chars:
            return text
        omitted = len(text) - self.result_max_chars
        return (
            text[: self.result_max_chars] + f"\n\n... [truncated {omitted} characters]"
        )

    async def get_agents(
        self, agent_ids: Optional[Iterable[str]] = None
    ) -> Dict[str, Any]:
        runs = await self._select_runs(agent_ids)
        return {"agents": [self._serialize(run, include_result=True) for run in runs]}

    async def wait_agents(
        self,
        agent_ids: Iterable[str],
        *,
        timeout_seconds: float = 60.0,
        return_when: Literal["first", "all"] = "first",
    ) -> Dict[str, Any]:
        if timeout_seconds < 0 or timeout_seconds > 300:
            raise ValueError("timeout_seconds must be between 0 and 300")
        if return_when not in {"first", "all"}:
            raise ValueError("return_when must be 'first' or 'all'")

        runs = await self._select_runs(agent_ids, require_ids=True, pin=True)
        try:
            result = await self._wait_selected(
                runs, timeout_seconds=timeout_seconds, return_when=return_when
            )
        finally:
            # Пока потребитель ждал, его запуски нельзя было вытеснять; после
            # сериализации ответа закрепление снимается и включается очистка.
            for run in runs:
                self._unpin_run(run)
        await self._prune_runs()
        return result

    async def _wait_selected(
        self,
        runs: List[BackgroundAgentRun],
        *,
        timeout_seconds: float,
        return_when: Literal["first", "all"],
    ) -> Dict[str, Any]:
        if not self._wait_condition_met(runs, return_when):
            waiters = [asyncio.create_task(run.finished.wait()) for run in runs]
            try:
                mode = (
                    asyncio.FIRST_COMPLETED
                    if return_when == "first"
                    else asyncio.ALL_COMPLETED
                )
                done, pending = await asyncio.wait(
                    waiters,
                    timeout=timeout_seconds,
                    return_when=mode,
                )
                reason = "agent_event" if done else "wait_timeout"
                for waiter in pending:
                    waiter.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
                raise
        else:
            reason = "already_terminal"

        return {
            "reason": reason,
            "agents": [self._serialize(run, include_result=True) for run in runs],
        }

    async def interrupt_agent(
        self, agent_id: str, *, reason: str = ""
    ) -> Dict[str, Any]:
        run = await self._get_run(agent_id, pin=True)
        try:
            if run.status in TERMINAL_STATUSES:
                result = self._serialize(run, include_result=True)
            else:
                run.interrupt_reason = reason.strip() or "Interrupted by Codex."
                handle = run.handle
                if handle is not None:
                    handle.cancel()
                    await asyncio.gather(handle, return_exceptions=True)
                # A task cancelled before its coroutine gets its first scheduling turn
                # never executes _execute's finally block, so finalize it here as well.
                self._finalize_cancelled_run(run)
                result = self._serialize(run, include_result=True)
        finally:
            # Закрепление снимается после сериализации: потребитель уже получил
            # терминальный статус, и запуск снова доступен для вытеснения.
            self._unpin_run(run)
        await self._prune_runs()
        return result

    async def shutdown(self) -> None:
        async with self._lock:
            active = [
                run
                for run in self._runs.values()
                if run.status not in TERMINAL_STATUSES and run.handle is not None
            ]
        handles = [run.handle for run in active if run.handle is not None]
        for run in active:
            run.interrupt_reason = "Grid MCP server is shutting down."
            if run.handle is not None:
                run.handle.cancel()
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
            for run in active:
                self._finalize_cancelled_run(run)
        await self._prune_runs()
        cleanup = getattr(self.factory, "cleanup", None)
        if cleanup is not None:
            result = cleanup()
            if hasattr(result, "__await__"):
                await result

    async def _select_runs(
        self,
        agent_ids: Optional[Iterable[str]],
        *,
        require_ids: bool = False,
        pin: bool = False,
    ) -> List[BackgroundAgentRun]:
        ids = list(
            dict.fromkeys(
                str(agent_id).strip()
                for agent_id in (agent_ids or [])
                if str(agent_id).strip()
            )
        )
        if require_ids and not ids:
            raise ValueError("agent_ids must contain at least one agent ID")
        async with self._lock:
            if not ids:
                self._prune_runs_locked()
                runs = sorted(self._runs.values(), key=lambda run: run.created_at)
            else:
                missing = [agent_id for agent_id in ids if agent_id not in self._runs]
                if missing:
                    raise ValueError("Unknown agent IDs: " + ", ".join(missing))
                runs = [self._runs[agent_id] for agent_id in ids]
            if pin:
                for run in runs:
                    self._pin_run(run)
            return runs

    async def _prune_runs(self) -> None:
        async with self._lock:
            self._prune_runs_locked()

    def _prune_runs_locked(self) -> None:
        """Вытеснить старые терминальные запуски, не трогая активные и закреплённые."""
        now = _utc_now()
        terminal = [
            run for run in self._runs.values() if run.status in TERMINAL_STATUSES
        ]
        if self.terminal_ttl_seconds is not None:
            ttl = timedelta(seconds=self.terminal_ttl_seconds)
            for run in sorted(terminal, key=self._finished_key):
                if self._pins.get(run.agent_id, 0) > 0:
                    continue
                finished_at = run.finished_at or run.created_at
                if now - finished_at >= ttl:
                    self._runs.pop(run.agent_id, None)
        terminal = [
            run for run in self._runs.values() if run.status in TERMINAL_STATUSES
        ]
        excess = len(terminal) - self.max_terminal_runs
        if excess <= 0:
            return
        for run in sorted(terminal, key=self._finished_key):
            if excess <= 0:
                break
            if self._pins.get(run.agent_id, 0) > 0:
                continue
            self._runs.pop(run.agent_id, None)
            excess -= 1

    @staticmethod
    def _finished_key(run: BackgroundAgentRun) -> datetime:
        return run.finished_at or run.created_at

    def _pin_run(self, run: BackgroundAgentRun) -> None:
        self._pins[run.agent_id] = self._pins.get(run.agent_id, 0) + 1

    def _unpin_run(self, run: BackgroundAgentRun) -> None:
        remaining = self._pins.get(run.agent_id, 0) - 1
        if remaining > 0:
            self._pins[run.agent_id] = remaining
        else:
            self._pins.pop(run.agent_id, None)

    async def _get_run(
        self, agent_id: str, *, pin: bool = False
    ) -> BackgroundAgentRun:
        runs = await self._select_runs([agent_id], require_ids=True, pin=pin)
        return runs[0]

    @staticmethod
    def _wait_condition_met(runs: List[BackgroundAgentRun], return_when: str) -> bool:
        terminal = [run.status in TERMINAL_STATUSES for run in runs]
        return any(terminal) if return_when == "first" else all(terminal)

    @staticmethod
    def _finalize_cancelled_run(run: BackgroundAgentRun) -> None:
        if run.finished.is_set():
            return
        run.status = AgentStatus.INTERRUPTED
        run.error = run.interrupt_reason or "Agent was interrupted."
        run.finished_at = _utc_now()
        run.handle = None
        run.finished.set()

    @staticmethod
    def _serialize(run: BackgroundAgentRun, *, include_result: bool) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "agent_id": run.agent_id,
            "status": run.status.value,
            "model": run.model,
            "tools": list(run.tools),
            "timeout_seconds": run.timeout_seconds,
            "created_at": run.created_at.isoformat(),
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "deadline_at": run.deadline_at.isoformat(),
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "error": run.error,
        }
        if include_result and run.status in TERMINAL_STATUSES:
            payload["result"] = run.final_output
        return payload
