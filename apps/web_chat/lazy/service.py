"""The lazy tasks of a server: their plans, and the loop that runs their steps.

Between steps nothing runs: the loop sleeps until the earliest planned step
(or a change wakes it - a new task, an edit, a reading, a finished step),
then plans again and starts that step if it is still due. Planning is
arithmetic (core.lazy.planner); the only model calls are the steps' own.

A task spends its agent's subscription. The user's tasks form one pool per
subscription - the settings' own, and one for each other subscription their
agents run on - each planned on its own windows. One step runs at a time per
pool, so a ChatGPT task and a Claude Code task go side by side. When a step
ends the service

- writes what it took to the ledger: measured from the provider's readings
  before and after it when they are fresh, else estimated from its tokens -
  and a measured run calibrates the prices of later steps;
- applies its answer: a scout's size re-estimates the steps after it, a
  failed verification adds a fix and a second verification;
- or, for a step stopped short, keeps it pending to continue later, and backs
  off one that could not start.

A task done with a repeat sets up its next round: the same work with fresh
steps and a new chat, released at the series' next slot - an interval after this
round's own release, or the next local wall time (daily/weekly) - never before
it, and with the slots it missed while running skipped rather than queued.

The provider's readings also teach the user's own rates (core.lazy.forecast):
use between two readings that the pool's runs do not explain is the user's.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from core.lazy.estimate import SIZES, Calibration, checkpoint_of, kinds_for, size_in, sized, verdict_in
from core.lazy.history import HISTORY_SPAN, history as history_of
from core.lazy.model import PRIORITIES, Run, Settings, Step, Task, new_id
from core.lazy.planner import CHART_SPAN, Plan, plan
from core.lazy.routine import zone
from core.lazy.schedule import Schedule
from core.lazy.situation import FRESH, Situation, from_reading
from core.lazy.store import LazyStore
from core.lazy.windows import DAY, HOUR
from core.quota_telemetry import CLAUDE_CODE, QuotaReading, QuotaTelemetry, telemetry
from web_chat.lazy.accounts import (
    BY_ACCOUNT, _WINDOW_SETS, agent_choice, agent_choices, estimated_reading, pool_key, reports_windows,
    subscription_labels, subscriptions, windows_for,
)
from web_chat.lazy.runner import StepOutcome, StepRunner

logger = logging.getLogger("grid.web_chat.lazy")

#: The loop looks again at least this often, to follow forecasts and readings.
TICK = 300.0
#: A step that keeps failing to start or ending in errors is given up after this many tries.
MAX_ATTEMPTS = 4
#: How long a refused or failed step waits before it is tried again, per attempt.
BACKOFF = 15 * 60.0
#: Readings this far apart, in one period, teach the user's rates.
LEARN_SPAN = 30 * 60.0
#: Over its share by more than this, a running step is stopped.
TOLERANCE = 0.5
#: A series' own cap is spent over this rolling window of the ledger, ending now.
#: It is not aligned to any quota reset: a new round does not open a new budget.
SERIES_WINDOW = 7 * DAY


class LazyError(ValueError):
    """A request the lazy agents cannot take, in words for the user.

    ``code`` is the stable, machine-readable kind: the HTTP page shows only the
    words, a tool returns the code beside ``isError`` (tools/lazy_tools.py).
    """

    code = "invalid"


class LazyStale(LazyError):
    """The task moved since the caller read it; nothing was changed."""

    code = "stale"


class LazyProjectNotFound(LazyError):
    """The named project is not this user's (or no longer there)."""

    code = "project_not_found"


class LazyProjectArchived(LazyError):
    """The named project is archived: its notes are kept, its work is not added."""

    code = "project_archived"


class LazyProjectLocked(LazyError):
    """This round already works in a project's chat; moving it would leave that work behind."""

    code = "project_locked"


@dataclass
class Running:
    task_id: str
    step_id: str
    job: asyncio.Task
    started_at: float
    baseline: Optional[QuotaReading]
    account: str


class LazyAgents:
    def __init__(
        self,
        store: LazyStore,
        spaces: Any,
        *,
        usage: Any = None,
        quota: Optional[QuotaTelemetry] = None,
        runner: Optional[Any] = None,
        snapshot: Optional[Any] = None,
        clock: Callable[[], float] = time.time,
        tick: float = TICK,
    ) -> None:
        self.store = store
        self.spaces = spaces
        self.usage = usage
        self.quota = quota or telemetry()
        self.runner = runner or StepRunner(spaces, clock=clock)
        #: The server's one picture of subscriptions (web_chat.usage_snapshot); its
        #: ChatGPT reading replaces the token estimate as soon as one is fetched.
        self.snapshot = snapshot
        self.clock = clock
        self.tick = tick
        #: The step running in each pool: (user, subscription) -> its run.
        self._running: Dict[Tuple[str, str], Running] = {}
        #: Stops the user asked for, by task: read by the running step's watcher.
        self._stops: Dict[str, str] = {}
        self._learned: Dict[Tuple[str, str], Tuple[float, float, Optional[float]]] = {}
        self._wake: Optional[asyncio.Event] = None
        self._loop_task: Optional[asyncio.Task] = None
        self._event_loop: Optional[asyncio.AbstractEventLoop] = None
        self._unsubscribe: Optional[Callable[[], None]] = None
        #: Users whose subscriptions' windows this process has read already.
        self._windows_known: set = set()
        #: Serialises creations so the same ``request_id`` makes one task, not two.
        self._create_lock = threading.Lock()
        #: Serialises the read-check-write of one edit, so a change named against
        #: a version is decided once (the store's save is the last word still).
        self._edit_lock = threading.RLock()

    # -- lifecycle ---------------------------------------------------------------------
    async def start(self) -> None:
        self._event_loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._recover()
        stored = self.store.latest_reading(CLAUDE_CODE)
        if stored is not None and self.quota.latest(CLAUDE_CODE) is None:
            self.quota.publish(stored)
        self._unsubscribe = self.quota.subscribe(self._on_reading)
        self._loop_task = asyncio.create_task(self._loop(), name="lazy-agents")

    async def close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
        for task in [self._loop_task, *(running.job for running in self._running.values())]:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task

    def wake(self) -> None:
        if self._wake is None:
            return
        if self._event_loop is not None and self._event_loop.is_running():
            self._event_loop.call_soon_threadsafe(self._wake.set)
        else:
            self._wake.set()

    def _recover(self) -> None:
        """A step marked running when the server stopped continues from where it was."""
        for user_id in self.store.users():
            for task in self.store.tasks(user_id, finished=False):
                step = task.running_step
                if step is None:
                    continue
                step.status = "pending"
                step.resume = True
                step.reason = "Interrupted by a server restart"
                task.note(f"{step.title} was interrupted by a server restart; it will continue", kind="warning")
                self.store.save_task(task)

    async def _loop(self) -> None:
        while True:
            try:
                delay = await self._tick()
            except Exception:  # noqa: BLE001 - one bad tick must not end the loop
                logger.exception("Lazy agents' tick failed")
                delay = 60.0
            assert self._wake is not None
            self._wake.clear()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=delay)

    async def _tick(self) -> float:
        """Start every step that is due; how long until the next one is."""
        now = self.clock()
        delay = self.tick
        for user_id in self.store.users():
            await self._remember_windows(user_id)
            settings = self.store.settings(user_id)
            for account, tasks in self.pools(settings, self.store.tasks(user_id, finished=False)).items():
                if not tasks or (user_id, account) in self._running:
                    continue
                pool = self.pool_settings(settings, account)
                # Read the pool's windows before it is planned: a plan computed
                # on nothing but the token estimate never sees the room a step
                # needs, and never starts it.
                await self._read_reading(user_id, pool)
                current = self.plan_for(user_id, pool, tasks=tasks, offer=False)
                upcoming = current.next_placement()
                if upcoming is None:
                    continue
                if upcoming.start <= now + 1.0:
                    self._launch(user_id, upcoming.task_id, upcoming.step_id, pool)
                else:
                    delay = min(delay, upcoming.start - now)
        return max(1.0, delay)

    async def _remember_windows(self, user_id: str) -> None:
        """Read the user's subscriptions once per process, so their pools know their periods.

        A task may outlive the page that created it, and the server may restart:
        without this, a declared subscription would be planned on the default
        pair until someone opened the page. The same pass re-points tasks whose
        agent has moved to another of its own subscriptions.
        """
        if user_id in self._windows_known:
            return
        try:
            async with self.spaces.use(user_id) as space:
                subscriptions(space)
                self._sync_accounts(user_id, space)
        except Exception:  # noqa: BLE001 - an unreadable space keeps the default windows
            logger.debug("Could not read subscriptions for %s", user_id, exc_info=True)
        self._windows_known.add(user_id)

    async def _read_reading(self, user_id: str, settings: Settings) -> None:
        """A pool that reports its windows plans on them: read them when they are due.

        The Claude Code login is never probed behind the user's back: that read
        spends a little quota, and the local telemetry already reports it.
        """
        if self.snapshot is None or settings.account == CLAUDE_CODE:
            return
        ensure = getattr(self.snapshot, "ensure_account", None)
        if ensure is not None:
            with suppress(Exception):  # a failed read plans on the estimate, as before
                await ensure(user_id, settings.account)
        # A subscription's reading is as much a fact as the login's: keep it,
        # so the plan survives a restart and the user's rates learn from it.
        reading = None
        current = getattr(self.snapshot, "reading_for_account", None)
        if current is not None:
            with suppress(Exception):
                reading = current(user_id, settings.account)
        if reading is not None:
            self._keep_reading(reading)

    def _keep_reading(self, reading: QuotaReading) -> None:
        """Store *reading* when it is newer than the one kept for its account."""
        kept = self.store.latest_reading(reading.account)
        if kept is None or reading.observed_at > kept.observed_at:
            self._on_reading(reading)

    async def ensure_fresh(self, user: Any) -> None:
        """Before the page shows a picture, read the free sources this user may see."""
        if self.snapshot is None:
            return
        refresh = getattr(self.snapshot, "refresh_free", None)
        if refresh is not None:
            with suppress(Exception):  # the page still shows cached numbers and their age
                await refresh(user)

    # -- the picture ---------------------------------------------------------------------
    def situation(self, user_id: str, settings: Settings) -> Situation:
        now = self.clock()
        key = pool_key(settings.account, user_id)
        specs = windows_for(settings.account)
        reading, estimate = self._reading_now(user_id, settings.account)
        if reading is None and settings.account != CLAUDE_CODE and not reports_windows(settings.account):
            # A plan that reports nothing is counted from the user's tokens.
            reading = estimated_reading(
                self.usage, user_id, settings, now, specs=specs,
                source=settings.account.removeprefix("subscription:"),
            )
        reserved: Dict[str, float] = {}
        running = self._running.get((user_id, settings.account))
        if running is not None:
            task = self.store.task(user_id, running.task_id)
            step = task.step(running.step_id) if task else None
            if step is not None:
                reserved = self.calibration(settings.account, user_id).cost(step.tokens, windows_for(settings.account))
        # A monthly window must see the runs of its own month, not a week's.
        span = max(8 * DAY, specs.budget().length + DAY)
        return from_reading(
            reading, account=key, runs=self.store.runs(key, now - span), reserved=reserved,
            rates=self.store.rates(user_id), routine=settings.routine, now=now, estimate=estimate,
            specs=specs,
        )

    def _reading_now(self, user_id: str, account: str) -> Tuple[Optional[QuotaReading], bool]:
        """(reading, whether it is a token estimate) for the pool of *account*.

        The server's picture answers for every subscription it reads; when it
        has none yet - a restart before the first read of the process - the
        reading kept in the ledger is the last known truth, not a fresh guess.
        """
        if account == CLAUDE_CODE:
            return self.quota.latest(CLAUDE_CODE) or self.store.latest_reading(CLAUDE_CODE), False
        if self.snapshot is not None and getattr(self.snapshot, "reading_for_account", None) is not None:
            with suppress(Exception):
                reading = self.snapshot.reading_for_account(user_id, account)
            if reading is not None:
                return reading, False
        stored = self.store.latest_reading(pool_key(account, user_id))
        if stored is not None and reports_windows(account):
            return stored, False
        return None, True

    def _latest_reading(self, user_id: str, account: str) -> Optional[QuotaReading]:
        """The newest reading of *account*, whatever kind of subscription it is."""
        reading, _estimate = self._reading_now(user_id, account)
        return reading

    def calibration(self, account: str, user_id: str) -> Calibration:
        return self.store.calibration(pool_key(account, user_id))

    # -- pools: one per subscription the user's tasks spend ------------------------------
    @staticmethod
    def pools(settings: Settings, tasks: List[Task]) -> Dict[str, List[Task]]:
        """*tasks* by the subscription each spends, the settings' own first.

        A task spends its agent's subscription (``Task.account``); one created
        before tasks had their own, or on the settings' subscription, has none
        and spends the settings' one. Each pool is planned on its own windows
        and runs one step at a time, beside the others.
        """
        pools: Dict[str, List[Task]] = {settings.account: []}
        for task in tasks:
            pools.setdefault(task.account or settings.account, []).append(task)
        return pools

    @staticmethod
    def pool_settings(settings: Settings, account: str) -> Settings:
        """*settings* for the pool of *account*: the same hours, shares and pause."""
        return settings if account == settings.account else replace(settings, account=account)

    # -- which of its agent's subscriptions a task spends --------------------------------
    def _account_room(self, user_id: str, settings: Settings, account: str) -> Optional[float]:
        """The free room of a subscription now, in its tightest window; None when it is spent."""
        situation = self.situation(user_id, self.pool_settings(settings, account))
        if situation.status == "rejected":
            return None
        rooms = [100.0 - window.used for window in situation.windows.values()]
        room = min(rooms) if rooms else 100.0
        return room if room > 0 else None

    def _pick_account(
        self, user_id: str, settings: Settings, accounts: tuple, current: Optional[str]
    ) -> Optional[str]:
        """Which of an agent's own subscriptions *accounts* a task should spend now.

        The agent's own order is its preference: the first subscription with
        room keeps the work. Only when that one is spent (the provider refused
        it, or a window has nothing left) does the task move to another of the
        agent's subscriptions - the one with the most room - instead of waiting
        for a pool that cannot run it while another one could.
        """
        if not accounts:
            return current
        if current in accounts and self._account_room(user_id, settings, current) is not None:
            return current
        best: Optional[str] = None
        best_room: Optional[float] = None
        for account in accounts:
            room = self._account_room(user_id, settings, account)
            if room is None:
                continue
            if best_room is None or room > best_room:
                best, best_room = account, room
        if best is not None:
            return best
        # Nothing has room: keep the task where it is if the agent could still
        # run there (the pool waits for a reset), else move it to its first.
        return current if current in accounts else accounts[0]

    def _sync_accounts(self, user_id: str, space: Any) -> None:
        """Point the settings and every open task at a subscription its agent can spend.

        An agent may name models on several subscriptions; that is one agent
        with several pools, not a fixed home. When the one a task spends is
        spent (or no agent runs on the settings' own any more), both follow the
        agent: the task keeps the work, the pool it lands in is the one with
        room now.
        """
        try:
            tasks = self.store.tasks(user_id, finished=False)
        except Exception:  # noqa: BLE001 - an unreadable ledger changes nothing
            return
        choices: Dict[str, Any] = {}
        for task in tasks:
            if not task.system or not task.agent:
                continue
            try:
                choices[task.id] = agent_choice(space, task.system, task.agent)
            except Exception:  # noqa: BLE001 - one broken agent leaves its task alone
                continue
        if not choices:
            return
        offered: List[str] = []
        for choice in choices.values():
            for account in choice.accounts:
                if account not in offered:
                    offered.append(account)
        settings = self.store.settings(user_id)
        if offered and settings.account not in offered and self.store.has_settings(user_id):
            # The settings' own subscription has no agent on it any more: the
            # page would show a pool nobody can work in.
            settings = replace(settings, account=offered[0])
            self.store.save_settings(user_id, settings)
        for task in tasks:
            choice = choices.get(task.id)
            if choice is None or not choice.accounts:
                continue
            current = task.account or settings.account
            target = self._pick_account(user_id, settings, choice.accounts, current)
            wanted = None if target == settings.account else target
            if wanted != task.account:
                # The page names the subscription a task spends from its own
                # field, so the move needs no note: it is visible where it matters.
                task.account = wanted
                self.store.save_task(task)

    def plan_for(self, user_id: str, settings: Settings, *, tasks: Optional[List[Task]] = None, offer: bool = True) -> Plan:
        """The plan of the pool *settings* names; its tasks unless *tasks* are given."""
        if tasks is None:
            primary = self.store.settings(user_id).account
            tasks = [
                task for task in self.store.tasks(user_id, finished=False)
                if (task.account or primary) == settings.account
            ]
        return plan(
            tasks, settings, self.situation(user_id, settings), self.store.rates(user_id),
            self.calibration(settings.account, user_id), offer=offer,
            series_spend=self.series_spend(user_id, settings, tasks),
        )

    def series_spend(
        self, user_id: str, settings: Settings, pool: Optional[List[Task]] = None, *, now: Optional[float] = None
    ) -> Dict[str, float]:
        """Weekly points each series spent in the rolling window to *now*, from the ledger.

        The ledger is the source of truth - not the steps of whichever round is
        open - so a new round does not get a fresh cap and a measured, estimated
        or interrupted run all count the same. A task that does not repeat is
        not a series (its cap keeps counting its own steps in the planner).

        Nothing is read unless some task in *pool* (the plan's own tasks) has
        both a cap and a series: the usual task costs no extra query at all.
        """
        tasks = self.store.tasks(user_id, finished=False) if pool is None else pool
        if not any(task.cap is not None and task.series_id for task in tasks):
            return {}
        moment = self.clock() if now is None else now
        series = {task.id: task.series_id for task in self.store.tasks(user_id) if task.series_id}
        account = pool_key(settings.account, user_id)
        # A series' cap is counted in the subscription's longest window, whatever it is.
        budget_window = windows_for(settings.account).budget().name
        spent: Dict[str, float] = {}
        for run in self.store.runs(account, moment - SERIES_WINDOW):
            key = series.get(run.task_id)
            if key is None:
                continue
            spent[key] = spent.get(key, 0.0) + run.used.get(budget_window, 0.0)
        return spent

    def settings_for(
        self, user_id: str, space: Any = None, timezone: Optional[str] = None, *, persist: bool = True
    ) -> Settings:
        """The user's settings; a first visit picks the subscription their agents run on.

        *persist* False answers the same question without writing the chosen
        defaults: a call that saves nothing (``preview_new``) must not leave the
        settings row of a first visit behind.
        """
        if self.store.has_settings(user_id) or space is None:
            return self.store.settings(user_id)
        settings = Settings()
        accounts = [choice.account for choice in agent_choices(space) if choice.account]
        if settings.account not in accounts and accounts:
            settings.account = accounts[0]
        if timezone:
            settings.routine = replace(settings.routine, timezone=timezone)
        if persist:
            self.store.save_settings(user_id, settings)
        return settings

    def state(self, user_id: str, space: Any, *, timezone: Optional[str] = None) -> dict:
        """Everything the page shows: settings, the windows now, the plan, the tasks, the agents."""
        settings = self.settings_for(user_id, space, timezone)
        # A task whose agent has several subscriptions follows the one with
        # room, and the page must show where the work really runs.
        self._sync_accounts(user_id, space)
        settings = self.store.settings(user_id)
        tasks = self.store.tasks(user_id)
        pictures = []
        for account, pool_tasks in self.pools(settings, [task for task in tasks if not task.finished]).items():
            pool = self.pool_settings(settings, account)
            pool_situation = self.situation(user_id, pool)
            pool_plan = plan(
                pool_tasks, pool, pool_situation, self.store.rates(user_id), self.calibration(account, user_id),
                # The page shows the same budget the loop plans with: a series'
                # cap is spent from the ledger here too, or a capped series
                # would look on track while the runner blocks it.
                series_spend=self.series_spend(user_id, pool, pool_tasks, now=pool_situation.now),
            )
            pictures.append((pool, pool_situation, pool_plan))
        _, situation, current = pictures[0]
        calibration = self.calibration(settings.account, user_id)
        merged = current.to_dict()
        for _, _, other in pictures[1:]:
            extra = other.to_dict()
            merged["placements"] = sorted([*merged["placements"], *extra["placements"]], key=lambda p: p.get("start") or 0)
            merged["tasks"] = {**merged["tasks"], **extra["tasks"]}
        running = next((run for (owner, _), run in self._running.items() if owner == user_id), None)
        # Every subscription the server has, not a list of vendors kept on the page:
        # the create form offers these, and a task's own subscription is named from them.
        offered = subscriptions(space)
        labels = {subscription.key: subscription.label for subscription in offered}
        return {
            "now": self.clock(),
            "settings": settings.to_dict(),
            "account": self._account_view(user_id, settings, situation, labels),
            "windows": self._windows_view(settings, situation, current),
            # The other subscriptions the user's tasks spend, each with its own windows.
            "pools": [
                {"account": self._account_view(user_id, pool, pool_situation, labels),
                 "windows": self._windows_view(pool, pool_situation, pool_plan)}
                for pool, pool_situation, pool_plan in pictures[1:]
                if pool_plan.tasks
            ],
            "plan": merged,
            # The same chart backwards: the steps that ran and the use the
            # subscription reported while they did.
            "history": self.history_view(user_id, [pool.account for pool, _situation, _plan in pictures], situation),
            # The user's hours over the chart, in their own zone: the page draws them as they are.
            "my_hours": [list(span) for span in settings.routine.intervals(situation.now - HOUR, situation.now + CHART_SPAN)],
            "tasks": [
                self._task_view(
                    task, self.calibration(task.account or settings.account, user_id),
                    labels, windows_for(task.account or settings.account),
                )
                for task in reversed(tasks)
            ],
            "running": {"task_id": running.task_id, "step_id": running.step_id, "started_at": running.started_at} if running else None,
            "agents": [choice.to_dict() for choice in agent_choices(space)],
            "subscriptions": [subscription.to_dict() for subscription in offered],
            "sizes": {size: {kind: {"tokens": t, "minutes": m} for kind, (t, m) in kinds.items()} for size, kinds in SIZES.items()},
        }

    def history_view(self, user_id: str, accounts: List[str], situation: Situation) -> dict:
        """What the agents did over the span behind now, for the history chart.

        The rows follow the plan's own window set - the subscription the page
        draws - while the steps come from every pool, so a task that ran on
        another subscription is still shown where it happened. Both sources are
        the ledger's: the runs it kept, and the readings the provider gave.
        """
        now = self.clock()
        since = now - HISTORY_SPAN
        runs: List[Run] = []
        readings: List[QuotaReading] = []
        for account in dict.fromkeys(accounts):
            key = pool_key(account, user_id)
            runs.extend(self.store.runs(key, since))
            readings.extend(self.store.readings(key, since))
        return history_of(runs, readings, situation.specs, now, HISTORY_SPAN)

    def _account_view(self, user_id: str, settings: Settings, situation: Situation, labels: dict) -> dict:
        calibration = self.calibration(settings.account, user_id)
        return {
            "key": settings.account,
            "label": labels.get(settings.account, BY_ACCOUNT.get(settings.account).label
                                if settings.account in BY_ACCOUNT else settings.account),
            "mode": situation.mode,
            "observed_at": situation.observed_at,
            "status": situation.status,
            "overage_allowed": situation.overage_allowed,
            "calibrated_runs": calibration.samples,
            "learned_readings": self.store.rates(user_id).samples,
        }

    @staticmethod
    def _windows_view(settings: Settings, situation: Situation, current: Plan) -> dict:
        windows = {}
        for name, spec in situation.specs.items():
            now_window = situation.windows[name]
            allowance = settings.allowance(name)
            plan_window = current.windows.get(name) or {}
            periods = plan_window.get("periods") or []
            projected = periods[0] if periods else {}
            windows[name] = {
                "label": spec.label,
                **now_window.to_dict(),
                "share": allowance.share,
                "safety": allowance.safety,
                "forecast": round(max(0.0, projected.get("user", now_window.user) - now_window.user), 2),
                "room": projected.get("room", 0.0),
            }
        return windows

    @staticmethod
    def _task_view(task: Task, calibration: Calibration, labels: dict, specs=None) -> dict:
        data = task.to_dict()
        data["account_label"] = (labels.get(task.account, task.account) if task.account else None)
        for step, view in zip(task.steps, data["steps"]):
            view["title"] = step.title
            view["estimate"] = {
                name: round(points, 2) for name, points in calibration.cost(step.tokens, specs).items()
            }
        return data

    # -- tasks ---------------------------------------------------------------------------
    def draft(self, user_id: str, space: Any, payload: dict, *, persist_settings: bool = True) -> Task:
        """A task as the form describes it, checked but not saved.

        *persist_settings* False keeps a preview from writing the defaults a
        first visit would otherwise record.
        """
        settings = self.settings_for(user_id, space, persist=persist_settings)
        title = str(payload.get("title") or "").strip()
        system, agent = payload.get("system"), payload.get("agent")
        if not system or not agent:
            raise LazyError("Pick the agent that does the work.")
        choice = agent_choice(space, system, agent)
        if choice.problem:
            raise LazyError(choice.problem)
        if choice.account is None:
            raise LazyError(f"{choice.label} does not run on a subscription lazy agents can spend.")
        size = payload.get("size") or "M"
        if size not in SIZES:
            raise LazyError(f"Unknown size: {size}.")
        priority = payload.get("priority") or "normal"
        if priority not in PRIORITIES:
            raise LazyError(f"Unknown priority: {priority}.")
        # A task may be made already on pause: "prepare it, do not start it" is
        # then one atomic save, not a create that has to be caught before the
        # loop's next tick (a pause after the save is a race - the first step
        # may already be running). The state is set here, before any save, so
        # nothing ever sees an active task that was meant to wait.
        status = payload.get("status") or "active"
        if status not in ("active", "paused"):
            raise LazyError(f"Unknown status: {status}. Use active or paused.")
        now = self.clock()
        calendar = _repeat_calendar(payload.get("repeat"), settings.routine.timezone)
        # A calendar rule has a wall time to wait for, so the series' first
        # round is released at its next slot, derived here from the typed rule
        # (never taken from the model's epoch). An interval, or a task with no
        # rule, opens at once: only the plan holds it. An explicit release wins.
        release = _moment(payload.get("not_before"), settings.routine.timezone)
        if release is None and calendar is not None:
            release = Schedule.from_dict(calendar).first_release(now)
        task = Task(
            id=new_id("lazy"),
            user_id=user_id,
            title=title[:160] or "Untitled task",
            brief=str(payload.get("brief") or "")[:8000],
            acceptance=str(payload.get("acceptance") or "")[:2000],
            optional=str(payload.get("optional") or "")[:2000],
            deadline=_deadline(payload.get("deadline")),
            priority=priority,
            size=size,
            system=system,
            agent=agent,
            status=status,
            cap=_points(payload.get("cap")),
            repeat=_repeat(payload.get("repeat_hours")),
            repeat_calendar=calendar,
            not_before=release,
            # Whose project the work belongs to; checked here, for the page's
            # API and the tools alike, against this user's own project store.
            project_id=_checked_project(space, payload.get("project_id")),
            request_id=_request_id(payload.get("request_id")),
            # The agent's subscription; None when it is the settings' own.
            account=None if choice.account == settings.account else choice.account,
            created_at=now,
            updated_at=now,
        )
        if task.repeats:
            # The first round opens the series; every later round keeps its id.
            task.series_id = task.id
        for index, kind in enumerate(kinds_for(task.optional), start=1):
            task.steps.append(Step.make(kind, size, index, optional=kind == "extra"))
        return task

    def create_task(self, user_id: str, space: Any, payload: dict) -> Task:
        task, _created = self.create_or_get(user_id, space, payload)
        return task

    def create_or_get(self, user_id: str, space: Any, payload: dict) -> Tuple[Task, bool]:
        """The task *payload* describes, and whether it was made now.

        ``request_id`` makes creation idempotent: a retry - a timed-out answer,
        a repeated turn, two calls in one answer - returns the task the first
        call made, unchanged, instead of a second copy. Without one every call
        makes a task, as before.
        """
        if not str(payload.get("title") or "").strip():
            raise LazyError("Give the task a title.")
        request_id = _request_id(payload.get("request_id"))
        if not request_id:
            task = self.draft(user_id, space, payload)
            task.note("Created paused" if task.status == "paused" else "Created")
            self.store.save_task(task)
            self.wake()
            return task, True
        # One lookup-and-insert at a time: two calls with one key (two threads of
        # one answer, or two servers on one store) must meet the first task, not
        # make a second. The store's insert is the promise's last word: its
        # transaction and unique key decide the winner across processes too.
        with self._create_lock:
            existing = self.store.task_by_request(user_id, request_id)
            if existing is not None:
                return existing, False
            task = self.draft(user_id, space, {**payload, "request_id": request_id})
            task.note("Created paused" if task.status == "paused" else "Created")
            if not self.store.save_new_task(task):
                existing = self.store.task_by_request(user_id, request_id)
                if existing is None:
                    raise LazyError("The task could not be saved: its request_id is taken.")
                return existing, False
        self.wake()
        return task, True

    def preview_new(self, user_id: str, space: Any, payload: dict) -> dict:
        """Where a task like this would land among the others - nothing is saved."""
        task = self.draft(user_id, space, payload, persist_settings=False)
        settings = self.store.settings(user_id)
        settings = self.pool_settings(settings, task.account or settings.account)
        tasks = self.pools(self.store.settings(user_id), self.store.tasks(user_id, finished=False)).get(settings.account, [])
        before = self.plan_for(user_id, settings, tasks=tasks, offer=False)
        after = self.plan_for(user_id, settings, tasks=[*tasks, task])
        calibration = self.calibration(settings.account, user_id)
        others = [
            {"task_id": other.id, "title": other.title, "before": before.tasks[other.id].to_dict(), "after": after.tasks[other.id].to_dict()}
            for other in tasks
            if other.id in before.tasks and other.id in after.tasks
            and before.tasks[other.id].state != after.tasks[other.id].state
        ]
        return {
            "plan": after.tasks[task.id].to_dict(),
            "steps": [
                {"kind": step.kind, "title": step.title, "tokens": step.tokens, "minutes": step.minutes,
                 "estimate": {
                     name: round(points, 2)
                     for name, points in calibration.cost(step.tokens, windows_for(settings.account)).items()
                 }}
                for step in task.steps
            ],
            "placements": [p.to_dict() for p in after.placements if p.task_id == task.id],
            "others": others,
        }

    def task(self, user_id: str, task_id: str) -> Task:
        task = self.store.task(user_id, task_id)
        if task is None:
            raise KeyError(task_id)
        return task

    def preview(self, user_id: str, task_id: str, changes: dict) -> dict:
        """What *changes* would do to this task's plan and to the others' - nothing is saved."""
        primary = self.store.settings(user_id)
        current = self.store.task(user_id, task_id)
        settings = self.pool_settings(primary, (current.account if current else None) or primary.account)
        tasks = self.pools(primary, self.store.tasks(user_id, finished=False)).get(settings.account, [])
        before = self.plan_for(user_id, settings, tasks=tasks)
        trial_tasks, trial_settings = list(tasks), settings
        if "task" in changes or any(key in changes for key in EDITABLE):
            target = next((t for t in tasks if t.id == task_id), None)
            if target is None:
                raise KeyError(task_id)
            edited = _edited(_copy(target), changes.get("task", changes), self.clock(), self.store.settings(user_id).routine.timezone)
            trial_tasks = [edited if t.id == task_id else t for t in tasks]
        if "settings" in changes:
            trial_settings = _with_settings(settings, changes["settings"])
        after = plan(
            trial_tasks, trial_settings, self.situation(user_id, trial_settings), self.store.rates(user_id),
            self.calibration(trial_settings.account, user_id),
            series_spend=self.series_spend(user_id, trial_settings, trial_tasks),
        )
        others = []
        for other in tasks:
            if other.id == task_id:
                continue
            was, now = before.tasks.get(other.id), after.tasks.get(other.id)
            if was and now and (was.state != now.state or abs((was.finish_at or 0) - (now.finish_at or 0)) > 60):
                others.append({"task_id": other.id, "title": other.title, "before": was.to_dict(), "after": now.to_dict()})
        return {
            "before": before.tasks[task_id].to_dict() if task_id in before.tasks else None,
            "after": after.tasks[task_id].to_dict() if task_id in after.tasks else None,
            "others": others,
        }

    def update_task(
        self,
        user_id: str,
        task_id: str,
        changes: dict,
        *,
        expected_version: Optional[int] = None,
        space: Any = None,
    ) -> Task:
        """*task_id* with *changes* applied and saved; a stale caller is refused.

        ``expected_version`` is the ``Task.version`` the caller read: when the
        task moved since - a step ran, the user edited it, a series round was
        made - nothing is changed and :class:`LazyStale` is raised, so a slow
        edit cannot overwrite what it did not see.

        The check and the save are one step: the store writes only when the
        version is still the one read, so two racing callers cannot both win.
        A named project is checked against this user's own projects, so the
        page's API takes the same path as the tools.
        """
        with self._edit_lock:
            task = self.task(user_id, task_id)
            _check_version(task, expected_version)
            if task.finished:
                raise LazyError("This task is finished.")
            if "project_id" in changes:
                project = _checked_project(space, changes["project_id"])
                if project != task.project_id:
                    self._refuse_project_move(task, space)
                changes = {**changes, "project_id": project}
            status = changes.get("status")
            task = _edited(task, changes, self.clock(), self.store.settings(user_id).routine.timezone)
            if status == "paused" and self._is_running(user_id, task_id):
                self._stops[task_id] = "Paused by you"
            if not self.store.save_task(task, expected_version=int(task.version or 0)):
                raise LazyStale("The task changed since you read it. Read it again and repeat the change.")
        self.wake()
        return task

    def _refuse_project_move(self, task: Task, space: Any) -> None:
        """Refuse to move work that already has a chat - or a running step - elsewhere.

        A step's chat is made in the task's project and every later step of the
        task continues it (``web_chat.lazy.runner.ensure_conversation``). Changing
        the task's project would leave that chat, and everything written in it, in
        the old project while the task claims the new one - silently. So the move
        is refused while the work lives somewhere: stop (or finish) this task and
        start another for the other project.
        """
        if self._is_running(task.user_id, task.id):
            raise LazyProjectLocked(
                "A step of this task is running in its project: pause or cancel it before moving it. "
                "Start a new task to work in another project."
            )
        if not task.conversation_id:
            return
        manager = getattr(space, "context_manager", None)
        still_there = True  # without the space, assume the work is there: refuse, never guess
        if manager is not None:
            try:
                still_there = bool(manager().has_context(task.conversation_id))
            except Exception:  # noqa: BLE001 - a check that cannot run is not a yes
                still_there = True
        if still_there:
            raise LazyProjectLocked(
                "This task already worked in a chat of its project: moving it would leave that work behind. "
                "Start a new task for the other project."
            )

    def cancel(self, user_id: str, task_id: str, *, expected_version: Optional[int] = None) -> Task:
        """Stop *task_id* for good; a stale caller is refused, as on an edit."""
        with self._edit_lock:
            task = self.task(user_id, task_id)
            _check_version(task, expected_version)
            if task.finished:
                return task
            if self._is_running(user_id, task_id):
                self._stops[task_id] = "Cancelled by you"
            task.status = "cancelled"
            for step in task.steps:
                if step.status == "pending":
                    step.status = "skipped"
            task.note("Cancelled", kind="warning")
            task.updated_at = self.clock()
            if not self.store.save_task(task, expected_version=int(task.version or 0)):
                raise LazyStale("The task changed since you read it. Read it again and cancel it.")
        self.wake()
        return task

    # -- a series of rounds ---------------------------------------------------------------
    def series_tasks(self, user_id: str, ref: str) -> List[Task]:
        """The rounds of the series *ref* names, or the one task *ref* names.

        A repeating task's series is addressed by the id of its first round -
        the same id every later round keeps (``Task.series_id``). A task that
        runs once is a series of one, addressed by its own id.
        """
        tasks = self.store.tasks(user_id)
        rounds = [task for task in tasks if task.series_id == ref]
        if rounds:
            return rounds
        single = next((task for task in tasks if task.id == ref), None)
        if single is None:
            raise KeyError(ref)
        return [single]

    def update_series(
        self,
        user_id: str,
        ref: str,
        changes: dict,
        *,
        expected_version: Optional[int] = None,
        space: Any = None,
    ) -> List[Task]:
        """Apply *changes* to the round of the series *ref* that is still open.

        The next round is made from this one when it ends, so editing the open
        round is editing the series. A finished series has nothing to edit.
        """
        with self._edit_lock:
            rounds = [task for task in self.series_tasks(user_id, ref) if not task.finished]
            if not rounds:
                raise LazyError("This task is finished.")
            _check_version(rounds[0], expected_version)
            return [self.update_task(user_id, task.id, changes, space=space) for task in rounds]

    def cancel_series(self, user_id: str, ref: str, *, expected_version: Optional[int] = None) -> List[Task]:
        """Cancel the series *ref* names: its open round now, and no round after it."""
        with self._edit_lock:
            rounds = self.series_tasks(user_id, ref)
            open_rounds = [task for task in rounds if not task.finished]
            if not open_rounds:
                return []
            _check_version(open_rounds[0], expected_version)
            return [self.cancel(user_id, task.id) for task in open_rounds]

    def delete(self, user_id: str, task_id: str) -> None:
        if self._is_running(user_id, task_id):
            raise LazyError("A step of this task is running: cancel it first.")
        if not self.store.delete_task(user_id, task_id):
            raise KeyError(task_id)

    def apply(self, user_id: str, task_id: str, change: dict, *, space: Any = None) -> None:
        """Take one of the plan's ways out: a change to the task, or to the settings."""
        if "settings" in change:
            self.update_settings(user_id, _with_settings(self.store.settings(user_id), change["settings"]).to_dict())
        if "task" in change:
            self.update_task(user_id, task_id, change["task"], space=space)

    def update_settings(self, user_id: str, payload: dict) -> Settings:
        current = self.store.settings(user_id)
        merged = {**current.to_dict(), **{key: value for key, value in payload.items() if value is not None}}
        if "allowances" in payload:
            merged["allowances"] = {**current.to_dict()["allowances"], **payload["allowances"]}
        settings = Settings.from_dict(merged)
        if (
            settings.account not in BY_ACCOUNT
            and settings.account not in _WINDOW_SETS
            and not settings.account.startswith("subscription:")
        ):
            # A provider the server has configured is a known subscription even
            # when no agent runs on it yet: its account is ``subscription:<name>``.
            raise LazyError("Unknown subscription.")
        if settings.account != current.account:
            # A task without its own subscription spent the settings' one: it
            # keeps spending that one, not the one picked now.
            for task in self.store.tasks(user_id, finished=False):
                if task.account is None:
                    task.account = current.account
                elif task.account == settings.account:
                    task.account = None
                else:
                    continue
                self.store.save_task(task)
        if settings.paused and not current.paused:
            for running in self._running.values():
                if self.store.task(user_id, running.task_id) is not None:
                    self._stops[running.task_id] = "Lazy agents were paused"
        self.store.save_settings(user_id, settings)
        self.wake()
        return settings

    def _is_running(self, user_id: str, task_id: str) -> bool:
        return any(owner == user_id and run.task_id == task_id for (owner, _), run in self._running.items())

    # -- running a step -----------------------------------------------------------------
    def _launch(self, user_id: str, task_id: str, step_id: str, settings: Settings) -> None:
        task = self.store.task(user_id, task_id)
        step = task.step(step_id) if task else None
        if task is None or step is None or step.status != "pending":
            return
        now = self.clock()
        step.status = "running"
        step.started_at = now
        step.attempts += 1
        step.reason = ""
        task.retry_at = None
        task.updated_at = now
        task.note(f"{step.title} started" + (" (continuing)" if step.resume else ""), kind="run")
        self.store.save_task(task)
        account = pool_key(settings.account, user_id)
        baseline = self._latest_reading(user_id, settings.account) if reports_windows(settings.account) else None
        job = asyncio.create_task(self._run(user_id, task, step, settings), name=f"lazy-{task_id}-{step_id}")
        key = (user_id, settings.account)
        self._running[key] = Running(task_id, step_id, job, now, baseline, account)

        def finished(_job: asyncio.Task) -> None:
            self._running.pop(key, None)
            self._stops.pop(task_id, None)
            self.wake()

        job.add_done_callback(finished)

    async def _run(self, user_id: str, task: Task, step: Step, settings: Settings) -> None:
        try:
            async with self.spaces.use(user_id) as space:
                choice = agent_choice(space, task.system or "", task.agent or "")
            # The step runs on the agent's own chain; the pool it is planned in is
            # one of the subscriptions that chain names. A task that moved to
            # another of its agent's subscriptions is not refused for the one it
            # used to spend.
            if not self._spends(choice, settings.account):
                outcome = StepOutcome(
                    "refused", self.clock(), self.clock(),
                    reason=choice.problem or (
                        f"{choice.label} no longer runs on the "
                        f"{BY_ACCOUNT[settings.account].label if settings.account in BY_ACCOUNT else settings.account}"
                    ),
                )
            else:
                outcome = await self.runner.run(
                    task, step, settings,
                    should_stop=lambda: self._should_stop(user_id, task.id, settings),
                    on_conversation=lambda context_id: self._remember_conversation(user_id, task.id, context_id),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - recorded on the step, retried with back-off
            logger.exception("Lazy step %s/%s failed", task.id, step.id)
            outcome = StepOutcome("error", self.clock(), self.clock(), reason=str(exc) or type(exc).__name__)
        self.finish(user_id, task.id, step.id, outcome, settings)

    @staticmethod
    def _spends(choice: Any, account: str) -> bool:
        """Whether *choice*'s agent can work while spending the pool *account*."""
        if choice.account is None and not getattr(choice, "accounts", ()):
            return False
        return choice.account == account or account in (getattr(choice, "accounts", ()) or ())

    def _remember_conversation(self, user_id: str, task_id: str, context_id: str) -> None:
        """Point the task at the chat its step works in - without undoing a concurrent change.

        A last-write-wins save here could put back an old status, project or
        plan: the runner reports the chat while the loop and the user are
        changing the same task, and their edit is newer than this read. So the
        write is a compare-and-swap on the version it just read: if the task
        moved in between, nothing is written and the fresh task is read again.
        What survives is only this one field, set on the current task.

        The retry is bounded: on a task being edited faster than this can win
        (three rounds) the chat is not recorded this time; every later step of
        the task calls this again (``ensure_conversation``), so the link is
        made then, and no change of anyone else's is ever lost for it.
        """
        for _ in range(3):
            task = self.store.task(user_id, task_id)
            if task is None or task.conversation_id == context_id:
                return
            task.conversation_id = context_id
            if self.store.save_task(task, expected_version=int(task.version or 0)):
                return
        logger.warning("Lazy task %s moved while its chat was recorded; left for the next step", task_id)
    def _should_stop(self, user_id: str, task_id: str, settings: Settings) -> Optional[str]:
        if task_id in self._stops:
            return self._stops[task_id]
        if self.store.settings(user_id).paused:
            return "Lazy agents were paused"
        running = self._running.get((user_id, settings.account))
        if running is None or not reports_windows(settings.account):
            return None
        reading = self._latest_reading(user_id, settings.account)
        if reading is None or reading.observed_at < running.started_at:
            return None
        if reading.status == "rejected":
            return "The subscription refused: its limit is reached"
        situation = self.situation(user_id, settings)
        # Only a baseline read just before the start tells this run's use from
        # the user's: an old one would book everything since it to the agents
        # (the same rule measure() keeps).
        fresh = running.baseline is not None and running.started_at - running.baseline.observed_at <= FRESH
        for name, spec in situation.specs.items():
            window = reading.windows.get(name)
            if window is None:
                continue
            allowance = settings.allowance(name)
            before = running.baseline.windows.get(name) if fresh else None
            this_run = window.used - before.used if before is not None and before.resets_at == window.resets_at else 0.0
            if situation.windows[name].agents + max(0.0, this_run) > allowance.share + TOLERANCE:
                return f"Reached the agents' share of the {spec.label.lower()}"
            if window.used >= 100.0 - allowance.safety:
                return f"Reached your reserve in the {spec.label.lower()}"
        return None

    def measure(
        self, settings: Settings, outcome: StepOutcome, baseline: Optional[QuotaReading], user_id: str, started_at: float,
    ) -> Tuple[Dict[str, float], str]:
        """Points the run took per window, and whether they were measured or estimated.

        Measured: the growth between a reading fresh at the start and one taken
        during or after the run, in the same period of every window.
        """
        specs = windows_for(settings.account)
        if not reports_windows(settings.account):
            used = {
                name: outcome.tokens / max(
                    1, int(settings.capacity_tokens.get(name) or spec.length / 3600.0 * 1_000_000),
                ) * 100.0
                for name, spec in specs.items()
            }
            return used, "counted"
        estimate = self.calibration(settings.account, user_id).cost(outcome.tokens, specs)
        end = self._latest_reading(user_id, settings.account)
        fresh = baseline is not None and started_at - baseline.observed_at <= FRESH
        if not fresh or end is None or end.observed_at < started_at:
            return estimate, "estimated"
        used: Dict[str, float] = {}
        for name in specs:
            before, after = baseline.windows.get(name), end.windows.get(name)
            if before is None or after is None or before.resets_at != after.resets_at:
                return estimate, "estimated"  # a window reset mid-run: the difference means nothing
            used[name] = max(0.0, after.used - before.used)
        return used, "measured"

    def finish(self, user_id: str, task_id: str, step_id: str, outcome: StepOutcome, settings: Settings) -> Optional[Task]:
        """Record a step's run and move its task on."""
        running = self._running.get((user_id, settings.account))
        mine = running is not None and running.task_id == task_id
        baseline = running.baseline if mine else None
        started_at = running.started_at if mine else outcome.started_at
        task = self.store.task(user_id, task_id)
        if task is None:
            return None
        step = task.step(step_id)
        if step is None:
            return task
        now = self.clock()
        account = pool_key(settings.account, user_id)
        # A step that never started (refused, or blocked by its project) books nothing.
        if outcome.tokens or outcome.outcome not in ("refused", "blocked"):
            used, source = self.measure(settings, outcome, baseline, user_id, started_at)
            self.store.add_run(Run(
                id=new_id("run"), user_id=user_id, account=account, task_id=task_id, step_id=step_id,
                started_at=outcome.started_at, ended_at=outcome.ended_at, tokens=outcome.tokens,
                used=used, source=source, outcome=outcome.outcome,
            ))
            step.tokens_used += outcome.tokens
            step.used = {name: step.used.get(name, 0.0) + points for name, points in used.items()}
            if source == "measured":
                self.store.save_calibration(account, self.store.calibration(account).learn(outcome.tokens, used))
        if outcome.conversation_id:
            task.conversation_id = outcome.conversation_id
        step.finished_at = now
        if task.status == "cancelled":
            step.status = "skipped"
        elif outcome.outcome == "blocked":
            # The task's project cannot take the work (gone, or archived): the
            # step is not started at all, so nothing lands in the user's personal
            # space instead. The task waits, paused, with the reason on it.
            step.status = "pending"
            step.reason = outcome.reason
            task.status = "paused"
            task.note(f"{step.title} did not start: {outcome.reason}", kind="error")
        elif outcome.outcome == "answered":
            self._answered(task, step, outcome.answer)
        elif outcome.outcome in ("interrupted", "stopped"):
            step.status = "pending"
            step.resume = True
            step.reason = outcome.reason or "Stopped at a safe point"
            task.note(f"{step.title} stopped: {step.reason}", kind="warning")
        else:
            step.status = "pending"
            step.resume = outcome.outcome != "refused" and step.resume
            step.reason = outcome.reason or "The step did not finish"
            if step.attempts >= MAX_ATTEMPTS:
                step.status = "failed"
                task.status = "failed"
                task.note(f"{step.title} failed {step.attempts} times; the task stopped: {step.reason}", kind="error")
            else:
                task.retry_at = now + BACKOFF * step.attempts
                task.note(f"{step.title} could not finish: {step.reason}", kind="warning")
        if task.status == "active" and not task.open_steps:
            task.status = "done"
            task.note("Done", kind="done")
            if task.schedule is not None:
                following = self._next_round(task, now)
                self.store.save_task(following)
                task.note(f"The next round is {following.id}", kind="info")
        task.updated_at = now
        self.store.save_task(task)
        return task

    def _next_round(self, task: Task, now: float) -> Task:
        """The round after a repeating *task*: the same work, fresh steps, a new chat.

        The next round is *released* - not merely given a deadline - at the
        series' next slot. That slot is worked out from the moment this round
        ended (``now``):

        - ``interval``: a whole period after this round's own release, so two
          rounds are never back to back and the grid does not drift with how
          long a round took;
        - ``daily``/``weekly``: the next wall time in the user's own zone.

        Slots missed while this round ran (or while the server was down) are
        skipped once, never replayed as a queue. The deadline keeps the span
        this round had between its release and its deadline. Nothing starts
        earlier than the release even if there is room: the schedule is the
        floor, the budgets and the forecast are the rest.
        """
        schedule = task.schedule
        anchor = task.not_before if task.not_before is not None else task.created_at
        release = schedule.next_release(now, anchor=anchor) if schedule is not None else None
        span = (task.deadline - anchor) if task.deadline is not None else None
        following = Task(
            id=new_id("lazy"), user_id=task.user_id, title=task.title, brief=task.brief,
            acceptance=task.acceptance, optional=task.optional,
            deadline=None if span is None else max(0.0, span) + (release if release is not None else now),
            # The scheduled release, kept apart from the deadline: the round may
            # be done any time before the deadline, but not started before this.
            not_before=release,
            priority=task.priority, size=task.size,
            system=task.system, agent=task.agent, account=task.account, cap=task.cap,
            repeat=task.repeat, repeat_calendar=task.repeat_calendar,
            # The same series, and the same project: a round does not change
            # whose series it is or where its work belongs.
            series_id=task.series_id or task.id,
            project_id=task.project_id,
            created_at=now, updated_at=now,
        )
        for index, kind in enumerate(kinds_for(following.optional), start=1):
            following.steps.append(Step.make(kind, following.size, index, optional=kind == "extra"))
        following.note(
            f"Next round of {task.id}; {schedule.describe() if schedule is not None else 'runs once'}"
        )
        return following

    def _answered(self, task: Task, step: Step, answer: str) -> None:
        step.status = "done"
        step.resume = False
        step.reason = ""
        step.summary = checkpoint_of(answer)
        task.note(f"{step.title} done", kind="done")
        if step.kind == "scout":
            found = size_in(answer)
            if found and found != task.size:
                task.size = found
                for later in task.steps:
                    if later.status == "pending":
                        later.tokens, later.minutes = sized(later.kind, found)
                task.note(f"The scout sized the work as {found}: the plan follows", kind="info")
        if step.kind == "verify" and verdict_in(answer) is False:
            fixes = sum(1 for s in task.steps if s.kind == "fix")
            if fixes >= 2:
                task.status = "failed"
                task.note("Verification failed again after two fixes; the task stopped", kind="error")
                return
            fix = task.add_step("fix", after=step)
            task.add_step("verify", after=fix)
            task.note("Verification found problems: a fix and another check were added", kind="warning")

    # -- learning the user's rates ------------------------------------------------------
    def _on_reading(self, reading: QuotaReading) -> None:
        try:
            self.store.add_reading(reading)
            self._learn(reading)
        except Exception:  # noqa: BLE001 - a reading that cannot be kept is just not kept
            logger.exception("Could not keep a quota reading")
        self.wake()

    def _learn(self, reading: QuotaReading) -> None:
        for user_id in sorted(set(self.store.users()) | set(self.store.settings_users())):
            settings = self.store.settings(user_id)
            if pool_key(settings.account, user_id) != reading.account:
                continue
            if (user_id, settings.account) in self._running:
                continue  # the step's own use would pass for the user's
            rates = self.store.rates(user_id)
            changed = False
            for name, window in reading.windows.items():
                key = (user_id, name)
                last = self._learned.get(key)
                if last is None or last[2] != window.resets_at or window.used < last[1]:
                    self._learned[key] = (reading.observed_at, window.used, window.resets_at)
                    continue
                if reading.observed_at - last[0] < LEARN_SPAN:
                    continue
                agents = sum(
                    run.used.get(name, 0.0)
                    for run in self.store.runs(reading.account, last[0])
                    if run.ended_at <= reading.observed_at
                )
                spent = max(0.0, window.used - last[1] - agents)
                rates = rates.learn(name, settings.routine, last[0], reading.observed_at, spent)
                self._learned[key] = (reading.observed_at, window.used, window.resets_at)
                changed = True
            if changed:
                self.store.save_rates(user_id, rates)


# -- editing ---------------------------------------------------------------------------
EDITABLE = (
    "title", "brief", "acceptance", "deadline", "priority", "size", "run_now", "cap", "drop_optional", "status",
    "project_id", "repeat_hours", "repeat", "not_before",
)


def _project_id(value: Any) -> Optional[str]:
    """A project id as a task keeps it; the caller checks the project is the user's."""
    clean = str(value or "").strip()
    return clean[:64] or None


def _checked_project(space: Any, value: Any) -> Optional[str]:
    """The id of *space*'s project that *value* names, or None for no project.

    The page's API and the tools both come through here before a task is saved,
    so a made-up id, another user's project or an archived one is refused there
    and then - not merely left to fail later, when the step's chat is made.
    """
    clean = _project_id(value)
    if not clean:
        return None
    store = getattr(space, "project_store", None)
    if store is None:
        raise LazyProjectNotFound("Projects are not available in this session.")
    project = store.get(clean)
    if project is None:
        raise LazyProjectNotFound("Project not found: it is not one of your projects.")
    if project.archived:
        raise LazyProjectArchived("That project is archived: its work is not extended. Unarchive it first.")
    return project.id


def _request_id(value: Any) -> Optional[str]:
    """A caller's key for one creation, as the task remembers it."""
    clean = str(value or "").strip()
    return clean[:200] or None


def _check_version(task: Task, expected: Optional[int]) -> None:
    """Refuse a change to *task* when the caller read another version of it."""
    if expected is None:
        return
    try:
        named = int(expected)
    except (TypeError, ValueError):
        raise LazyError("The version is not a number.") from None
    if named != int(task.version or 0):
        raise LazyStale(
            f"The task changed since you read it (now version {task.version}, you named {named}). "
            "Read it again and repeat the change."
        )


def _deadline(value: Any) -> Optional[float]:
    if value in (None, "", 0):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise LazyError("The deadline is not a moment in time.") from None


def _moment(value: Any, timezone: str = "UTC") -> Optional[float]:
    """A moment as epoch seconds: a number, or ISO-8601 read in *timezone* when it has none."""
    if value in (None, "", 0):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise LazyError("The time is not a moment: give ISO-8601 (2026-11-10T18:00) or epoch seconds.") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone(timezone))
    return moment.timestamp()


def _repeat_calendar(value: Any, timezone: str) -> Optional[Dict[str, Any]]:
    """A calendar rule from the API's ``repeat``, or None for a plain number.

    A mapping (or its JSON) names the rule, and the zone it is read in:

        {"kind": "daily", "time": "04:00", "timezone": "Europe/Moscow"}
        {"kind": "weekly", "time": "04:00", "weekday": "mon"}
        {"kind": "interval", "hours": 6}

    The zone is the one named, else the user's own: a wall time means the user's
    clock. An unknown zone is refused here, not silently read as UTC.
    """
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or text[0] not in "{[":
            return None  # a number of hours, as ``repeat_hours`` always was
        try:
            value = json.loads(text)
        except ValueError:
            raise LazyError("The repeat is neither a number of hours nor a JSON rule.") from None
    if not isinstance(value, Mapping):
        raise LazyError("The repeat is neither a number of hours nor a rule.")
    data = dict(value)
    data["kind"] = str(data.get("kind") or ("interval" if "hours" in data else "daily")).lower()
    data.setdefault("timezone", timezone or "UTC")
    name = str(data.get("timezone") or "UTC")
    if zone(name).key != name:
        raise LazyError(f"Unknown time zone: {name}.")
    try:
        return Schedule.from_dict(data).to_dict()
    except (TypeError, ValueError) as exc:
        raise LazyError(str(exc) or "The repeat rule is not valid.") from None


def _repeat_pair(value: Any, timezone: str) -> Tuple[Optional[float], Optional[Dict[str, Any]]]:
    """(interval seconds, calendar rule) from one ``repeat`` value; one is set."""
    rule = _repeat_calendar(value, timezone)
    if rule is not None:
        return None, rule
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _repeat(value), None
    text = str(value or "").strip()
    if not text:
        return None, None
    return _repeat(text), None


def _repeat(hours: Any) -> Optional[float]:
    """Seconds between rounds from ``repeat_hours``; None (once) for nothing or zero.

    The interval is not a calendar time: the round after this one is *released*
    a whole period after this round's own release (or after it ended, when that
    is later), so it never starts back to back with the round before it. For a
    fixed hour of the day use a calendar rule (``repeat``).
    """
    if hours in (None, "", 0, "0"):
        return None
    if isinstance(hours, bool):
        raise LazyError("The repeat is not a number of hours.")
    try:
        value = float(hours)
    except (TypeError, ValueError):
        raise LazyError("The repeat is not a number of hours.") from None
    if not math.isfinite(value):
        raise LazyError("The repeat is not a number of hours.")
    if value == 0:
        return None
    if value < 1:
        raise LazyError("A repeat is at least one hour.")
    return value * HOUR


def _points(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return max(0.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        raise LazyError("The cap is not a number of points.") from None


def _copy(task: Task) -> Task:
    return Task.from_dict(task.to_dict())


def _edited(task: Task, changes: dict, now: float, timezone: str = "UTC") -> Task:
    """*task* with *changes* applied (the page's fields, or a way out of the plan)."""
    notes: List[str] = []
    # A named value that is not one of ours is refused, not quietly dropped:
    # the page re-reads the task and the tools report the fields they changed.
    if "priority" in changes and changes["priority"] not in PRIORITIES:
        raise LazyError(f"Unknown priority: {changes['priority']}.")
    if "size" in changes and changes["size"] not in SIZES:
        raise LazyError(f"Unknown size: {changes['size']}.")
    if "status" in changes and changes["status"] not in ("active", "paused"):
        raise LazyError("A task is either active or paused.")
    if "title" in changes and str(changes["title"]).strip():
        task.title = str(changes["title"]).strip()[:160]
    for key, limit in (("brief", 8000), ("acceptance", 2000)):
        if key in changes:
            setattr(task, key, str(changes[key] or "")[:limit])
    if "deadline" in changes:
        task.deadline = _deadline(changes["deadline"])
        notes.append("Deadline changed" if task.deadline else "Deadline removed")
    if changes.get("priority") in PRIORITIES and changes["priority"] != task.priority:
        task.priority = changes["priority"]
        notes.append(f"Priority: {task.priority}")
    if changes.get("size") in SIZES and changes["size"] != task.size:
        task.size = changes["size"]
        for step in task.steps:
            if step.status == "pending":
                step.tokens, step.minutes = sized(step.kind, task.size)
        notes.append(f"Size: {task.size}")
    if "run_now" in changes:
        task.run_now = bool(changes["run_now"])
        notes.append("Do it now: first in line, also in your hours" if task.run_now else "Back in line")
    if "cap" in changes:
        task.cap = _points(changes["cap"])
    if "repeat_hours" in changes:
        # The interval named in hours replaces any calendar rule: one schedule
        # at a time, and the caller's last word is the one kept.
        task.repeat = _repeat(changes["repeat_hours"])
        task.repeat_calendar = None
        if task.repeats and not task.series_id:
            # A task that starts repeating opens its series with this round.
            task.series_id = task.id
        if not changes.get("repeat"):
            # A calendar rule named in the same edit has the last word, and
            # says where it starts: this block must not also say "Runs once".
            notes.append(f"Repeats {task.schedule.describe()}" if task.schedule else "Runs once")
    if "repeat" in changes:
        task.repeat, task.repeat_calendar = _repeat_pair(changes["repeat"], timezone)
        if task.repeats and not task.series_id:
            task.series_id = task.id
        notes.append(f"Repeats {task.schedule.describe()}" if task.schedule else "Runs once")
    if ("repeat_hours" in changes or "repeat" in changes) and task.not_before is None:
        # Editing the rule of a round that has not started yet opens a calendar
        # series at its next slot, exactly as creating it would. A round already
        # under way keeps its release: the rule decides the next round instead.
        schedule = task.schedule
        if (
            schedule is not None and schedule.kind != "interval"
            and task.running_step is None
            and all(step.status == "pending" for step in task.steps)
        ):
            task.not_before = schedule.first_release(now)
            notes.append("Released at the next slot")
    if "not_before" in changes:
        task.not_before = _moment(changes["not_before"], timezone)
        notes.append("Release moved" if task.not_before is not None else "Release cleared")
    if "project_id" in changes:
        project = _project_id(changes["project_id"])
        if project != task.project_id:
            task.project_id = project
            notes.append("Moved to another project" if project else "No project")
    if changes.get("drop_optional"):
        for step in task.steps:
            if step.optional and step.status == "pending":
                step.status = "skipped"
        notes.append("Optional part dropped")
    if changes.get("status") in ("active", "paused"):
        if changes["status"] != task.status:
            task.status = changes["status"]
            notes.append("Paused" if task.status == "paused" else "Resumed")
            if task.status == "active":
                task.retry_at = None
    for text in notes:
        task.note(text, kind="change", at=now)
    task.updated_at = now
    return task


def _with_settings(settings: Settings, change: dict) -> Settings:
    data = settings.to_dict()
    if "allowances" in change:
        allowances = dict(data["allowances"])
        for name, value in change["allowances"].items():
            allowances[name] = {**allowances.get(name, {}), **value}
        data["allowances"] = allowances
    for key, value in change.items():
        if key != "allowances":
            data[key] = value
    return Settings.from_dict(data)
