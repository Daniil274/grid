"""What the agents did over the days behind us, for the page's history chart.

The plan chart looks forward from now; this one looks back over the same span,
at the same windows of the same subscription. Two kinds of evidence feed it,
both already kept by the ledger:

- the runs - one per step, with the points it took from each window, the tokens
  it spent and how it ended;
- the readings - what the subscription itself reported while they ran, which is
  the only honest source for how full a window really was.

A window whose readings are sparse still gets its row: the runs' own points
fill it, and the curve says which of the two it came from. Nothing here decides
anything - it is a picture of work already done.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional

from core.lazy.windows import DAY, WINDOWS, WindowSet
from core.quota_telemetry import QuotaReading

#: How far back the page looks: the same span the plan looks ahead.
HISTORY_SPAN = 7 * DAY


def history(
    runs: Iterable[Any],
    readings: Iterable[QuotaReading],
    specs: Optional[WindowSet] = None,
    now: float = 0.0,
    span: float = HISTORY_SPAN,
) -> dict:
    """The span behind *now*: its steps, and each window's use over it.

    *runs* are the ledger's (core.lazy.model.Run); *readings* the subscription's
    own answers. Both are cut to the span. *specs* is the subscription's window
    set - never a fixed pair, so a three-window subscription shows three rows.
    """
    windows_specs = specs if specs else WINDOWS
    since = now - span
    # Only the past edge is cut: a run that ended in the tick being drawn is
    # already work done, and the chart clips whatever lies beyond its right end.
    kept_runs: List[Any] = sorted(
        (run for run in runs if float(getattr(run, "ended_at", 0.0) or 0.0) >= since),
        key=lambda run: run.ended_at,
    )
    kept_readings: List[QuotaReading] = sorted(
        (reading for reading in readings if float(reading.observed_at or 0.0) >= since),
        key=lambda reading: reading.observed_at,
    )

    steps = [
        {
            "task_id": run.task_id,
            "step_id": run.step_id,
            "start": round(float(run.started_at), 3),
            "end": round(float(run.ended_at), 3),
            "tokens": int(run.tokens or 0),
            "outcome": run.outcome,
            "source": run.source,
            "used": {name: round(float(points), 2) for name, points in (run.used or {}).items()},
        }
        for run in kept_runs
    ]

    windows: Dict[str, dict] = {}
    for name, spec in windows_specs.items():
        times: List[float] = []
        used: List[float] = []
        for reading in kept_readings:
            window = reading.windows.get(name)
            if window is None:
                continue
            times.append(round(float(reading.observed_at), 3))
            used.append(round(min(100.0, max(0.0, float(window.used))), 2))
        spent = sum(float((run.used or {}).get(name, 0.0) or 0.0) for run in kept_runs)
        windows[name] = {
            "label": spec.label,
            "curve": {"t": times, "used": used},
            # What the steps took from this window in the span, in points.
            "spent": round(spent, 2),
            # Points of the span that came from the subscription's own readings
            # rather than from the runs: how much of the curve is observed.
            "observed": len(times),
        }

    return {
        "now": round(now, 3),
        "since": round(since, 3),
        "span": span,
        "runs": len(kept_runs),
        "tokens": sum(step["tokens"] for step in steps),
        "steps": steps,
        "windows": windows,
    }
