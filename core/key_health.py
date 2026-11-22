"""Which of a provider's keys has said it is out of quota, and until when.

A provider lists its keys as an agent lists its models (``ProviderConfig.api_keys``),
and a key the provider refused hands the request to the next one. This is the
memory of that order: once a key answers "usage limit reached", it is tried
last until the moment it said its limit resets, so a turn does not pay a
refused request first.

Two things write here:

- ``web_chat.opencode_quota`` after reading a subscription's windows: a window
  reported ``rate-limited`` holds the reset it named, which is exact.
- ``core.fallback_model`` when a candidate dies of a quota error: the provider
  named no reset in a form worth trusting, so the key is rested for a short
  while (core.lazy.windows' shortest window is far longer than that).

Nothing is durable: a restart forgets, and the first refused request teaches
it again. Missing knowledge never changes an order - a key is only ever moved
behind another, never dropped.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

#: How long a key is rested when the provider named no reliable reset.
REST = 600.0

#: (provider key, key label) -> the moment the key may be tried first again.
_EXHAUSTED: Dict[Tuple[str, str], float] = {}
_LOCK = threading.Lock()


def mark(provider: str, label: str, until: float) -> None:
    """*label* of *provider* is out of quota until *until* (Unix seconds)."""
    if not label:
        return
    with _LOCK:
        _EXHAUSTED[(provider, label)] = float(until)


def rest(provider: str, label: str, now: Optional[float] = None, seconds: float = REST) -> None:
    """Rest a key for a short while: the provider gave no reset worth trusting."""
    moment = time.time() if now is None else now
    mark(provider, label, moment + seconds)


def clear(provider: str, label: Optional[str] = None) -> None:
    """Forget an exhaustion: the key answered again, or the whole provider moved."""
    with _LOCK:
        if label is None:
            for key in [key for key in _EXHAUSTED if key[0] == provider]:
                _EXHAUSTED.pop(key, None)
        else:
            _EXHAUSTED.pop((provider, label), None)


def exhausted_until(provider: str, label: str, now: Optional[float] = None) -> Optional[float]:
    """When *label* may serve again, or None when it is not exhausted (past resets are dropped)."""
    moment = time.time() if now is None else now
    with _LOCK:
        until = _EXHAUSTED.get((provider, label))
        if until is None:
            return None
        if until <= moment:
            _EXHAUSTED.pop((provider, label), None)
            return None
        return until


def signature(now: Optional[float] = None) -> str:
    """The keys resting right now, for a cache whose order depends on them.

    ``healthy_first`` runs when an agent is built; a key that just answered "no
    quota left" must move behind its reserve on the next turn, not only after a
    restart. The text changes when a key starts or finishes its rest, so an
    agent cache that includes it rebuilds at the right moment.
    """
    moment = time.time() if now is None else now
    with _LOCK:
        resting = sorted(
            f"{provider}:{label}"
            for (provider, label), until in _EXHAUSTED.items()
            if until > moment
        )
    return ",".join(resting)


def healthy_first(
    provider: str,
    entries: Sequence,
    label: Callable[[object], Optional[str]],
    now: Optional[float] = None,
) -> List:
    """*entries* with the exhausted keys last, each group keeping its configured order.

    Only the order changes: a key whose rest is over, and one that is not
    exhausted, stay where the config put them, and every key remains reachable -
    a provider with no healthy key left must still be tried rather than skipped.
    """
    moment = time.time() if now is None else now
    healthy: List = []
    resting: List = []
    for entry in entries:
        name = label(entry)
        if name and exhausted_until(provider, name, now=moment) is not None:
            resting.append(entry)
        else:
            healthy.append(entry)
    return healthy + resting


#: A provider's own words for "this key has no quota left".
_QUOTA_MARKERS = (
    "usage limit", "usage_limit", "rate limit", "rate_limit", "quota",
    "insufficient", "credit", " 429", "402", "resets in", "limit reached",
)


def note_failure(provider: str, label: Optional[str], reason: str, now: Optional[float] = None) -> None:
    """Rest *label* if *reason* is the provider saying this key has no quota left.

    The provider's reset is not parsed from prose (it may be any window); the
    key is rested briefly, and the next read of its usage (web_chat.opencode_quota)
    replaces the guess with the moment the provider named.
    """
    if not label:
        return
    text = (reason or "").lower()
    if any(marker in text for marker in _QUOTA_MARKERS):
        rest(provider, label, now=now)
