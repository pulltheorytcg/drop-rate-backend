"""Route error watch (Fable, 8 Dec 2026): a founder alert when a route keeps failing.

Found live on 8 Dec: GET /api/v1/recognition/status answered 422 to every scanner for 19 hours (#1495) and nobody
was told. Every API response is counted here per route (method + path template, never the real path with its
ids), in one-minute buckets kept for 15 minutes, in this process's memory only: the API runs as one process
(uvicorn, one replica), and a restart simply starts a fresh window.

A route is failing when, over the last 15 minutes, it had at least 20 calls and more than 20% of them failed
(status 400 or above). Not counted: 401 (signed out: expected), 404 on pages outside /api/ and on unmatched paths
(public probes and crawlers), and paths with no route at all. Every minute the watch opens one founder Action
Required item per failing route ("AUTOMATION", HIGH) and resolves it once the route is healthy again.
TCG_ROUTE_ERROR_WATCH_ENABLED (default on) switches the alert off; counting costs nothing and stays on.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from typing import Any
from uuid import UUID, uuid4

log = logging.getLogger(__name__)

WINDOW_S = 15 * 60
MIN_CALLS = 20
MAX_FAILED_SHARE = 0.20
WATCH_EVERY_S = 60
ALERT_CODE = "ROUTE_ERROR_RATE"
DEDUPE_PREFIX = "route_errors:"

# (method, path template) -> {minute: [calls, failed, {status: count}]}
_COUNTS: dict[tuple[str, str], dict[int, list]] = defaultdict(dict)


def counted(path: str, status: int) -> bool | None:
    """True: a failure; False: a success; None: not counted at all."""
    if status == 401:
        return None
    if status == 404 and not path.startswith("/api/"):
        return None
    return status >= 400


def record(method: str, route: Any, status: int, *, now: float | None = None) -> None:
    """Called once per response by the request middleware. Never raises."""
    try:
        path = getattr(route, "path", None)
        if not path:
            return                              # no route matched: crawlers and probes
        failed = counted(path, int(status))
        if failed is None:
            return
        minute = int((now if now is not None else time.time()) // 60)
        buckets = _COUNTS[(method.upper(), path)]
        bucket = buckets.get(minute)
        if bucket is None:
            bucket = buckets[minute] = [0, 0, {}]
            for old in [m for m in buckets if m <= minute - WINDOW_S // 60]:
                del buckets[old]
        bucket[0] += 1
        bucket[1] += int(failed)
        if failed:
            bucket[2][int(status)] = bucket[2].get(int(status), 0) + 1
    except Exception:  # noqa: BLE001 - counting never affects a response
        pass


def window(now: float | None = None) -> list[dict[str, Any]]:
    """Every route seen in the last 15 minutes: calls, failures, the failing statuses, and whether it alerts."""
    first = int((now if now is not None else time.time()) // 60) - WINDOW_S // 60 + 1
    rows = []
    for (method, path), buckets in list(_COUNTS.items()):
        calls = failed = 0
        statuses: dict[int, int] = {}
        for minute, (c, f, s) in list(buckets.items()):
            if minute >= first:
                calls += c
                failed += f
                for code, n in s.items():
                    statuses[code] = statuses.get(code, 0) + n
        if calls:
            rows.append({"method": method, "path": path, "calls": calls, "failed": failed,
                         "failed_share": round(failed / calls, 3), "statuses": dict(sorted(statuses.items())),
                         "alert": calls >= MIN_CALLS and failed / calls > MAX_FAILED_SHARE})
    return sorted(rows, key=lambda row: (not row["alert"], -row["failed"], row["path"]))


def dedupe_key(method: str, path: str) -> str:
    return f"{DEDUPE_PREFIX}{method} {path}"


async def watch_once(pool: Any, actor: UUID, now: float | None = None) -> dict[str, Any]:
    """Opens an Action Required item for every failing route; resolves the ones that recovered."""
    from .action_required import resolve_action_required, upsert_action_required  # noqa: PLC0415
    from .channel_alerts import _admin_owner  # noqa: PLC0415
    from .db import user_connection  # noqa: PLC0415
    rows = window(now)
    failing = {dedupe_key(r["method"], r["path"]): r for r in rows if r["alert"]}
    opened, resolved = [], []
    async with user_connection(pool, actor, f"route-watch:{uuid4()}") as connection:
        owner_id = await _admin_owner(connection)
        if owner_id is None:
            return {"opened": [], "resolved": [], "skipped": "no founder owner"}
        open_keys = {row["dedupe_key"] for row in await connection.fetch(
            "select dedupe_key from tcg.action_required_items where owner_id=$1 and code=$2 and status='OPEN'",
            owner_id, ALERT_CODE)}
        for key, row in failing.items():
            statuses = ", ".join(f"{code} × {n}" for code, n in row["statuses"].items())
            await upsert_action_required(
                connection, owner_id=owner_id, category="AUTOMATION", code=ALERT_CODE, entity_type="OWNER",
                entity_id=owner_id, dedupe_key=key, severity="HIGH",
                title=f"{row['method']} {row['path']} is failing for {round(row['failed_share'] * 100)}% of calls",
                detail=f"In the last 15 minutes {row['failed']} of {row['calls']} calls failed ({statuses}). "
                       "The app may be running without what this route gives it.",
                recommended_action="Check GET /api/v1/founder/route-health and the last deploy, "
                                   "call the route signed in, and revert the deploy if it started then.",
                metadata={k: row[k] for k in ("method", "path", "calls", "failed", "failed_share")}
                         | {"statuses": {str(k): v for k, v in row["statuses"].items()}})
            if key not in open_keys:
                opened.append(key)
        for key in open_keys - set(failing):
            await resolve_action_required(connection, owner_id=owner_id, dedupe_key=key, actor_user_id=actor)
            resolved.append(key)
    for key in opened:
        log.warning("ROUTE_ERROR_ALERT %s", key)
    return {"opened": opened, "resolved": resolved}


async def run_watch_loop(pool: Any, actor: UUID) -> None:
    """Every minute, after a short settle; started when TCG_ROUTE_ERROR_WATCH_ENABLED is on (default)."""
    await asyncio.sleep(WATCH_EVERY_S)
    while True:
        try:
            await watch_once(pool, actor)
        except Exception as exc:  # noqa: BLE001
            log.error("ROUTE_WATCH_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(WATCH_EVERY_S)


# --- Founder route: the list behind the alert ----------------------------------------------------------------------

from fastapi import APIRouter, Depends  # noqa: E402

from .access_control import require_platform_admin_request  # noqa: E402

router = APIRouter(prefix="/api/v1/founder/route-health", tags=["route-health"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("")
async def route_health_list() -> dict[str, Any]:
    """Every route called in the last 15 minutes in this API process: calls, failures, statuses, alerting."""
    rows = window()
    return {"window_minutes": WINDOW_S // 60, "min_calls": MIN_CALLS, "max_failed_share": MAX_FAILED_SHARE,
            "alerting": [row for row in rows if row["alert"]], "routes": rows}
