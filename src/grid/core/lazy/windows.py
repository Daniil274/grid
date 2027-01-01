"""The quota windows of a subscription and their periods.

A subscription reports the windows it meters - one, two or five of them, of
any length - and the planner works on that set, not on a fixed pair: each
window is a capacity of 100 points, and what one allows says nothing about
another, so their points are never added together. :data:`WINDOWS` is the set
a plan login reports when nothing else is known (a five-hour window that opens
with the first use after the last one ended, and a weekly one that resets on a
schedule); any other subscription brings its own.

For planning, periods follow one another from the current reset: the user's
own use - even a little - keeps the five-hour window open, so the next period
starts when this one ends. Telemetry corrects that guess as soon as the
provider answers again.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Iterator, List, Mapping, Optional, Tuple

HOUR = 3600.0
DAY = 24 * HOUR


@dataclass(frozen=True)
class WindowSpec:
    name: str
    label: str
    length: float
    #: Opens with the first use after the last period ended (else resets on a schedule).
    anchored: bool


FIVE_HOUR = WindowSpec("five_hour", "5-hour window", 5 * HOUR, anchored=True)
SEVEN_DAY = WindowSpec("seven_day", "Weekly limit", 7 * DAY, anchored=False)
MONTH = WindowSpec("monthly", "Monthly limit", 30 * DAY, anchored=False)


@dataclass(frozen=True)
class WindowSet(Mapping[str, WindowSpec]):
    """One subscription's windows, in the order it reports them."""

    specs: Dict[str, WindowSpec]

    @classmethod
    def of(cls, *specs: WindowSpec) -> "WindowSet":
        return cls({spec.name: spec for spec in specs})

    def __getitem__(self, name: str) -> WindowSpec:
        return self.specs[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self.specs)

    def __len__(self) -> int:
        return len(self.specs)

    def get(self, name: str, default: Optional[WindowSpec] = None) -> Optional[WindowSpec]:
        return self.specs.get(name, default)

    def items(self):
        return self.specs.items()

    def values(self):
        return self.specs.values()

    def names(self) -> List[str]:
        return list(self.specs)

    def with_defaults(self, extra: "WindowSet") -> "WindowSet":
        """This set, plus any window of *extra* it does not mention."""
        return WindowSet({**extra.specs, **self.specs})

    def labels(self) -> Dict[str, str]:
        return {name: spec.label for name, spec in self.specs.items()}

    def budget(self) -> WindowSpec:
        """The longest window: a task's own weekly budget is counted there."""
        return max(self.specs.values(), key=lambda spec: spec.length, default=SEVEN_DAY)


WINDOWS = WindowSet.of(FIVE_HOUR, SEVEN_DAY)
PLAN_WINDOWS = WINDOWS


@dataclass(frozen=True)
class Periods:
    """The periods of one window from now on: the current one ends at ``first_end``."""

    spec: WindowSpec
    first_end: float

    @classmethod
    def from_reset(cls, spec: WindowSpec, now: float, resets_at: Optional[float]) -> "Periods":
        """Periods given the reported reset; a window with none open starts now."""
        if resets_at is None:
            return cls(spec, now + spec.length)
        end = resets_at
        if end <= now:  # the reported period is over: later ones follow on
            end += math.ceil((now - end) / spec.length + 1e-9) * spec.length
        return cls(spec, end)

    def index(self, t: float) -> int:
        """0 for the current period, 1 for the next one, ..."""
        if t < self.first_end:
            return 0
        return 1 + int((t - self.first_end) // self.spec.length)

    def bounds(self, index: int) -> Tuple[float, float]:
        """(start, end) of period *index*; the current one starts a full length before its end."""
        end = self.first_end + index * self.spec.length
        return end - self.spec.length, end
