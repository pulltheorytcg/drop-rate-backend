"""Silent job watch (Fable, 19 Dec 2026): a founder alert when a price job simply stops running.

The scheduled job watch (job_health.py) alerts when a job FAILS on two days. It cannot see a job that
stops writing runs at all, and nothing watched the shared catalogue list that browse pages read:

* Found on 19 Dec: that list had not been republished since 6 Dec 15:41. Every attempt (about 195 a day)
  ended MISMATCH, so every card page ran as slow live SQL for 13 days, and nobody was told.

This module adds the two missing checks. It reads only what the jobs already store.

1. A watched job (``EXPECTED``) whose last successful run is older than its limit. Each limit is about
   twice the longest gap between successes seen in the 30 days to 19 Dec (in brackets below), so one
   missed run does not alert and two do. A job with no successful run at all is not reported: it has
   never run here, or its journal is not readable, and silence cannot be told from "not used".
2. The shared catalogue list: the database has moved on from the published list and the last
   publication is older than ``PUBLICATION_MAX_AGE`` (6 hours; a healthy republish takes minutes).
   Only checked while that delivery is switched on.

One Action Required item per silent job, closed by itself once the job succeeds again. Nothing is retried,
no provider is called and no price is changed. Not checked during an operator bulk hold (jobs are paused
on purpose then), and open items are left as they are.

Jobs switched off on purpose (PokeWallet, the daily eBay sold-price job) are not in ``EXPECTED``. A
watched job that is later switched off on purpose is named in TCG_JOB_SILENCE_IGNORE (comma separated).

TCG_JOB_SILENCE_WATCH_ENABLED (default off) switches it on. It runs inside the scheduled job watch loop
(every 30 minutes), so that watch must be on too.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

log = logging.getLogger(__name__)

ALERT_CODE = "SCHEDULED_JOB_SILENT"
DEDUPE_PREFIX = "silent_job:"
PUBLICATION_KEY = "LIVE_CATALOGUE_PUBLICATION"
PUBLICATION_MAX_AGE = timedelta(hours=6)

# job: (plain name, longest allowed time since the last successful run)
EXPECTED: dict[str, tuple[str, timedelta]] = {
    "REFERENCE_PRICES": ("Reference prices (daily)", timedelta(hours=48)),                    # [26 h]
    "CARDMARKET_VALUES": ("Cardmarket values for held cards (daily)", timedelta(hours=48)),   # [24 h]
    "DROP_RATE_DAILY_MODEL": ("Drop Rate daily price model", timedelta(hours=48)),            # [24 h]
    "EBAY_ASKING_PRICES": ("eBay asking-price runs", timedelta(hours=48)),                    # [24 h]
    "CARDTRADER_EXPANSION_GUIDES": ("CardTrader price guides", timedelta(hours=24)),          # [3 h]
    "CATALOGUE_COVERAGE": ("Catalogue coverage pass", timedelta(hours=36)),                   # [14 h]
    "SEALED_REFERENCE_PRICES": ("Sealed product prices (weekly)", timedelta(days=9)),         # [7 days]
    "CATALOGUE_VALUES": ("Catalogue values (weekly)", timedelta(days=9)),                     # [7 days]
}

LAST_SUCCESS_SQL = """
select job, max(at) as last_ok from (
  select 'EBAY_ASKING_PRICES'::text as job, finished_at as at from tcg.reference_asking_runs
   where status = 'COMPLETE' and started_at > $1::timestamptz - interval '60 days'
  union all
  select coalesce(metadata->>'job', source), coalesce(completed_at, created_at) from tcg.market_ingestion_runs
   where status = 'SUCCEEDED' and created_at > $1::timestamptz - interval '60 days'
  union all
  select job, finished_at from tcg.catalogue_job_runs
   where status = 'COMPLETE' and started_at > $1::timestamptz - interval '60 days'
) s where job = any($2::text[]) group by job
"""
PUBLICATION_SQL = """select generation, published_generation, published_at
 from tcg_private.live_catalogue_r2_publication where singleton"""


def enabled() -> bool:
    return os.getenv("TCG_JOB_SILENCE_WATCH_ENABLED", "false").strip().lower() in ("true", "1")


def ignored() -> set[str]:
    return {name.strip().upper() for name in os.getenv("TCG_JOB_SILENCE_IGNORE", "").split(",") if name.strip()}


def dedupe_key(job: str) -> str:
    return f"{DEDUPE_PREFIX}{job}"


def _when(value: Any) -> str:
    return value.astimezone(timezone.utc).strftime("%d %b %H:%M UTC") if isinstance(value, datetime) else "never"


def silent(rows: list[dict[str, Any]], now: datetime, skip: set[str] = frozenset()) -> list[dict[str, Any]]:
    """Watched jobs whose last success is older than their limit. Unknown jobs and bad dates are left out."""
    found = []
    for row in rows:
        job, last_ok = row.get("job"), row.get("last_ok")
        if job not in EXPECTED or job in skip or not isinstance(last_ok, datetime) or last_ok.tzinfo is None:
            continue
        name, limit = EXPECTED[job]
        if now - last_ok > limit:
            found.append({"job": job, "name": name, "last_ok": last_ok, "limit": limit})
    return found


def publication_stuck(state: Any, now: datetime) -> dict[str, Any] | None:
    """The published catalogue list is behind the database and has been for longer than the limit."""
    if not state:
        return None
    generation, published, at = state["generation"], state["published_generation"], state["published_at"]
    if generation is None or generation == published:
        return None
    if isinstance(at, datetime) and at.tzinfo is not None and now - at <= PUBLICATION_MAX_AGE:
        return None
    return {"generation": generation, "published_generation": published,
            "published_at": at if isinstance(at, datetime) else None}


async def _publication_state(connection: Any) -> Any:
    from .catalogue_r2_live import enabled as delivery_enabled  # noqa: PLC0415
    if not delivery_enabled("DELIVERY"):
        return None
    try:
        async with connection.transaction():
            return await connection.fetchrow(PUBLICATION_SQL)
    except Exception as exc:  # noqa: BLE001 - a missing table or grant must not stop the job checks
        log.warning("SILENT_JOB_WATCH_PUBLICATION_UNREADABLE type=%s", type(exc).__name__)
        return False


async def watch_once(pool: Any, actor: UUID, now: datetime | None = None) -> dict[str, Any]:
    """Opens one item per silent job (and for a stuck catalogue list); resolves the ones that recovered."""
    from .action_required import resolve_action_required, upsert_action_required  # noqa: PLC0415
    from .channel_alerts import _admin_owner  # noqa: PLC0415
    from .database_capacity import operator_bulk_hold_requested  # noqa: PLC0415
    from .db import user_connection  # noqa: PLC0415
    if not enabled():
        return {"opened": [], "resolved": [], "alerting": [], "skipped": "switched off"}
    if operator_bulk_hold_requested():
        return {"opened": [], "resolved": [], "alerting": [], "skipped": "operator bulk hold"}
    now = now or datetime.now(timezone.utc)
    opened, resolved, alerting = [], [], []
    async with user_connection(pool, actor, f"silent-job-watch:{uuid4()}") as connection:
        owner_id = await _admin_owner(connection)
        if owner_id is None:
            return {"opened": [], "resolved": [], "alerting": [], "skipped": "no founder owner"}
        rows = [dict(row) for row in await connection.fetch(LAST_SUCCESS_SQL, now, sorted(EXPECTED))]
        state = await _publication_state(connection)
        open_keys = {row["dedupe_key"] for row in await connection.fetch(
            "select dedupe_key from tcg.action_required_items where owner_id=$1 and code=$2 and status='OPEN'",
            owner_id, ALERT_CODE)}
        bad: dict[str, dict[str, Any]] = {}
        for row in silent(rows, now, ignored()):
            hours = int(row["limit"].total_seconds() // 3600)
            bad[dedupe_key(row["job"])] = dict(
                title=f"{row['name']} has not run successfully since {_when(row['last_ok'])}",
                detail=(f"No successful run for more than {hours} hours. It is not reported as failing, so it "
                        "has most likely stopped being started."),
                recommended_action="Check that the job's switch is still on and the API's background loop is "
                                   "running. If it was switched off on purpose, add it to "
                                   "TCG_JOB_SILENCE_IGNORE. This item closes itself on the next successful run.",
                metadata={"job": row["job"], "last_success_at": row["last_ok"].isoformat(), "limit_hours": hours})
        stuck = publication_stuck(state, now) if state else None
        if stuck:
            bad[dedupe_key(PUBLICATION_KEY)] = dict(
                title=f"Catalogue list for browse pages not republished since {_when(stuck['published_at'])}",
                detail=("The database has changed since the published list and republishing keeps not "
                        "finishing. Card pages still work, from slower live database reads, and may time out."),
                recommended_action="Look for CATALOGUE_R2_LIVE_PUBLICATION in the API log: MISMATCH names what "
                                   "differs between the list and the database. This item closes itself once "
                                   "a publication succeeds.",
                metadata={"job": PUBLICATION_KEY, "generation": stuck["generation"],
                          "published_generation": stuck["published_generation"],
                          "published_at": stuck["published_at"].isoformat() if stuck["published_at"] else None})
        for key, item in bad.items():
            await upsert_action_required(
                connection, owner_id=owner_id, category="AUTOMATION", code=ALERT_CODE, entity_type="OWNER",
                entity_id=owner_id, dedupe_key=key, severity="HIGH", **item)
            alerting.append(item["metadata"]["job"])
            if key not in open_keys:
                opened.append(key)
        # An unreadable publication state (False) proves nothing: its open item stays as it is.
        for key in open_keys - set(bad) - ({dedupe_key(PUBLICATION_KEY)} if state is False else set()):
            await resolve_action_required(connection, owner_id=owner_id, dedupe_key=key, actor_user_id=actor)
            resolved.append(key)
    for key in opened:
        log.warning("SILENT_JOB_ALERT %s", key)
    return {"opened": opened, "resolved": resolved, "alerting": alerting}
