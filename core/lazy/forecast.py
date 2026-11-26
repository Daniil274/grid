"""How much of each window the user is expected to spend, and when.

The user spends at one rate during their own hours (core.lazy.routine) and at
another outside them; both are points per hour, per window. They start from
conservative guesses and learn from the provider's readings: between two
readings of one period, growth the agents' runs do not explain is the user's.
An interval that lies wholly inside or wholly outside the user's hours updates
that rate; a mixed one teaches nothing exact and is skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Mapping, Optional, Tuple

from core.lazy.routine import Routine
from core.lazy.windows import HOUR, WINDOWS

#: Points per hour while the user works with the subscription, and otherwise.
DEFAULT_BUSY = {"five_hour": 12.0, "seven_day": 1.2}
DEFAULT_IDLE = {"five_hour": 0.5, "seven_day": 0.05}
#: The lengths the two canonical rates above are stated for, in hours.
CANONICAL_HOURS = {"five_hour": 5.0, "seven_day": 168.0}
#: How fast a new observation moves a learned rate.
LEARNING = 0.3
#: An interval shorter than this says too little about a rate.
MIN_INTERVAL = 20 * 60.0


def default_rates(hours: float) -> Tuple[float, float]:
    """(busy, idle) points per hour for a window *hours* long, before any is learned.

    The same use fills a shorter window sooner, so the default scales with the
    window's own length instead of being borrowed from a five-hour one: a
    monthly window must not be planned on a five-hour window's rate, which
    would forecast a month of use as three windows' worth.
    """
    hours = CANONICAL_HOURS["five_hour"] if not hours or hours <= 0 else hours
    if hours <= 6.0:
        factor = CANONICAL_HOURS["five_hour"] / hours
        return DEFAULT_BUSY["five_hour"] * factor, DEFAULT_IDLE["five_hour"] * factor
    factor = CANONICAL_HOURS["seven_day"] / hours
    return DEFAULT_BUSY["seven_day"] * factor, DEFAULT_IDLE["seven_day"] * factor


@dataclass(frozen=True)
class UserRates:
    busy: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_BUSY))
    idle: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_IDLE))
    samples: int = 0

    def to_dict(self) -> dict:
        return {"busy": dict(self.busy), "idle": dict(self.idle), "samples": self.samples}

    @classmethod
    def from_dict(cls, data: Mapping) -> "UserRates":
        return cls(
            busy={**DEFAULT_BUSY, **{k: float(v) for k, v in (data.get("busy") or {}).items()}},
            idle={**DEFAULT_IDLE, **{k: float(v) for k, v in (data.get("idle") or {}).items()}},
            samples=int(data.get("samples") or 0),
        )

    def rates_for(self, window: str, length: Optional[float] = None) -> Tuple[float, float]:
        """(busy, idle) points per hour for *window*, of *length* seconds when it is known.

        A rate this user has taught wins. A window no rate names yet is
        guessed from its own length (a five-hour, a weekly and a monthly window
        each get their own default), so a subscription's own windows need no
        entry here to be forecast sanely.
        """
        if window in self.busy:
            return self.busy[window], self.idle.get(window, default_rates(
                (length or self._known_length(window)) / HOUR
            )[1])
        if length:
            return default_rates(length / HOUR)
        busy = min(self.busy.values(), default=0.0)
        idle = min(self.idle.values(), default=0.0)
        return busy, idle

    @staticmethod
    def _known_length(window: str) -> float:
        spec = WINDOWS.get(window)
        return spec.length if spec is not None else CANONICAL_HOURS["five_hour"] * HOUR

    def amount(
        self, window: str, routine: Routine, start: float, end: float, length: Optional[float] = None
    ) -> float:
        """Points the user is expected to spend in [start, end).

        *length* is the window's own length in seconds: without it a window
        with no learned rate falls back to the shortest canonical rate.
        """
        if end <= start:
            return 0.0
        busy = routine.busy_seconds(start, end)
        idle = (end - start) - busy
        busy_rate, idle_rate = self.rates_for(window, length)
        return (busy * busy_rate + idle * idle_rate) / HOUR

    def learn(self, window: str, routine: Routine, start: float, end: float, spent: float) -> "UserRates":
        """These rates after the user was seen spending *spent* points in [start, end)."""
        length = end - start
        if length < MIN_INTERVAL or spent < 0:
            return self
        busy = routine.busy_seconds(start, end)
        rate = spent / (length / HOUR)
        if busy >= length - 1:
            key = "busy"
        elif busy <= 1:
            key = "idle"
        else:
            return self
        rates = dict(getattr(self, key))
        rates[window] = (1 - LEARNING) * rates.get(window, rate) + LEARNING * rate
        changed = {"busy": self.busy, "idle": self.idle, key: rates}
        return UserRates(busy=changed["busy"], idle=changed["idle"], samples=self.samples + 1)
