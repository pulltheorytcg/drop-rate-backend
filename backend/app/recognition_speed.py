"""Scan-speed helpers (task 17c): quick match, shared hint lookups, limits.

Nothing here decides a card's identity. The quick match is a *suggestion*
shown while the full scan (vision + every evidence source + the unchanged
decision rules) is still running; it never marks anything exact, never
selects a card for the seller and is replaced by the full result.
"""
from __future__ import annotations

import asyncio
import math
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
# The runner-up check can only see the fingerprints the hint lookup reads: the
# most recently updated reference rows (MAX_REFERENCE_ROWS, 10,000), every
# game, because the game is not known before the AI reading. A parallel or
# alt art outside that window cannot count as a runner-up, so "unique" is not
# a guarantee. The quick match is therefore labelled a quick guess everywhere
# (API and scanner), is never selectable, and the full scan replaces it.
QUICK_MATCH_CERTAINTY = "QUICK_GUESS"
QUICK_MATCH_RUNNER_UP_SCOPE = "RECENT_REFERENCE_WINDOW_ALL_GAMES"


def quick_match_thresholds(settings: Any) -> tuple[float, float]:
    """(minimum similarity, minimum margin) from settings; the constants above are the defaults."""
    return (
        int(getattr(settings, "recognition_quick_match_min_similarity_bps",
                    round(QUICK_MATCH_MIN_SIMILARITY * 10_000))) / 10_000,
        int(getattr(settings, "recognition_quick_match_min_margin_bps",
                    round(QUICK_MATCH_MIN_MARGIN * 10_000))) / 10_000,
    )


def quick_match_from_hints(
    hints: Sequence[Mapping[str, Any]],
    *,
    min_similarity: float = QUICK_MATCH_MIN_SIMILARITY,
    min_margin: float = QUICK_MATCH_MIN_MARGIN,
) -> dict[str, Any]:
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
    if top_similarity < min_similarity:
        return {"match": None, "reason": "TOP_MATCH_TOO_WEAK"}
    runner = next(
        (hint for hint in ranked[1:] if str(hint.get("catalogue_id")) != str(top.get("catalogue_id"))),
        None,
    )
    runner_similarity = float(runner.get("similarity") or 0.0) if runner else 0.0
    if top_similarity - runner_similarity < min_margin:
        return {"match": None, "reason": "NOT_UNIQUE"}
    return {
        "match": {
            "catalogue_id": top["catalogue_id"],
            "similarity": round(top_similarity, 5),
            "runner_up_similarity": round(runner_similarity, 5) if runner else None,
            "trust_level": QUICK_MATCH_TRUST,
            "system_code": top.get("system_code"),
            "certainty": QUICK_MATCH_CERTAINTY,
            "runner_up_scope": QUICK_MATCH_RUNNER_UP_SCOPE,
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


# --- Database pool budget for scans (review fix, PR #1209) -------------------
# The API request pool is TCG_DB_POOL_MAX connections per process (5 today).
# Scans must never be able to take all of it, so the rest of the app (sign-in,
# pages, saving a sale) always has a reserve. The formula:
#
#   reserve          R = max(2, ceil(P / 4))
#   scan budget      S = max(1, P - R)      all scans together, process-wide
#   per scan         C = min(TCG_RECOGNITION_DB_CONNECTIONS_PER_SCAN, S)
#   per seller       U = min(TCG_RECOGNITION_PER_USER_MAX_IN_FLIGHT, max(2, S // C))
#
#   P = 5  -> R = 2, S = 3, C = 2, U = 2  (main: two photos at a time, no cap)
#   P = 12 -> R = 3, S = 9, C = 2, U = 4
#
# S is a hard limit: every connection a scan or a quick match opens passes a
# process-wide gate of S slots, so any number of scans (from any number of
# sellers) hold at most S connections between them. U and C only share that
# budget out fairly. All of this is per API process; each process has its own
# pool of P, so the guarantee holds per process. Production runs one uvicorn
# process on one replica (CODE_IMPROVEMENTS.md, I2), so U is also the real
# per-seller limit; with more processes a seller could have U per process.
POOL_RESERVE_MIN = 2


def scan_capacity(settings: Any) -> dict[str, int]:
    pool = max(1, int(getattr(settings, "db_pool_max", 5) or 5))
    reserve = max(POOL_RESERVE_MIN, math.ceil(pool / 4))
    budget = max(1, pool - reserve)
    per_scan = max(1, min(int(getattr(settings, "recognition_db_connections_per_scan", 2)), budget))
    configured_cap = max(1, int(getattr(settings, "recognition_per_user_max_in_flight", 4)))
    per_user = max(1, min(configured_cap, max(2, budget // per_scan)))
    return {
        "pool": pool,
        "reserve": reserve,
        "scan_connection_budget": budget,
        "connections_per_scan": per_scan,
        "per_user_max_in_flight": per_user,
    }


_POOL_GATES: dict[tuple[int, int], asyncio.Semaphore] = {}


def _pool_gate(budget: int) -> asyncio.Semaphore:
    # One semaphore per event loop (tests run several loops in one process).
    key = (id(asyncio.get_running_loop()), max(1, int(budget)))
    gate = _POOL_GATES.get(key)
    if gate is None:
        gate = _POOL_GATES[key] = asyncio.Semaphore(key[1])
    return gate


def scan_connections_in_use(budget: int) -> int:
    gate = _POOL_GATES.get((id(asyncio.get_running_loop()), max(1, int(budget))))
    return 0 if gate is None else max(1, int(budget)) - gate._value


# --- Per-user cap on scans being read at once -------------------------------
# The client limit comes from the server (TCG_RECOGNITION_CLIENT_CONCURRENCY);
# this cap keeps one seller from filling the shared scan budget. Counted per
# API process. Quick matches have their own counter (key ("quick", user)).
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
        # Also runs on errors and on cancellation (client gone, deadline).
        remaining = _IN_FLIGHT.get(user_id, 1) - 1
        if remaining > 0:
            _IN_FLIGHT[user_id] = remaining
        else:
            _IN_FLIGHT.pop(user_id, None)


def scans_in_flight(user_id: Any) -> int:
    return _IN_FLIGHT.get(user_id, 0)


def client_scan_settings(settings: Any) -> dict[str, Any]:
    """What the scanner page is told (no secrets, no model names)."""
    cap = scan_capacity(settings)["per_user_max_in_flight"]
    wanted = int(getattr(settings, "recognition_client_concurrency", 2))
    return {
        "max_concurrent_scans": max(1, min(wanted, cap)),
        "per_user_max_in_flight": cap,
        "quick_match": bool(getattr(settings, "recognition_quick_match_enabled", True)),
        "capture": capture_settings(settings),
        # Plan 25 step (c): the scanner tries the live number pre-read; the route itself
        # answers founder accounts only, and the scanner stops on any refusal.
        "live_pre_read": bool(getattr(settings, "live_pre_read_enabled", False)
                              and getattr(settings, "ocr_reader_url", None)),
        # 7 Dec 2026 (Fable step C): the capture gate; the status route tells founder and listed
        # test accounts only (recognition.recognition_status), everyone else gets None.
        "capture_gate": capture_gate_settings(settings),
        # 8 Dec 2026: the early sheet; the status route tells founder and listed test accounts only.
        "free_first_early": bool(getattr(settings, "free_first_early_sheet_enabled", False)),
    }


def capture_gate_settings(settings: Any) -> dict[str, Any] | None:
    """The scanner's capture gate thresholds (preview sharpness at 1000 px, card fill), or None when off."""
    if not getattr(settings, "capture_gate_enabled", False):
        return None
    return {"bottom_min": int(getattr(settings, "capture_gate_bottom_min", 0)),
            "guide_min": int(getattr(settings, "capture_gate_guide_min", 0)),
            "relative": int(getattr(settings, "capture_gate_relative_pct", 90)) / 100,
            "window": int(getattr(settings, "capture_gate_window", 6)),
            "zoom": int(getattr(settings, "capture_gate_zoom_pct", 200)) / 100,
            "lens": str(getattr(settings, "capture_gate_lens", "default") or "default"),
            "fill_max": int(getattr(settings, "capture_gate_fill_max_pct", 103)) / 100,
            "fill_min": int(getattr(settings, "capture_gate_fill_min_pct", 70)) / 100,
            "ready_ms": int(getattr(settings, "capture_gate_ready_ms", 300)),
            "auto_anyway_ms": int(getattr(settings, "capture_gate_auto_anyway_ms", 4000))}


def capture_settings(settings: Any) -> dict[str, Any]:
    """The scanner's photo checks and photo size (plan 25 stage one); defaults are the 4 Dec calibration."""
    return {
        "blur_limit": int(getattr(settings, "capture_blur_limit_bps", 3200)) / 10_000,
        "number_detail_limit": int(getattr(settings, "capture_number_detail_limit_bps", 4000)) / 10_000,
        "output_long_edge": int(getattr(settings, "capture_output_long_edge", 2800)),
        "jpeg_quality": int(getattr(settings, "capture_jpeg_quality_pct", 92)) / 100,
        "still_long_edge": int(getattr(settings, "capture_still_long_edge", 2560)),
        "use_anyway_after": int(getattr(settings, "capture_use_anyway_after", 2)),
        "sharp_number_detail": int(getattr(settings, "capture_sharp_number_detail_bps", 4000)) / 10_000,
    }


# --- Database connections held by one photo ----------------------------------
# A photo's quick match and its full scan share one per-photo limit, so the
# two together never hold more than C connections (keyed by user and photo).
_PHOTO_LIMITS: dict[tuple, list] = {}


@asynccontextmanager
async def photo_connection_slots(key: tuple, limit: int):
    entry = _PHOTO_LIMITS.get(key)
    if entry is None:
        entry = _PHOTO_LIMITS[key] = [asyncio.Semaphore(max(1, int(limit))), 0]
    entry[1] += 1
    try:
        yield entry[0]
    finally:
        entry[1] -= 1
        if entry[1] <= 0 and _PHOTO_LIMITS.get(key) is entry:
            _PHOTO_LIMITS.pop(key, None)


def limited_connections(
    factory: Callable[[], Any],
    limit: int,
    *,
    slots: asyncio.Semaphore | None = None,
    pool_budget: int | None = None,
):
    """Wrap a connection factory so one photo holds at most ``limit`` at once.

    ``slots`` shares the per-photo limit with the photo's quick match;
    ``pool_budget`` adds the process-wide scan gate (``scan_capacity``). The
    evidence lookups of a scan never open one connection inside another, so
    both limits only queue them; they cannot deadlock.
    """
    per_photo = slots or asyncio.Semaphore(max(1, int(limit)))

    @asynccontextmanager
    async def connection():
        async with per_photo:
            if pool_budget is None:
                async with factory() as conn:
                    yield conn
            else:
                async with _pool_gate(pool_budget):
                    async with factory() as conn:
                        yield conn

    return connection
