"""A subscription's own windows drive the plan: no pair is fixed for the product.

These tests use a three-window subscription whose names and lengths the code
has never heard of, and expect the planner to work on exactly that set.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from core.lazy.budget import Allowance
from core.lazy.estimate import Calibration
from core.lazy.forecast import UserRates
from core.lazy.model import Settings, Step, Task
from core.lazy.planner import plan
from core.lazy.routine import Routine
from core.lazy.situation import from_reading
from core.lazy.windows import DAY, HOUR, WindowSet, WindowSpec
from core.quota_telemetry import QuotaReading, WindowReading
from web_chat.lazy.accounts import windows_for

UTC = timezone.utc
NOW = datetime(2026, 10, 17, 1, 0, tzinfo=UTC).timestamp()
NO_HOURS = Routine(hours={}, timezone="UTC")
STILL = UserRates(busy={}, idle={})

ROLLING = WindowSpec("rolling", "5-hour window", 5 * HOUR, anchored=True)
WEEKLY = WindowSpec("weekly", "Weekly limit", 7 * DAY, anchored=False)
MONTHLY = WindowSpec("monthly", "Monthly limit", 30 * DAY, anchored=False)
SPECS = WindowSet.of(ROLLING, WEEKLY, MONTHLY)


def reading(used=10.0) -> QuotaReading:
    return QuotaReading("subscription:acme", {
        "rolling": WindowReading("rolling", used, NOW + 2 * HOUR),
        "weekly": WindowReading("weekly", used, NOW + 40 * HOUR),
        "monthly": WindowReading("monthly", used, NOW + 400 * HOUR),
    }, observed_at=NOW)


def task(tokens=1_000_000, minutes=10) -> Task:
    return Task(
        id="t1", user_id="u", title="t1", brief="", deadline=NOW + 72 * HOUR, created_at=0.0,
        steps=[Step("s1", "work", tokens, minutes)],
    )


def test_the_plan_carries_every_window_of_the_subscription_and_no_other():
    situation = from_reading(
        reading(), account="subscription:acme", runs=[], reserved={},
        rates=STILL, routine=NO_HOURS, now=NOW, specs=SPECS,
    )
    settings = Settings(allowances={}, routine=NO_HOURS)
    result = plan([task()], settings, situation, STILL, Calibration(price={"rolling": 2.0, "weekly": 0.5, "monthly": 0.2}))
    assert list(situation.windows) == ["rolling", "weekly", "monthly"]
    assert set(result.windows) == {"rolling", "weekly", "monthly"}
    placement = result.placements[0]
    assert set(placement.cost) == {"rolling", "weekly", "monthly"}


def test_a_window_the_code_never_knew_holds_a_step_back_and_says_which():
    # The monthly window is nearly full; the other two have room.
    full = QuotaReading("subscription:acme", {
        "rolling": WindowReading("rolling", 10.0, NOW + 2 * HOUR),
        "weekly": WindowReading("weekly", 10.0, NOW + 40 * HOUR),
        "monthly": WindowReading("monthly", 99.0, NOW + 400 * HOUR),
    }, observed_at=NOW)
    situation = from_reading(
        full, account="subscription:acme", runs=[], reserved={},
        rates=STILL, routine=NO_HOURS, now=NOW, specs=SPECS,
    )
    settings = Settings(allowances={"monthly": Allowance(share=10, safety=0)}, routine=NO_HOURS)
    result = plan(
        [task(tokens=10_000_000)], settings, situation, STILL,
        Calibration(price={"rolling": 0.1, "weekly": 0.05, "monthly": 0.2}),
    )
    entry = result.tasks["t1"]
    # The monthly window stays shut past the plan's two-week horizon: blocked,
    # and the reason names the monthly window, not the 5-hour one.
    assert entry.state == "blocked" and entry.finish_at is None
    assert entry.next_start is None
    assert entry.wait is not None and entry.wait.window == "monthly"


def test_a_subscription_declared_in_config_declares_its_own_windows():
    declared = SimpleNamespace(
        label="Acme plan",
        windows={
            "rolling": SimpleNamespace(label="5-hour window", hours=5, anchored=True),
            "monthly": SimpleNamespace(label="Monthly limit", hours=720, anchored=False),
        },
    )
    provider = SimpleNamespace(name="acme", auth="api_key", label="", subscription=declared)
    from web_chat.lazy.accounts import protocol_of

    protocol = protocol_of(provider)
    assert protocol is not None
    assert protocol.account == "subscription:acme"
    assert protocol.label == "Acme plan"
    assert windows_for(protocol.account).names() == ["rolling", "monthly"]
