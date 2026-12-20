"""eBay's own Browse window, shared by the jobs that must leave the allowance to the cards (20 Dec 2026).

eBay's Browse allowance is 5,000 calls in a window that resets at 08:00 UTC (midnight Pacific), not at
UTC midnight where our ledger's day starts. On 20 Dec 2026 the ledger's new day let the football sweep
and the book asking job spend at 00:00-02:30 UTC while eBay's window still held the previous 16 hours;
eBay answered 429 and the card asking runs stopped on their headroom. Owner rule: cards come first.

First written for the football sweep (``football_listing_sweep``, commit 51f407a7) and moved here
unchanged so the book asking job plans the same way:

* ``browse_window``: eBay's tightest buy.browse window, read with the card collector's own validator
  (an answer it would refuse is refused here: ``StopPass("BROWSE_QUOTA_UNREADABLE")``, no call);
* ``plan_budget``: cards first (never take eBay's remaining calls below what every other consumer
  would get at a level pace to the reset, nor below the collector's 500-call headroom), the job's
  share counted inside eBay's window and spread across it;
* ``resume_after``: after a 429, eBay's Retry-After if given, else eBay's reset, else the next
  08:00 UTC.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from .catalogue_asking import StopPass

# Used only when eBay's own answer cannot say when it resets.
FALLBACK_RESET_HOUR_UTC = 8
FALLBACK_WINDOW_SECONDS = 86_400
# Never take eBay's remaining calls below the card collector's own stop line
# (reference_asking_backfill.HEADROOM), so these jobs can never be what stops the cards.
CARDS_FLOOR = 500
# A Retry-After this short is still at least one loop away.
MIN_COOL_DOWN = timedelta(seconds=60)


def next_fallback_reset(now: datetime) -> datetime:
    """The next 08:00 UTC: eBay's reset in winter, an hour late in summer (so never early)."""
    now = now.astimezone(timezone.utc)
    reset = now.replace(hour=FALLBACK_RESET_HOUR_UTC, minute=0, second=0, microsecond=0)
    return reset if reset > now else reset + timedelta(days=1)


def fallback_window_start(now: datetime) -> datetime:
    """The start of eBay's current window when eBay has not been asked (the last 08:00 UTC)."""
    return next_fallback_reset(now) - timedelta(seconds=FALLBACK_WINDOW_SECONDS)


def browse_window(payload: Any, now: datetime) -> dict:
    """eBay's tightest buy.browse window: ``{limit, remaining, reset, seconds}``."""
    from .reference_asking_backfill import BackfillStop, quota_windows
    try:
        windows = quota_windows(payload, now=now)
    except BackfillStop as exc:
        raise StopPass("BROWSE_QUOTA_UNREADABLE") from exc
    tightest = min(windows, key=lambda w: (w["remaining"], w["reset"]))
    return {"limit": tightest["limit"], "remaining": tightest["remaining"],
            "reset": datetime.fromisoformat(tightest["reset"]), "seconds": tightest["time_window_seconds"]}


def window_start(window: Mapping[str, Any]) -> datetime:
    return window["reset"] - timedelta(seconds=window["seconds"])


def plan_budget(window: Mapping[str, Any], used_in_window: int, share: int, now: datetime, *,
                pass_max_calls: int, pace_seconds: int) -> tuple[int, dict]:
    """Calls one pass may make, and why: cards first, own share paced across eBay's window.

    ``reserve`` is what every other consumer would still get at a level pace to the reset
    (``limit - share`` spread over the window), and never under ``CARDS_FLOOR``. The share is
    spread across the window: what is due ``pace_seconds`` from now, never all at once.
    Reasons: DAILY_CALLS_USED (share spent in this eBay window), CARDS_FIRST, PACED.
    """
    seconds = max(1, int(window["seconds"]))
    left = min(seconds, max(0.0, (window["reset"] - now).total_seconds()))
    elapsed = seconds - left
    reserve = max(CARDS_FLOOR, -(-(max(0, window["limit"] - share) * left) // seconds))
    room = int(window["remaining"] - reserve)
    paced = int(-(-share * min(seconds, elapsed + pace_seconds) // seconds))
    detail = {"ebay_remaining": window["remaining"], "ebay_limit": window["limit"],
              "ebay_reset": window["reset"].isoformat(), "reserve_for_others": int(reserve),
              "used_in_window": used_in_window, "share": share, "paced_share": paced}
    budget = min(pass_max_calls, share - used_in_window, paced - used_in_window, room)
    if share - used_in_window < 1:
        detail["reason"] = "DAILY_CALLS_USED"
    elif room < 1:
        detail["reason"] = "CARDS_FIRST"
    elif paced - used_in_window < 1:
        detail["reason"] = "PACED"
    return max(0, int(budget)), detail


def resume_after(retry_after_seconds: Any, now: datetime, reset: datetime | None) -> datetime:
    """When to ask eBay again after a 429: its Retry-After if given, else its reset."""
    wait = retry_after_seconds
    if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait >= 0:
        return now + max(MIN_COOL_DOWN, timedelta(seconds=float(wait)))
    if reset is not None and reset > now:
        return reset
    return next_fallback_reset(now)
