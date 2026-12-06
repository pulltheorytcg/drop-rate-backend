"""Founder-only scan scoreboard and the fixed scan test set (package 24-B, 3 Dec 2026).

``GET /api/v1/recognition/scoreboard?from=&to=`` (platform admins) answers, for
the scans made in a period, split by game, raw card or graded slab, and
sleeved or not:

* answered scans (the seller's current answer names a card), how often our
  first suggestion was the card kept, how often the kept card was in the first
  three suggestions, and how often it was not offered at all;
* how often the card number was read with confidence (>= 0.8) or left blank;
* whole-scan time and AI-reading time (p50 / p90) from
  ``provider_evidence.timings_ms`` (``pipeline_before_persist``, ``vision``);
* the phone's photo-check refusals by reason and how many photos were sent
  with "Use anyway", from ``provider_evidence.capture_quality``.

"Sleeved" means the AI reading's notes mention a sleeve, toploader, top loader
or holder. A kept card counts as offered when it matches a suggestion that was
not ruled out, by catalogue id or by the library printing id kept in the
card's profile (``attributes->>'provider_id'``), whatever the answer's outcome
(a library printing picked from the suggestions is recorded as
``CORRECTED_BY_SEARCH``).

Label policy: an answer is counted only when its provenance is in
``recognition_label_policy.TRAINING_ALLOWED_LABEL_SOURCES``. Answers the seller
took from the outside recognition helper are left out entirely, and no figure
about that helper is computed, counted or shown: this module never reads
``provider_evidence.assist`` and never reports how many answers were left out.

``POST /api/v1/recognition/test-set/freeze`` (platform admins, confirm word)
fixes test set ``v1``: the scans whose current answer is a confirmed card under
the same label policy and whose photo is kept privately
(``tcg.recognition_scan_photos``, not deleted). It stores scan ids only
(``tcg.recognition_test_set_runs``, migration 20261204130000). Freezing again
never changes the set. The benchmark route reads it with ``test_set: "v1"``.
Photos stay private: nothing here reads, signs or returns one.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time as day_time, timedelta, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict

from .access_control import require_platform_admin
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .quick_sell import SELLER_CONFIRMATION_OUTCOMES
from .recognition_cardsight import provenance_ready
from .recognition_label_policy import TRAINING_ALLOWED_LABEL_SOURCES, training_label_sql
from .recognition_picks import pick_capture_ready

router = APIRouter(prefix="/api/v1/recognition", tags=["recognition"])

DEFAULT_DAYS = 30
MAX_DAYS = 366
MAX_SCANS = 50_000
NUMBER_CONFIDENT = 0.8
SLEEVED_PATTERN = "sleeve|toploader|top loader|holder"
PHOTO_CHECK_REASONS = ("BLURRY", "GLARE", "TOO_DARK", "TOO_BRIGHT", "TOO_ANGLED")
TEST_SET = "v1"
FREEZE_CONFIRM_WORD = "FREEZE_TEST_SET"


def _number(path: str) -> str:
    """A JSON number at ``path`` as numeric, or NULL when it is missing or not a number."""
    return f"case when jsonb_typeof({path})='number' then ({path})::text::numeric end"


# One row per finished scan in the period. ``sel_rank`` / ``first_rank`` are the
# reference query's (docs/RECOGNITION_PICK_CAPTURE_20261203.md): the kept
# card's best rank among suggestions not ruled out, and the first such rank.
SCOREBOARD_SQL = """
with scans as (
    select
        r.id,r.system_code as game,r.status,
        coalesce(r.ai_observation->>'object_type','')='GRADED_CARD' as slab,
        coalesce((r.ai_observation->'notes')::text ~* '""" + SLEEVED_PATTERN + """',false) as sleeved,
        btrim(coalesce(r.ai_observation->>'card_number','')) as card_number,
        """ + _number("r.ai_observation->'card_number_confidence'") + """ as card_number_confidence,
        """ + _number("r.provider_evidence->'timings_ms'->'pipeline_before_persist'") + """ as whole_scan_ms,
        """ + _number("r.provider_evidence->'timings_ms'->'vision'") + """ as ai_reading_ms,
        r.provider_evidence->'capture_quality' as capture_quality
    from tcg.recognition_runs r
    where r.created_at >= $1 and r.created_at < $2
      and r.status in ('EXACT_CANDIDATE','NEEDS_REVIEW','NO_MATCH','FAILED')
), fb as (
    select distinct on (f.run_id)
        f.run_id,f.outcome,f.selected_catalogue_id,{label_provenance} as label_provenance
    from tcg.recognition_feedback f
    join scans s on s.id=f.run_id
    order by f.run_id,f.created_at desc,f.id desc
), counted as (
    -- The seller's CURRENT answer, and only when the label policy allows it.
    select fb.run_id,fb.outcome,fb.selected_catalogue_id
    from fb
    where {label_filter}
)
select
    s.game,s.slab,s.sleeved,s.status,s.card_number,s.card_number_confidence,
    s.whole_scan_ms,s.ai_reading_ms,s.capture_quality,
    a.outcome,
    a.selected_catalogue_id is not null as answered,
    (select min(c.rank) from tcg.recognition_candidates c
       left join tcg.catalogue_product_profiles pr on pr.catalogue_id=a.selected_catalogue_id
      where c.run_id=s.id and not c.hard_rejected
        and (c.catalogue_id=a.selected_catalogue_id
             or c.provider_id=pr.attributes->>'provider_id')) as sel_rank,
    (select min(c.rank) from tcg.recognition_candidates c
      where c.run_id=s.id and not c.hard_rejected) as first_rank
from scans s
left join counted a on a.run_id=s.id
order by s.id
limit $3
"""


def scoreboard_sql(provenance_ready: bool) -> str:
    """The scoreboard query; with label provenance, only answers the policy lets measure a model."""
    if provenance_ready:
        return (SCOREBOARD_SQL.replace("{label_provenance}", "f.label_provenance")
                .replace("{label_filter}", training_label_sql("fb", run_column="fb.run_id")))
    # Before migration 20261203090000 the outside helper was never called: every answer is ours.
    return SCOREBOARD_SQL.replace("{label_provenance}", "null::text").replace("{label_filter}", "true")


def percentile(values: list[float], fraction: float) -> float | None:
    """Linear-interpolation percentile (PostgreSQL's percentile_cont), or None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower), 1)


def _timing(values: list[float]) -> dict[str, Any]:
    return {"scans_timed": len(values), "p50_ms": percentile(values, 0.5), "p90_ms": percentile(values, 0.9)}


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


class _Tally:
    def __init__(self) -> None:
        self.scans = self.failed = self.answered = self.none_of_these = 0
        self.first_right = self.top_three = self.not_offered = 0
        self.number_confident = self.number_blank = 0
        self.whole: list[float] = []
        self.reading: list[float] = []
        self.checks_recorded = self.with_refusal = self.used_anyway = 0
        self.capture_paths: dict[str, int] = {}
        self.number_px: list[float] = []
        self.refusals = {reason: 0 for reason in PHOTO_CHECK_REASONS}

    def add(self, row: Any) -> None:
        self.scans += 1
        self.failed += row["status"] == "FAILED"
        if row["answered"]:
            self.answered += 1
            sel, first = row["sel_rank"], row["first_rank"]
            if sel is None:
                self.not_offered += 1
            else:
                self.first_right += sel == first
                self.top_three += sel <= first + 2
        elif row["outcome"] == "REJECTED_ALL":
            self.none_of_these += 1
        if not row["card_number"]:
            self.number_blank += 1
        elif row["card_number_confidence"] is not None and float(row["card_number_confidence"]) >= NUMBER_CONFIDENT:
            self.number_confident += 1
        if row["whole_scan_ms"] is not None:
            self.whole.append(float(row["whole_scan_ms"]))
        if row["ai_reading_ms"] is not None:
            self.reading.append(float(row["ai_reading_ms"]))
        quality = row["capture_quality"]
        if isinstance(quality, str):
            try:
                quality = json.loads(quality)
            except ValueError:
                quality = None
        if isinstance(quality, dict):
            self.checks_recorded += 1
            refusals = quality.get("refusals") if isinstance(quality.get("refusals"), dict) else {}
            refused = False
            for reason in PHOTO_CHECK_REASONS:
                count = refusals.get(reason)
                if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                    self.refusals[reason] += count
                    refused = True
            self.with_refusal += refused
            self.used_anyway += quality.get("used_anyway") is True
            path = quality.get("capture_path")
            if path in ("VIDEO_FRAME", "STILL"):
                self.capture_paths[path] = self.capture_paths.get(path, 0) + 1
            px = quality.get("number_px")
            if isinstance(px, int) and not isinstance(px, bool) and px > 0:
                self.number_px.append(float(px))

    def report(self) -> dict[str, Any]:
        return {
            "scans": self.scans,
            "scans_failed": self.failed,
            "answered": self.answered,
            "first_suggestion_was_kept": self.first_right,
            "kept_in_first_three": self.top_three,
            "kept_not_offered": self.not_offered,
            "first_suggestion_rate": _rate(self.first_right, self.answered),
            "first_three_rate": _rate(self.top_three, self.answered),
            "not_offered_rate": _rate(self.not_offered, self.answered),
            "none_of_these": self.none_of_these,
            "card_number_confident": self.number_confident,
            "card_number_blank": self.number_blank,
            "whole_scan": _timing(self.whole),
            "ai_reading": _timing(self.reading),
            "photo_checks": {
                "scans_with_a_record": self.checks_recorded,
                "refusals_by_reason": dict(self.refusals),
                "scans_with_a_refusal": self.with_refusal,
                "used_anyway": self.used_anyway,
                "capture_path": dict(self.capture_paths),
                "collector_number_px": {"scans": len(self.number_px), "p10": percentile(self.number_px, 0.1),
                                        "p50": percentile(self.number_px, 0.5)},
            },
        }


def build_scoreboard(rows: list[Any]) -> dict[str, Any]:
    """Group the per-scan rows by game, raw/slab and sleeved-or-not."""
    groups: dict[tuple[str, bool, bool], _Tally] = {}
    total = _Tally()
    for row in rows:
        key = (row["game"] or "UNKNOWN", bool(row["slab"]), bool(row["sleeved"]))
        groups.setdefault(key, _Tally()).add(row)
        total.add(row)
    return {
        "groups": [{"game": game, "kind": "slab" if slab else "raw", "sleeved": sleeved, **tally.report()}
                   for (game, slab, sleeved), tally in sorted(groups.items())],
        "total": total.report(),
    }


async def scoreboard_rows(connection, start: datetime, end: datetime) -> list[Any]:
    """The per-scan rows for a period (for the route and the SQL-equivalence test)."""
    ready = await provenance_ready(connection)
    rows = list(await connection.fetch(scoreboard_sql(ready), start, end, MAX_SCANS + 1))
    if len(rows) > MAX_SCANS:
        raise HTTPException(status_code=422, detail=f"More than {MAX_SCANS} scans in this period; choose a shorter one.")
    return rows


def _moment(value: str | None, *, end: bool) -> datetime | None:
    """An ISO date or date-time. A bare ``to`` date includes that whole day."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    try:
        if len(text) <= 10:
            day = date.fromisoformat(text)
            return datetime.combine(day + timedelta(days=1 if end else 0), day_time(), tzinfo=timezone.utc)
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Use dates like 2026-12-03 (or an ISO date-time).") from exc
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def period(start: str | None, end: str | None, *, now: datetime | None = None) -> tuple[datetime, datetime]:
    finish = _moment(end, end=True) or (now or datetime.now(timezone.utc))
    begin = _moment(start, end=False) or finish - timedelta(days=DEFAULT_DAYS)
    if begin >= finish:
        raise HTTPException(status_code=422, detail="'from' must be before 'to'.")
    if finish - begin > timedelta(days=MAX_DAYS):
        raise HTTPException(status_code=422, detail=f"Choose a period of at most {MAX_DAYS} days.")
    return begin, finish


@router.get("/scoreboard")
async def recognition_scoreboard(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    start: Annotated[str | None, Query(alias="from", max_length=40)] = None,
    end: Annotated[str | None, Query(alias="to", max_length=40)] = None,
) -> dict[str, Any]:
    begin, finish = period(start, end)
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        ready = await provenance_ready(connection)
        rows = await scoreboard_rows(connection, begin, finish)
    return jsonable_encoder({
        "from": begin,
        "to": finish,
        "label_sources_counted": sorted(TRAINING_ALLOWED_LABEL_SOURCES),
        "label_provenance_recorded": ready,
        "sleeved_means": "the AI reading's notes mention a sleeve, toploader, top loader or holder",
        "card_number_confident_at": NUMBER_CONFIDENT,
        **build_scoreboard(rows),
        "note": ("Scans this account can see, by the time the scan was made. An answer is counted only when "
                 "it came from our own search, our own suggestions or our own stock photo; answers taken "
                 "from the outside recognition helper are left out and nothing about that helper is measured, "
                 "so the answered scans are not a random sample while it is switched on. Timings and photo "
                 "checks cover every finished scan."),
    })


# ---------------------------------------------------------------- fixed test set
class FreezeTestSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: Literal["FREEZE_TEST_SET"]
    test_set: Literal["v1"] = "v1"


TEST_SET_COUNT_SQL = """
select coalesce(r.system_code,'UNKNOWN') as game,count(*) as scans,min(t.frozen_at) as frozen_at
from tcg.recognition_test_set_runs t
join tcg.recognition_runs r on r.id=t.run_id
where t.test_set=$1
group by 1
order by 1
"""

# The seller's current answer is a confirmed card under the label policy, and
# the scan's own photo is still kept privately. Ids only are stored.
FREEZE_SQL = """
with latest as (
    select distinct on (f.run_id) f.run_id,f.outcome,f.selected_catalogue_id{label_column}
    from tcg.recognition_feedback f
    order by f.run_id,f.created_at desc,f.id desc
)
insert into tcg.recognition_test_set_runs(test_set,run_id,frozen_by_user_id)
select $1,r.id,$2
from latest l
join tcg.recognition_runs r on r.id=l.run_id
join tcg.recognition_scan_photos kept
  on kept.run_id=r.id
 and kept.owner_id=r.owner_id
 and kept.sha256=r.source_image_sha256
 and kept.deleted_at is null
where l.outcome=any($3::text[])
  and l.selected_catalogue_id is not null
  -- A scan whose recognition failed (answered only by search) is never test truth.
  and r.status<>'FAILED'
  and {label_filter}
on conflict (test_set,run_id) do nothing
"""


def freeze_sql(provenance_ready: bool) -> str:
    if provenance_ready:
        return (FREEZE_SQL.replace("{label_column}", ",f.label_provenance")
                .replace("{label_filter}", training_label_sql("l", run_column="r.id")))
    return FREEZE_SQL.replace("{label_column}", "").replace("{label_filter}", "true")


def _test_set_summary(test_set: str, rows: list[Any]) -> dict[str, Any]:
    per_game = {row["game"]: int(row["scans"]) for row in rows}
    frozen_at = min((row["frozen_at"] for row in rows), default=None)
    return {"test_set": test_set, "scans": sum(per_game.values()), "per_game": per_game, "frozen_at": frozen_at}


async def freeze_test_set(connection, user_id: Any, test_set: str = TEST_SET) -> dict[str, Any]:
    """Fix the named test set once. A second call returns the same set unchanged."""
    if not await pick_capture_ready(connection):
        raise HTTPException(status_code=409, detail="The test set table is not in the database yet "
                                                    "(migration 20261204130000).")
    async with connection.transaction():
        await connection.execute("select pg_advisory_xact_lock(hashtextextended($1,0))",
                                 f"recognition-test-set:{test_set}")
        existing = list(await connection.fetch(TEST_SET_COUNT_SQL, test_set))
        if existing:
            return {**_test_set_summary(test_set, existing), "already_frozen": True}
        await connection.execute(freeze_sql(await provenance_ready(connection)), test_set, user_id,
                                 sorted(SELLER_CONFIRMATION_OUTCOMES))
        frozen = list(await connection.fetch(TEST_SET_COUNT_SQL, test_set))
        if not frozen:
            raise HTTPException(status_code=409, detail="No confirmed scans with a kept photo yet; "
                                                        "nothing was frozen.")
        return {**_test_set_summary(test_set, frozen), "already_frozen": False}


@router.post("/test-set/freeze")
async def recognition_test_set_freeze(
    payload: FreezeTestSet,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        return jsonable_encoder(await freeze_test_set(connection, user.user_id, payload.test_set))


@router.get("/test-set/{test_set}")
async def recognition_test_set(
    test_set: Literal["v1"],
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict[str, Any]:
    """How many scans the fixed test set holds, per game. Ids and photos are not returned."""
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        if not await pick_capture_ready(connection):
            raise HTTPException(status_code=409, detail="The test set table is not in the database yet "
                                                        "(migration 20261204130000).")
        rows = list(await connection.fetch(TEST_SET_COUNT_SQL, test_set))
    return jsonable_encoder({**_test_set_summary(test_set, rows), "frozen": bool(rows)})
