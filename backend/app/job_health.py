"""Scheduled job watch (Fable, 11 Dec 2026): a founder alert when a scheduled job keeps failing.

Found on 11 Dec: the daily eBay sold-price job (LIVE_EBAY_MARKET_V1) had failed every day since 1 Nov, and
n8n's DR-98 task lists failed again all week, and nobody was told. This is the sibling of the route error watch
(route_health.py): it reads every scheduled job's own run journal and opens ONE founder Action Required item
per job that has been failing for 2 days running, and resolves it on its own once the job succeeds again.

The journals, and what counts:
- tcg.reference_asking_runs (eBay asking prices):   COMPLETE = success, FAILED = failure
- tcg.market_ingestion_runs (by metadata job, else source): SUCCEEDED = success, FAILED = failure
- tcg.catalogue_job_runs (by job):                  COMPLETE = success, FAILED = failure
- tcg.reference_sync_runs (by source, as SYNC:<source>): COMPLETE = success, FAILED = failure
- tcg.automation_runs (by job_type, e.g. N8N:<workflow>): the API records n8n failures only, so a run there
  counts as a failure when its result status is FAILED or ERROR, and as a success otherwise.
Anything else (STOPPED to protect the eBay daily allowance, INCOMPLETE at a per-run cap, BLOCKED because a
source is switched off, RUNNING) is neither: a normal pause never alerts, and a job that is switched off does
not run, so it never alerts.

A job is failing when, in the last 48 hours, it has no successful run and it failed on at least 2 different
UTC days. A job that recovers (a successful run in the window) resolves its item at the next check.

Runs every 30 minutes, the first time about a minute after the API starts (so a deploy backfills at once).
TCG_JOB_FAILURE_WATCH_ENABLED (default on) switches it off. Read only, apart from the Action Required items.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

log = logging.getLogger(__name__)

WINDOW_HOURS = 48
MIN_FAILED_DAYS = 2
WATCH_EVERY_S = 30 * 60
FIRST_CHECK_AFTER_S = 60
ALERT_CODE = "SCHEDULED_JOB_FAILING"
DEDUPE_PREFIX = "scheduled_job:"

JOBS_SQL = """
with runs as (
  select 'EBAY_ASKING_PRICES'::text as job, started_at as at,
         case status when 'COMPLETE' then 'OK' when 'FAILED' then 'FAILED' else 'OTHER' end as outcome,
         coalesce(report->>'reason', report->>'error') as error
    from tcg.reference_asking_runs where started_at > $1::timestamptz - make_interval(hours => $2)
  union all
  select coalesce(metadata->>'job', source), coalesce(completed_at, created_at),
         case status when 'SUCCEEDED' then 'OK' when 'FAILED' then 'FAILED' else 'OTHER' end,
         errors->0->>'code'
    from tcg.market_ingestion_runs where created_at > $1::timestamptz - make_interval(hours => $2)
  union all
  select job, started_at,
         case status when 'COMPLETE' then 'OK' when 'FAILED' then 'FAILED' else 'OTHER' end,
         coalesce(report->>'reason', report->>'error')
    from tcg.catalogue_job_runs where started_at > $1::timestamptz - make_interval(hours => $2)
  union all
  select 'SYNC:' || source, started_at,
         case status when 'COMPLETE' then 'OK' when 'FAILED' then 'FAILED' else 'OTHER' end,
         coalesce(report->>'reason', report->>'error')
    from tcg.reference_sync_runs where started_at > $1::timestamptz - make_interval(hours => $2)
  union all
  select job_type, created_at,
         case when result->>'status' in ('FAILED', 'ERROR') then 'FAILED' else 'OK' end,
         coalesce(result->>'error_code', result->>'reason')
    from tcg.automation_runs where created_at > $1::timestamptz - make_interval(hours => $2)
)
select job,
       count(*) filter (where outcome = 'FAILED')::int as failed,
       count(*) filter (where outcome = 'OK')::int as succeeded,
       count(distinct (at at time zone 'UTC')::date) filter (where outcome = 'FAILED')::int as failed_days,
       min(at) filter (where outcome = 'FAILED') as first_failed_at,
       max(at) filter (where outcome = 'FAILED') as last_failed_at,
       (array_agg(error order by at desc) filter (where outcome = 'FAILED'))[1] as last_error
  from runs
 where at <= $1::timestamptz
 group by job
having count(*) filter (where outcome = 'FAILED') > 0
 order by job
"""

LAST_SUCCESS_SQL = """
select max(at) from (
  select finished_at as at from tcg.reference_asking_runs where $1 = 'EBAY_ASKING_PRICES' and status = 'COMPLETE'
  union all
  select coalesce(completed_at, created_at) from tcg.market_ingestion_runs
   where coalesce(metadata->>'job', source) = $1 and status = 'SUCCEEDED'
  union all
  select finished_at from tcg.catalogue_job_runs where job = $1 and status = 'COMPLETE'
  union all
  select finished_at from tcg.reference_sync_runs where 'SYNC:' || source = $1 and status = 'COMPLETE'
) s
"""


def failing(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The jobs that alert: no success in the window and failures on at least MIN_FAILED_DAYS days."""
    return [row for row in rows if row["succeeded"] == 0 and row["failed_days"] >= MIN_FAILED_DAYS]


def plain_name(job: str) -> str:
    known = {
        "LIVE_EBAY_MARKET_V1": "Daily eBay sold-price job (Trawl)",
        "EBAY_ASKING_PRICES": "eBay asking-price runs",
        "REFERENCE_PRICES": "Reference prices",
        "CARDMARKET_VALUES": "Cardmarket values for held cards",
        "CARDTRADER_EXPANSION_GUIDES": "CardTrader price guides",
        "LIBRARY_COVERAGE": "Catalogue coverage table (founders)",
        "PSA_CACHE_PURGE": "PSA look-up cache clean-up",
    }
    if job in known:
        return known[job]
    if job.startswith("N8N:"):
        return "n8n workflow " + job[4:]
    if job.startswith("SYNC:"):
        return "Catalogue sync " + job[5:]
    return job


def dedupe_key(job: str) -> str:
    return f"{DEDUPE_PREFIX}{job}"


def _when(value: Any) -> str:
    return value.astimezone(timezone.utc).strftime("%d %b %H:%M UTC") if isinstance(value, datetime) else "never"


async def watch_once(pool: Any, actor: UUID, now: datetime | None = None) -> dict[str, Any]:
    """Opens an Action Required item for every failing job; resolves the ones that recovered."""
    from .action_required import resolve_action_required, upsert_action_required  # noqa: PLC0415
    from .channel_alerts import _admin_owner  # noqa: PLC0415
    from .db import user_connection  # noqa: PLC0415
    now = now or datetime.now(timezone.utc)
    opened, resolved, alerting = [], [], []
    async with user_connection(pool, actor, f"job-watch:{uuid4()}") as connection:
        owner_id = await _admin_owner(connection)
        if owner_id is None:
            return {"opened": [], "resolved": [], "alerting": [], "skipped": "no founder owner"}
        rows = [dict(row) for row in await connection.fetch(JOBS_SQL, now, WINDOW_HOURS)]
        bad = {dedupe_key(row["job"]): row for row in failing(rows)}
        open_keys = {row["dedupe_key"] for row in await connection.fetch(
            "select dedupe_key from tcg.action_required_items where owner_id=$1 and code=$2 and status='OPEN'",
            owner_id, ALERT_CODE)}
        for key, row in bad.items():
            last_success = await connection.fetchval(LAST_SUCCESS_SQL, row["job"])
            name = plain_name(row["job"])
            await upsert_action_required(
                connection, owner_id=owner_id, category="AUTOMATION", code=ALERT_CODE, entity_type="OWNER",
                entity_id=owner_id, dedupe_key=key, severity="HIGH",
                title=f"{name} has failed for {row['failed_days']} days running",
                detail=(f"No successful run in the last {WINDOW_HOURS} hours: {row['failed']} failed runs, the last "
                        f"at {_when(row['last_failed_at'])} ({row['last_error'] or 'no error code'}). "
                        f"Last success: {_when(last_success)}."),
                recommended_action="Check the job's last error and whether it should still run; fix it, or "
                                   "switch it off if it is no longer used. This item closes itself on the next "
                                   "successful run.",
                metadata={"job": row["job"], "failed": row["failed"], "failed_days": row["failed_days"],
                          "last_error": row["last_error"],
                          "last_failed_at": row["last_failed_at"].isoformat() if row["last_failed_at"] else None,
                          "last_success_at": last_success.isoformat() if last_success else None})
            alerting.append(row["job"])
            if key not in open_keys:
                opened.append(key)
        for key in open_keys - set(bad):
            await resolve_action_required(connection, owner_id=owner_id, dedupe_key=key, actor_user_id=actor)
            resolved.append(key)
    for key in opened:
        log.warning("SCHEDULED_JOB_ALERT %s", key)
    return {"opened": opened, "resolved": resolved, "alerting": alerting}


async def run_watch_loop(pool: Any, actor: UUID) -> None:
    """A minute after start (the deploy backfill), then every 30 minutes."""
    await asyncio.sleep(FIRST_CHECK_AFTER_S)
    while True:
        try:
            result = await watch_once(pool, actor)
            log.warning("SCHEDULED_JOB_WATCH alerting=%s opened=%s resolved=%s",
                        len(result.get("alerting", [])), len(result.get("opened", [])), len(result.get("resolved", [])))
        except Exception as exc:  # noqa: BLE001
            log.error("SCHEDULED_JOB_WATCH_FAILED type=%s", type(exc).__name__)
        # 19 Dec 2026: jobs that stopped running at all (job_silence.py, TCG_JOB_SILENCE_WATCH_ENABLED, default off).
        try:
            from . import job_silence  # noqa: PLC0415
            if job_silence.enabled():
                quiet = await job_silence.watch_once(pool, actor)
                log.warning("SILENT_JOB_WATCH alerting=%s opened=%s resolved=%s skipped=%s",
                            len(quiet.get("alerting", [])), len(quiet.get("opened", [])),
                            len(quiet.get("resolved", [])), quiet.get("skipped"))
        except Exception as exc:  # noqa: BLE001
            log.error("SILENT_JOB_WATCH_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(WATCH_EVERY_S)
