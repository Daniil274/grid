"""The OpenCode Go subscription's quota windows, read from OpenCode on request.

An OpenCode Go key is a subscription, and the subscription meters use in three
windows: a rolling five-hour one, a weekly one and a monthly one. It reports
them to any client holding the key at ``GET <base_url>/usage``::

    {"usage": {
      "rolling": {"status": "ok",           "percent": 0,   "resetsAt": "2026-11-21T14:10:20Z"},
      "weekly":  {"status": "rate-limited", "percent": 100, "resetsAt": "2026-11-23T00:00:00Z"},
      "monthly": {"status": "ok",           "percent": 57,  "resetsAt": "2026-12-06T18:28:49Z"}}}

Nothing is spent by reading it: it is a status call, not a model call, and no
cookie or sign-in is needed - the API key is the whole credential. The answer
carries percentages of a window's allowance, never money: what one window
allows says nothing about another, so they are never added together
(core.quota_telemetry).

Zen (OpenCode's pay-as-you-go console) publishes no balance at all, and the
same endpoint answers 404 there; that is reported in words, not guessed.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

import httpx

from core.quota_telemetry import QuotaReading, WindowReading

logger = logging.getLogger("grid.opencode_quota")

#: Where the windows are read: the same base a model request goes to, plus ``/usage``.
USAGE_PATH = "/usage"
#: How the three windows are named on the Usage page.
WINDOW_LABELS = {
    "rolling": "5-hour window",
    "weekly": "Weekly limit",
    "monthly": "Monthly limit",
}
#: The order the page shows them in: shortest window first.
WINDOW_ORDER = ("rolling", "weekly", "monthly")
#: The provider status that means this window will refuse requests.
REFUSING = "rate-limited"


class QuotaUnavailable(Exception):
    """The subscription's windows cannot be read now; the message is safe to show the user."""


def _epoch(value: Any) -> Optional[float]:
    """*value* as Unix seconds: an ISO-8601 moment or a number already."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def usage_url(base_url: str) -> str:
    """The usage endpoint of the subscription behind *base_url*."""
    return (base_url or "").rstrip("/") + USAGE_PATH


def reading_from_payload(payload: Mapping[str, Any], account: str, now: Optional[float] = None) -> QuotaReading:
    """The subscription's windows from a ``/usage`` answer; QuotaUnavailable without any."""
    usage = payload.get("usage") if isinstance(payload, Mapping) else None
    if not isinstance(usage, Mapping):
        raise QuotaUnavailable("OpenCode's answer named no usage windows.")
    windows = {}
    for name, window in usage.items():
        if not isinstance(window, Mapping):
            continue
        try:
            used = float(window.get("percent"))
        except (TypeError, ValueError):
            continue
        windows[str(name)] = WindowReading(
            name=str(name),
            used=max(0.0, min(100.0, used)),
            resets_at=_epoch(window.get("resetsAt")),
        )
    if not windows:
        raise QuotaUnavailable("OpenCode's answer has no readable quota window.")
    refused = any(str(window.get("status") or "") == REFUSING for window in usage.values() if isinstance(window, Mapping))
    return QuotaReading(
        account=account,
        windows=windows,
        observed_at=time.time() if now is None else now,
        # Any window at its limit is the subscription refusing requests, whatever
        # the other windows still allow: the tightest one decides.
        status="rejected" if refused or any(w.used >= 100.0 for w in windows.values()) else "allowed",
        overage_allowed=None,
    )


def window_label(name: str) -> str:
    """How the page names *name*: the known windows by their period, others as written."""
    return WINDOW_LABELS.get(name, name.replace("_", " ").title())


async def fetch_usage(
    base_url: str,
    secret: str,
    *,
    account: str,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    now: Optional[float] = None,
    timeout: float = 10.0,
) -> QuotaReading:
    """Ask OpenCode for the subscription's windows; QuotaUnavailable when it will not say."""
    url = usage_url(base_url)
    headers = {"Authorization": f"Bearer {secret}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, trust_env=False, transport=transport
        ) as http:
            response = await http.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise QuotaUnavailable(f"Could not reach OpenCode to read the plan: {type(exc).__name__}.") from None
    if response.status_code in (401, 403):
        raise QuotaUnavailable("OpenCode did not accept this key.")
    if response.status_code == 404:
        raise QuotaUnavailable(
            "OpenCode reports no usage windows here: this address is not a Go subscription."
        )
    if response.status_code == 429:
        raise QuotaUnavailable("OpenCode is rate-limiting the usage check. Try again in a minute.")
    if not response.is_success:
        raise QuotaUnavailable(f"OpenCode answered {response.status_code} when asked for the plan's usage.")
    try:
        payload = response.json()
    except ValueError:
        raise QuotaUnavailable("OpenCode's usage answer was not readable.") from None
    return reading_from_payload(payload, account, now)


def refusing_until(reading: QuotaReading) -> Optional[float]:
    """When the refusing window frees the subscription, or None when nothing is refusing."""
    if reading.status != "rejected":
        return None
    reset = [window.resets_at for window in reading.windows.values() if window.used >= 100.0 and window.resets_at]
    return max(reset) if reset else None
