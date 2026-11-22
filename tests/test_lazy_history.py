"""The history chart's arithmetic: the span behind now, its steps and its windows.

The page draws what these numbers say; nothing here plans or spends. What the
tests hold to: the rows follow the subscription's own window set (never a fixed
pair), a run outside the span is not shown, and what the steps took per window
is kept apart from what the provider itself reported.
"""

from __future__ import annotations

import pytest

from core.lazy.history import HISTORY_SPAN, history
from core.lazy.model import Run
from core.lazy.windows import HOUR, WindowSet, WindowSpec
from core.quota_telemetry import QuotaReading, WindowReading

NOW = 1_000_000.0
THREE = WindowSet.of(
    WindowSpec("rolling", "5-hour window", 5 * HOUR, anchored=True),
    WindowSpec("weekly", "Weekly limit", 168 * HOUR, anchored=False),
    WindowSpec("monthly", "Monthly limit", 720 * HOUR, anchored=False),
)


def run(started: float, ended: float, used: dict, tokens: int = 100, outcome: str = "answered") -> Run:
    return Run(
        id=f"run-{ended}", user_id="u1", account="subscription:opencode:u1", task_id="t1", step_id="s1",
        started_at=started, ended_at=ended, tokens=tokens, used=used, source="measured", outcome=outcome,
    )


def reading(at: float, **windows: float) -> QuotaReading:
    return QuotaReading(
        account="subscription:opencode:u1",
        windows={name: WindowReading(name, used, None) for name, used in windows.items()},
        observed_at=at, status="allowed",
    )


def test_rows_are_the_subscriptions_own_windows():
    """A three-window subscription gets three rows: nothing here assumes a pair."""
    result = history([], [], THREE, NOW)
    assert list(result["windows"]) == ["rolling", "weekly", "monthly"]
    assert result["windows"]["monthly"]["label"] == "Monthly limit"
    assert result["windows"]["rolling"]["curve"] == {"t": [], "used": []}


def test_only_the_span_is_shown():
    inside = run(NOW - 2 * HOUR, NOW - HOUR, {"weekly": 3.0})
    before = run(NOW - HISTORY_SPAN - 10 * HOUR, NOW - HISTORY_SPAN - 9 * HOUR, {"weekly": 9.0})
    result = history([before, inside], [], THREE, NOW)
    assert result["runs"] == 1
    assert [step["step_id"] for step in result["steps"]] == ["s1"]
    assert result["steps"][0]["used"] == {"weekly": 3.0}
    # The dropped run's points are not counted anywhere.
    assert result["windows"]["weekly"]["spent"] == 3.0


def test_spent_is_per_window_and_tokens_add_up():
    runs = [
        run(NOW - 3 * HOUR, NOW - 2 * HOUR, {"rolling": 4.0, "weekly": 1.5}, tokens=300),
        run(NOW - 90 * 60, NOW - 60 * 60, {"weekly": 2.5}, tokens=200, outcome="failed"),
    ]
    result = history(runs, [], THREE, NOW)
    assert result["windows"]["rolling"]["spent"] == 4.0
    assert result["windows"]["weekly"]["spent"] == 4.0
    assert result["windows"]["monthly"]["spent"] == 0.0
    assert result["tokens"] == 500


def test_the_curve_is_what_the_subscription_reported():
    readings = [
        reading(NOW - 6 * HOUR, rolling=10.0, weekly=40.0),
        reading(NOW - 3 * HOUR, rolling=0.0, weekly=55.0),      # a reset falls back to zero
        reading(NOW - 2 * HOUR, rolling=140.0, weekly=57.0),   # clamped to 100
        reading(NOW - HISTORY_SPAN - HOUR, weekly=99.0),       # outside the span
    ]
    result = history([], readings, THREE, NOW)
    rolling = result["windows"]["rolling"]["curve"]
    assert rolling["used"] == [10.0, 0.0, 100.0]
    assert len(rolling["t"]) == 3
    # A window the reading does not name is not invented.
    assert result["windows"]["monthly"]["curve"]["used"] == []
    assert result["windows"]["weekly"]["observed"] == 3


def test_a_quiet_week_is_an_empty_picture_not_an_error():
    result = history([], [], THREE, NOW)
    assert result["runs"] == 0 and result["tokens"] == 0
    assert result["steps"] == []
    assert result["since"] == pytest.approx(NOW - HISTORY_SPAN)
    assert result["now"] == pytest.approx(NOW)


def test_without_a_window_set_the_default_pair_is_used():
    """A pool that knows no subscription still draws something, never nothing."""
    result = history([], [], None, NOW)
    assert set(result["windows"]) == {"five_hour", "seven_day"}
