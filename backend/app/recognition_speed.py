"""Scan-speed helpers (task 17c): quick match, shared hint lookups, limits.

Nothing here decides a card's identity. The quick match is a *suggestion*
shown while the full scan (vision + every evidence source + the unchanged
decision rules) is still running; it never marks anything exact, never
selects a card for the seller and is replaced by the full result.
"""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

# --- Quick match thresholds -------------------------------------------------
# hash_similarity compares 256-bit dHash fingerprints (best over crops and
# rotations). Unrelated photos sit around 0.5-0.65. The scoring code already
# treats 0.90 as "strong visual support" and needs 0.94 before repeated
# human-verified scans count as exact-printing visual evidence; the quick
# match uses that stricter 0.94 bar, and only for VERIFIED (approved artwork)
# fingerprints, never PROVISIONAL ones (those are retrieval-only).
QUICK_MATCH_MIN_SIMILARITY = 0.94
# "Unique": every other catalogue printing must be at least this far behind.
# 0.10 is the decision rules' default runner-up margin
# (TCG_RECOGNITION_MIN_MARGIN_BPS=1000). Reprints and parallels that share
# artwork land within it, so they never get a quick match.
QUICK_MATCH_MIN_MARGIN = 0.10
QUICK_MATCH_TRUST = "VERIFIED"


def quick_match_from_hints(hints: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Return {"match": hint-or-None, "reason": str} for the ranked hints."""
    ranked = sorted(
        (hint for hint in hints if hint.get("catalogue_id") is not None),
        key=lambda hint: -float(hint.get("similarity") or 0.0),
    )
    if not ranked:
        return {"match": None, "reason": "NO_REFERENCE_MATCH"}
    top = ranked[0]
    top_similarity = float(top.get("similarity") or 0.0)
    if str(top.get("trust_level") or "") != QUICK_MATCH_TRUST:
        return {"match": None, "reason": "TOP_MATCH_NOT_VERIFIED"}
    if top_similarity < QUICK_MATCH_MIN_SIMILARITY:
        return {"match": None, "reason": "TOP_MATCH_TOO_WEAK"}
    runner = next(
        (hint for hint in ranked[1:] if str(hint.get("catalogue_id")) != str(top.get("catalogue_id"))),
        None,
    )
    runner_similarity = float(runner.get("similarity") or 0.0) if runner else 0.0
    if top_similarity - runner_similarity < QUICK_MATCH_MIN_MARGIN:
        return {"match": None, "reason": "NOT_UNIQUE"}
    return {
        "match": {
            "catalogue_id": top["catalogue_id"],
            "similarity": round(top_similarity, 5),
            "runner_up_similarity": round(runner_similarity, 5) if runner else None,
            "trust_level": QUICK_MATCH_TRUST,
            "system_code": top.get("system_code"),
        },
        "reason": "STRONG_UNIQUE_REFERENCE_MATCH",
    }


# --- One reference-hint lookup per photo ------------------------------------
# The quick-match request and the full scan of the same photo arrive at
# about the same time. They share one lookup (and one database connection)
# instead of reading the fingerprint table twice. Keyed by the signed-in
# user, so nothing crosses accounts; in-process and short-lived.
HINT_CACHE_TTL_SECONDS = 120.0
HINT_CACHE_MAX_ENTRIES = 256
_HINT_CACHE: OrderedDict[tuple, tuple[float, list[dict[str, Any]]]] = OrderedDict()
_HINT_INFLIGHT: dict[tuple, asyncio.Task] = {}


def reset_shared_hints() -> None:
    _HINT_CACHE.clear()
    _HINT_INFLIGHT.clear()


async def shared_reference_hints(
    key: tuple,
    loader: Callable[[], Awaitable[list[dict[str, Any]]]],
) -> list[dict[str, Any]]:
    now = time.monotonic()
    cached = _HINT_CACHE.get(key)
    if cached is not None:
        expires_at, hints = cached
        if expires_at > now:
            _HINT_CACHE.move_to_end(key)
            return [dict(hint) for hint in hints]
        _HINT_CACHE.pop(key, None)
    task = _HINT_INFLIGHT.get(key)
    if task is None:
        task = asyncio.ensure_future(loader())
        _HINT_INFLIGHT[key] = task
    try:
        hints = await asyncio.shield(task)
    finally:
        if task.done() and _HINT_INFLIGHT.get(key) is task:
            _HINT_INFLIGHT.pop(key, None)
    # Failures raise and are never cached; the next request retries.
    _HINT_CACHE[key] = (time.monotonic() + HINT_CACHE_TTL_SECONDS, [dict(hint) for hint in hints])
    _HINT_CACHE.move_to_end(key)
    while len(_HINT_CACHE) > HINT_CACHE_MAX_ENTRIES:
        _HINT_CACHE.popitem(last=False)
    return [dict(hint) for hint in hints]


# --- Per-user cap on scans being read at once -------------------------------
# The client limit comes from the server (TCG_RECOGNITION_CLIENT_CONCURRENCY);
# this cap protects the database pool from a second tab or an old client.
# Counted per API process (each Railway replica has its own pool).
_IN_FLIGHT: dict[Any, int] = {}


class ScanSlotsFull(RuntimeError):
    pass


@asynccontextmanager
async def user_scan_slot(user_id: Any, cap: int):
    current = _IN_FLIGHT.get(user_id, 0)
    if current >= max(1, int(cap)):
        raise ScanSlotsFull(f"{current} scans already being read")
    _IN_FLIGHT[user_id] = current + 1
    try:
        yield
    finally:
        remaining = _IN_FLIGHT.get(user_id, 1) - 1
        if remaining > 0:
            _IN_FLIGHT[user_id] = remaining
        else:
            _IN_FLIGHT.pop(user_id, None)


def scans_in_flight(user_id: Any) -> int:
    return _IN_FLIGHT.get(user_id, 0)


def client_scan_settings(settings: Any) -> dict[str, Any]:
    """What the scanner page is told (no secrets, no model names)."""
    cap = int(getattr(settings, "recognition_per_user_max_in_flight", 4))
    wanted = int(getattr(settings, "recognition_client_concurrency", 2))
    return {
        "max_concurrent_scans": max(1, min(wanted, cap)),
        "per_user_max_in_flight": cap,
        "quick_match": bool(getattr(settings, "recognition_quick_match_enabled", True)),
    }


# --- Database connections held by one scan -----------------------------------
def limited_connections(factory: Callable[[], Any], limit: int):
    """Wrap a connection factory so one scan holds at most ``limit`` at once.

    The evidence lookups of a scan used to take up to four pooled connections
    together. They never open one connection inside another, so a smaller
    per-scan limit only queues them; it cannot deadlock.
    """
    slots = asyncio.Semaphore(max(1, int(limit)))

    @asynccontextmanager
    async def connection():
        async with slots:
            async with factory() as conn:
                yield conn

    return connection
