"""Fair shares of eBay's Browse window between the jobs that spend it (24 Dec 2026; switch off).

eBay gives this application one Browse allowance (5,000 calls a window that resets at 08:00 UTC).
Until now each job planned its own spending: the card asking collector stopped 500 calls short of
eBay's remaining allowance, book asking and the football sweep kept 500 / 300 calls a window and gave
way to the cards (``ebay_window.plan_budget``), the other ledger jobs counted their own UTC day. Who
got calls depended on who ran first in eBay's window.

With ``TCG_EBAY_SHARES_ENABLED=true`` every consumer has a guaranteed minimum inside eBay's window:

* ``BOOKS`` (comic and manga asking, ``BOOK_ASKING_PRICE_V1``), ``FOOTBALL``
  (``FOOTBALL_LISTING_SWEEP_V1``) and ``OTHER`` (every other ledger job: book listing context, figures,
  probes, market adapter) take their minimum from an environment variable, bounded;
* ``CARDS`` (the card asking collector and the graded check) get the rest of eBay's limit.

Until the release point (``TCG_EBAY_SHARE_RELEASE_PERCENT`` of the window, default 75%: 02:00 UTC for
an 08:00 reset) the unspent part of every consumer's minimum is protected: nobody else may spend it.
From the release point to the reset that protection falls in a straight line to nothing, and what it
frees is offered to every consumer, a quarter each per plan, so unused share rolls to the others
later in the day.

Guarantees, all from one pure function (``allowance``):

* never more than eBay's remaining allowance, less ``SAFETY_MARGIN``: the plans of all four consumers
  made from one snapshot add up to at most that, so two consumers planning at once cannot overspend;
* a consumer never spends another consumer's protected calls;
* if eBay's remaining allowance is below the protected total (calls spent outside the ledger), every
  protected amount shrinks in the same proportion, so nobody is shut out and nobody overspends;
* a usage counter that cannot be read means no call (``SHARE_COUNTER_UNREADABLE``), every consumer.

``NARUTO`` (24 Dec 2026, the Naruto set sweep ``naruto_set_sweep.py``, job ``NARUTO_SET_SWEEP_V1``)
is a fifth consumer only while ``TCG_EBAY_SHARE_NARUTO`` is above 0 (default 0, at most 500). At 0
nothing changes for the other four (same minimums, released calls still split four ways) and the
Naruto sweep gets no call (``SHARE_ZERO``). Above 0 it is protected like the others, comes out of
the cards' rest, and released calls are split five ways.

Off (the default): nothing here is read and every job plans exactly as before.
Pure arithmetic apart from ``read_usage``; no rule about matching, prices or sellers lives here.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any, Mapping

FLAG = "TCG_EBAY_SHARES_ENABLED"

CARDS, BOOKS, FOOTBALL, OTHER, NARUTO = "CARDS", "BOOKS", "FOOTBALL", "OTHER", "NARUTO"
CONSUMERS = (CARDS, BOOKS, FOOTBALL, OTHER)
# NARUTO takes part only while its share is above 0 (``active``).
ALL_CONSUMERS = CONSUMERS + (NARUTO,)
_OPTIONAL = (NARUTO,)

# Ledger job -> consumer. A collector run row carries no job name; it and the graded check are cards.
_CARD_JOBS = frozenset({"", "GRADED_ASKING_V1"})
_JOB_CONSUMER = {"BOOK_ASKING_PRICE_V1": BOOKS, "FOOTBALL_LISTING_SWEEP_V1": FOOTBALL,
                 "NARUTO_SET_SWEEP_V1": NARUTO}

# (variable, default, lowest, highest). Defaults are today's own caps for books and football; OTHER
# used at most 85 calls in a window between 18 and 24 Dec 2026. Books stay at or under 500 because
# the ledger's own 500 a UTC day (ebay_call_ledger.NEW_LINE_DAILY_CAP) and the book job's 500 a window
# still apply, and are not raised here.
SHARE_VARIABLES = {
    BOOKS: ("TCG_EBAY_SHARE_BOOKS", 500, 0, 500),
    FOOTBALL: ("TCG_EBAY_SHARE_FOOTBALL", 300, 0, 1500),
    OTHER: ("TCG_EBAY_SHARE_OTHER", 150, 0, 500),
    # 24 Dec 2026: the Naruto eBay UK set sweep. 0 = not a consumer (no call for it).
    NARUTO: ("TCG_EBAY_SHARE_NARUTO", 0, 0, 500),
}
RELEASE_VARIABLE = ("TCG_EBAY_SHARE_RELEASE_PERCENT", 75, 50, 95)
# Calls nobody plans for, so a counter a moment behind can never reach eBay's own limit.
SAFETY_MARGIN = 25
# The cards always keep at least this much of eBay's limit as their own minimum.
CARDS_MINIMUM_FRACTION = 0.5
# eBay's documented Browse allowance; used only for OTHER, which does not read eBay's answer.
ASSUMED_LIMIT = 5000

USAGE_SQL = """select coalesce(report->>'job','') as job, coalesce(sum(requests),0)::integer as calls
 from tcg.reference_asking_runs
 where started_at>=$1::timestamptz and budget_day>=($1::timestamptz at time zone 'UTC')::date
 group by 1"""


class ShareRefused(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def enabled() -> bool:
    return os.getenv(FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def _bounded(variable: str, default: int, low: int, high: int) -> int:
    """A whole number from the environment, clamped to its bounds; anything unreadable is the default."""
    raw = os.getenv(variable, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(low, min(high, value))


def configured() -> dict:
    """``{"shares": {BOOKS, FOOTBALL, OTHER[, NARUTO]}, "release_percent"}`` from the environment,
    bounded. NARUTO is listed only while its share is above 0."""
    shares = {name: _bounded(*spec) for name, spec in SHARE_VARIABLES.items()}
    shares = {name: value for name, value in shares.items() if name not in _OPTIONAL or value > 0}
    return {"shares": shares, "release_percent": _bounded(*RELEASE_VARIABLE)}


def summary() -> dict:
    """What a report shows: the switch and the bounded settings in force."""
    return {"enabled": enabled(), **configured(), "safety_margin": SAFETY_MARGIN}


def consumer_of(job: Any) -> str:
    job = "" if job is None else str(job)
    if job in _CARD_JOBS:
        return CARDS
    return _JOB_CONSUMER.get(job, OTHER)


def usage_by_consumer(rows: Any) -> dict:
    """Ledger rows ``(job, calls)`` added up by consumer. A row that does not read cleanly fails closed."""
    used = dict.fromkeys(ALL_CONSUMERS, 0)
    for row in rows:
        try:
            job, calls = row["job"], row["calls"]
        except (KeyError, TypeError, IndexError):
            job, calls = row[0], row[1]
        calls = int(calls)  # PGlite returns numbers as text
        if calls < 0:
            raise ShareRefused("SHARE_COUNTER_UNREADABLE")
        used[consumer_of(job)] += calls
    return used


async def read_usage(connection: Any, start: datetime) -> dict:
    """Calls each consumer has spent since eBay's window began. Any failure: ``ShareRefused``."""
    try:
        return usage_by_consumer(await connection.fetch(USAGE_SQL, start))
    except ShareRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - an unreadable counter means no call
        raise ShareRefused("SHARE_COUNTER_UNREADABLE") from exc


def minimums(limit: int, shares: Mapping[str, int]) -> dict:
    """Each consumer's guaranteed minimum in a window of ``limit`` calls.

    If the configured shares would leave the cards under half of ``limit`` (a smaller eBay allowance),
    they shrink in proportion: deterministic, whole calls, rounded down."""
    usable = max(0, int(limit) - SAFETY_MARGIN)
    others = {name: max(0, int(shares.get(name, 0))) for name in (BOOKS, FOOTBALL, OTHER, NARUTO)}
    others = {name: value for name, value in others.items() if name not in _OPTIONAL or value > 0}
    ceiling = int(usable * (1 - CARDS_MINIMUM_FRACTION))
    total = sum(others.values())
    if total > ceiling:
        others = {name: value * ceiling // total for name, value in others.items()}
    return {CARDS: usable - sum(others.values()), **others}


def _protection_factor(window: Mapping[str, Any], now: datetime, release_percent: int) -> tuple[float, bool]:
    """1 until the release point, then falling in a straight line to 0 at eBay's reset."""
    seconds = max(1, int(window["seconds"]))
    left = min(seconds, max(0.0, (window["reset"] - now).total_seconds()))
    tail = seconds * (100 - release_percent) / 100
    if tail <= 0 or left >= tail:
        return 1.0, False
    return left / tail, True


def allowance(consumer: str, window: Mapping[str, Any], used: Mapping[str, int], now: datetime,
              config: Mapping[str, Any] | None = None) -> tuple[int, dict]:
    """Calls ``consumer`` may plan right now, and why.

    ``window``: eBay's ``{limit, remaining, reset, seconds}``; ``used``: calls by consumer inside it.
    Returns ``(budget, detail)``; ``detail["reason"]`` says why the budget is nought:
    SHARE_USED (own minimum spent and nothing released yet), OTHERS_PROTECTED (eBay's remaining
    allowance is held for the others' unspent minimums), NO_ALLOWANCE (eBay has nothing left).
    """
    if consumer not in ALL_CONSUMERS:
        raise ShareRefused("UNKNOWN_CONSUMER")
    config = config or configured()
    release_percent = int(config["release_percent"])
    mins = minimums(window["limit"], config["shares"])
    if consumer not in mins:
        # An optional consumer with no share (NARUTO at 0) takes no call, protected or released.
        return 0, {"consumer": consumer, "minimum": 0, "used_in_window": int(used.get(consumer, 0)),
                   "protected_own": 0, "protected_others": 0, "released": False, "extra": 0,
                   "ebay_remaining": int(window["remaining"]), "ebay_limit": int(window["limit"]),
                   "ebay_reset": window["reset"].isoformat(), "release_percent": release_percent,
                   "reason": "SHARE_ZERO"}
    names = tuple(name for name in ALL_CONSUMERS if name in mins)
    available = max(0, int(window["remaining"]) - SAFETY_MARGIN)
    factor, released = _protection_factor(window, now, release_percent)
    unspent = {name: max(0, mins[name] - max(0, int(used.get(name, 0)))) for name in names}
    protected = {name: int(unspent[name] * factor) for name in names}
    total = sum(protected.values())
    if total > available:
        # Calls were spent that the ledger did not see: everyone's protection shrinks alike.
        protected = {name: value * available // total for name, value in protected.items()}
        total = sum(protected.values())
    free = available - total
    extra = free // len(names) if released else 0
    budget = protected[consumer] + extra
    detail = {"consumer": consumer, "minimum": mins[consumer], "used_in_window": int(used.get(consumer, 0)),
              "protected_own": protected[consumer], "protected_others": total - protected[consumer],
              "released": released, "extra": extra, "ebay_remaining": int(window["remaining"]),
              "ebay_limit": int(window["limit"]), "ebay_reset": window["reset"].isoformat(),
              "release_percent": release_percent}
    if budget < 1:
        if available < 1:
            detail["reason"] = "NO_ALLOWANCE"
        elif unspent[consumer] < 1 and not released:
            detail["reason"] = "SHARE_USED"
        else:
            detail["reason"] = "OTHERS_PROTECTED"
    return max(0, int(budget)), detail


def paced_allowance(consumer: str, window: Mapping[str, Any], used: Mapping[str, int], now: datetime, *,
                    pass_max_calls: int, pace_seconds: int,
                    config: Mapping[str, Any] | None = None) -> tuple[int, dict]:
    """``allowance`` for a job that spreads its own minimum across the window (books, football).

    The own minimum is spent no faster than it falls due ``pace_seconds`` ahead (as
    ``ebay_window.plan_budget`` paces a share); released calls are not paced. Reason PACED when the
    pacing alone says wait."""
    budget, detail = allowance(consumer, window, used, now, config)
    seconds = max(1, int(window["seconds"]))
    left = min(seconds, max(0.0, (window["reset"] - now).total_seconds()))
    elapsed = seconds - left
    due = int(-(-detail["minimum"] * min(seconds, elapsed + pace_seconds) // seconds))
    paced_own = max(0, due - detail["used_in_window"])
    detail["paced_share"] = due
    planned = min(pass_max_calls, budget, min(paced_own, detail["protected_own"]) + detail["extra"])
    if planned < 1 and budget >= 1:
        detail["reason"] = "PACED"
    return max(0, int(planned)), detail


def other_window_start(now: datetime) -> datetime:
    """Where eBay's window began, without asking eBay (the last 08:00 UTC), for the OTHER cap."""
    from .ebay_window import fallback_window_start
    return fallback_window_start(now)


def other_left(used: Mapping[str, int], config: Mapping[str, Any] | None = None) -> int:
    """Calls the OTHER jobs may still make in this window: their minimum, never more.

    These jobs reserve one call at a time through the ledger and do not read eBay's allowance, so
    they take no released calls; the cards and the paced jobs protect this minimum for them."""
    config = config or configured()
    return max(0, minimums(ASSUMED_LIMIT, config["shares"])[OTHER] - max(0, int(used.get(OTHER, 0))))


def window_start(window: Mapping[str, Any]) -> datetime:
    return window["reset"] - timedelta(seconds=int(window["seconds"]))
