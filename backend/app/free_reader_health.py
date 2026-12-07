"""Free-reader health for founders: today and the last 7 days, read only (7 Dec 2026).

The free card-number reader (free_number_reader.py) runs in shadow beside the paid reader and records
its result on each scan in ``provider_evidence.free_reader_shadow``: ``would_accept`` (it would have
answered on its own), ``silence_cause`` (why not), ``agrees_with_paid`` and ``error``. A seller's Right
or Wrong tap is in ``provider_evidence.score_tap.tap``, and a paid reader call leaves
``provider_evidence.vision_telemetry``.

What a tap can say about the free reader: the tap judges the answer the seller saw, which today is
the paid reader's. So a free answer counts as right or wrong by tap only when it agrees with the paid
reader; a free answer that disagrees, or has no tap, is "not judged".

Every account (7 Dec 2026): the counts come from tcg.free_reader_health_counts (migration
20261207150000), a platform-admin function that sees every account's scans. Read as the founder's own
connection, row-level security showed only the founder's own accounts, so the card said "Today: 0 scans"
after 33 scans on the test seller account. Until that migration is applied the card falls back to the old
read and says it covers the founder's own accounts only. Live answers come from free_reader_live.

Windows use the UK day (Europe/London): today, and the last 7 days including today. Read only: one
SELECT on tcg.recognition_runs; nothing is written.

Founder only: GET /api/v1/founder/recognition/free-reader-health
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

UK = ZoneInfo("Europe/London")
HEALTH_SQL = """
with runs as (
  select r.provider_evidence as e
  from tcg.recognition_runs r
  where r.created_at >= $1 and r.created_at < $2
)
select
  count(*) as scans,
  count(*) filter (where e ? 'free_reader_shadow') as shadow_ran,
  count(*) filter (where (e->'free_reader_shadow'->>'would_accept') = 'true') as free_answered,
  count(*) filter (where e ? 'free_reader_shadow' and (e->'free_reader_shadow'->>'would_accept') is distinct from 'true'
                   and nullif(e->'free_reader_shadow'->>'error','') is null) as free_silent,
  count(*) filter (where nullif(e->'free_reader_shadow'->>'error','') is not null) as free_errors,
  count(*) filter (where (e->'free_reader_shadow'->>'would_accept') = 'true'
                   and (e->'free_reader_shadow'->>'agrees_with_paid') = 'true') as free_agrees_with_paid,
  count(*) filter (where (e->'free_reader_shadow'->>'would_accept') = 'true'
                   and (e->'free_reader_shadow'->>'agrees_with_paid') = 'true'
                   and e->'score_tap'->>'tap' = 'RIGHT') as free_right_by_tap,
  count(*) filter (where (e->'free_reader_shadow'->>'would_accept') = 'true'
                   and (e->'free_reader_shadow'->>'agrees_with_paid') = 'true'
                   and e->'score_tap'->>'tap' = 'WRONG') as free_wrong_by_tap,
  count(*) filter (where e ? 'score_tap') as tapped,
  count(*) filter (where e->'score_tap'->>'tap' = 'RIGHT') as tapped_right,
  count(*) filter (where e->'score_tap'->>'tap' = 'WRONG') as tapped_wrong,
  count(*) filter (where e ? 'vision_telemetry') as paid_called,
  count(*) filter (where e ? 'vision_telemetry'
                   and (e->'free_reader_shadow'->>'would_accept') is distinct from 'true') as paid_fallback,
  coalesce((select jsonb_object_agg(cause, n) from (
      select e2->'free_reader_shadow'->>'silence_cause' as cause, count(*) as n
      from (select e as e2 from runs) s
      where e2 ? 'free_reader_shadow' and (e2->'free_reader_shadow'->>'would_accept') is distinct from 'true'
        and nullif(e2->'free_reader_shadow'->>'silence_cause','') is not null
      group by 1) c), '{}'::jsonb) as silence_causes
from runs
"""
COUNTS_SQL = "select * from tcg.free_reader_health_counts($1, $2)"
COUNTS = ("scans", "shadow_ran", "free_answered", "free_silent", "free_errors", "free_agrees_with_paid",
          "free_right_by_tap", "free_wrong_by_tap", "tapped", "tapped_right", "tapped_wrong", "paid_called",
          "paid_fallback")
LIVE_NOTE = ("The free reader runs in shadow only: no scan records a live free answer yet, so this is not "
             "counted.")


def windows(now: datetime) -> dict[str, tuple[datetime, datetime]]:
    """Today and the last 7 days (today included), on the UK calendar, as UTC instants."""
    local = now.astimezone(UK)
    start_today = datetime(local.year, local.month, local.day, tzinfo=UK)
    start_week = start_today - timedelta(days=6)
    end = now.astimezone(timezone.utc)
    return {"today": (start_today.astimezone(timezone.utc), end),
            "last_7_days": (start_week.astimezone(timezone.utc), end)}


def summary(row: Any, start: datetime, end: datetime) -> dict[str, Any]:
    out = {key: int(row[key] or 0) for key in COUNTS}
    judged = out["free_right_by_tap"] + out["free_wrong_by_tap"]
    live = row["live_answered"] if "live_answered" in row.keys() else None
    out.update(
        from_utc=start.isoformat(), to_utc=end.isoformat(),
        live_answered=int(live) if live is not None else None,
        live_note=LIVE_NOTE if live is None else "Scans where the free answer was shown first.",
        free_not_judged=out["free_answered"] - judged,
        free_right_rate=round(out["free_right_by_tap"] / judged, 3) if judged else None,
        silence_causes=dict(row["silence_causes"] or {}),
    )
    return out


async def counts(connection: Any, start: datetime, end: datetime) -> Any:
    """Every account's counts, or None when the function is not there yet (then the caller falls back)."""
    import asyncpg  # noqa: PLC0415
    try:
        async with connection.transaction():         # a savepoint: a missing function leaves the read usable
            return await connection.fetchrow(COUNTS_SQL, start, end)
    except asyncpg.UndefinedFunctionError:
        return None


router = APIRouter(prefix="/api/v1/founder/recognition", tags=["recognition"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/free-reader-health")
async def free_reader_health(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read only: today's and the last 7 days' free-reader results on the UK calendar."""
    now = datetime.now(timezone.utc)
    request_id = getattr(request.state, "request_id", None) or f"free-reader-health:{uuid4()}"
    out: dict[str, Any] = {}
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        scope = "ALL_ACCOUNTS"
        for name, (start, end) in windows(now).items():
            row = await counts(connection, start, end)
            if row is None:                          # migration 20261207150000 not applied yet
                scope = "FOUNDER_ACCOUNTS_ONLY"
                row = await connection.fetchrow(HEALTH_SQL, start, end)
            out[name] = summary(row, start, end)
    return {"mode": "READ_ONLY", "timezone": "Europe/London", "scope": scope, **out,
            "note": "A free answer is right or wrong by tap only when it agrees with the paid reader (the tap "
                    "judges the answer shown, which is the paid one); others are not judged."}
