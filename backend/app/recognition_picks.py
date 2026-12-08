"""Scan answers kept from the moment the seller chooses (package 24-B, 3 Dec 2026).

Until now a scan's answer was written only when "Add to collection" was
pressed, so a session in which the seller picked cards but never added them
left nothing behind. The scanner now sends the answer when the card is picked
(``POST /api/v1/recognition/runs/{id}/feedback``, unchanged route; the same
answer twice is one row). This module holds what follows from that:

* ``GET  /api/v1/recognition/waiting`` - the seller's own scans whose current
  answer names a card and that have no inventory item yet ("N cards waiting to
  be added"). The list is read from the database every time, never from the
  browser. Nothing here adds anything: the seller still presses Add, which
  calls the existing intake route.
* ``POST /api/v1/recognition/runs/{id}/discard`` - the seller does not want to
  add that scan. The answer is kept exactly as it was (it is still what the
  card was); the scan only stops being listed.
* a graded-slab scan gets its own ``tcg.recognition_runs`` row (label reading
  in ``ai_observation``, ``object_type`` ``GRADED_CARD``) and the label
  suggestions shown for it are stored as its candidates, so a slab's answer can
  be recorded and measured like a raw card's. It stays "review required":
  status ``NEEDS_REVIEW``, never an exact match, never trusted picture
  training (the feedback route skips learning for slab scans).

Operational reader of scan labels (a seller's own answers), not a training or
evaluation export: see tests/test_cardsight_label_policy.py.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import time
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .ownership import current_owner as _owner
from .recognition_capture_quality import CLIENT_TIMING_SQL, ClientTiming

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/recognition", tags=["recognition"])

WAITING_DAYS = 30          # the same 30 days an unconfirmed scan photo is kept
WAITING_LIMIT = 200
SLAB_OBJECT_TYPE = "GRADED_CARD"
SLAB_SCAN_KIND = "SLAB"
SLAB_REVIEW_REASON = "Graded slab: confirm the label, certificate and exact printing before adding."
SLAB_CANDIDATE_LIMIT = 80
DISCARD_NOT_READY = "Discard is not available yet. Please try again shortly."

# ---------------------------------------------------------------- capability
PICK_CAPTURE_CHECK_SECONDS = 600.0
PICK_CAPTURE_RETRY_SECONDS = 60.0
_capability: dict[str, Any] = {"value": None, "checked_at": 0.0}
_monotonic = time.monotonic

PICK_CAPTURE_SQL = """
select exists(
    select 1 from information_schema.columns
    where table_schema='tcg' and table_name='recognition_runs'
      and column_name='intake_dismissed_at'
) and to_regclass('tcg.recognition_test_set_runs') is not null
"""


async def pick_capture_ready(connection) -> bool:
    """Whether migration 20261204130000 is applied (cached; fails closed).

    Runs in a savepoint so a refused read cannot abort the caller.
    """
    now = _monotonic()
    cached = _capability["value"]
    ttl = PICK_CAPTURE_CHECK_SECONDS if cached else PICK_CAPTURE_RETRY_SECONDS
    if cached is not None and now - _capability["checked_at"] < ttl:
        return bool(cached)
    try:
        async with connection.transaction():
            value = bool(await connection.fetchval(PICK_CAPTURE_SQL))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed
        log.warning("RECOGNITION_PICK_CAPTURE_CHECK_FAILED type=%s", type(exc).__name__)
        value = False
    _capability.update(value=value, checked_at=now)
    return value


def reset_pick_capture_capability(value: bool | None = None) -> None:
    """Tests only."""
    _capability.update(value=value, checked_at=_monotonic() if value is not None else 0.0)


# ---------------------------------------------------------------- waiting list
# An inventory item made from a scan names the scan: the seller intake stores
# the run id in source_record, the founder intake in its notes.
NO_INVENTORY_ITEM = """not exists (
        select 1 from tcg.inventory_items i
        where i.owner_id=r.owner_id
          and (i.source_record->>'recognition_run_id'=r.id::text
               or i.notes like 'Recognition run '||r.id::text||' %')
    )"""

WAITING_SQL = """
with latest as (
    select distinct on (f.run_id)
        f.run_id,f.id as feedback_id,f.outcome,f.selected_catalogue_id,f.created_at as picked_at
    from tcg.recognition_feedback f
    where f.owner_id=$1
      and f.created_at >= now() - make_interval(days => $2)
    order by f.run_id,f.created_at desc,f.id desc
)
select
    r.id as run_id,r.created_at as scanned_at,
    l.feedback_id,l.outcome,l.picked_at,
    p.id as catalogue_id,p.game,p.name,p.set_name,p.card_number,p.variant,p.rarity,p.language
from latest l
join tcg.recognition_runs r on r.id=l.run_id and r.owner_id=$1
join tcg.catalogue_products p on p.id=l.selected_catalogue_id
where l.selected_catalogue_id is not null
  and r.status in ('EXACT_CANDIDATE','NEEDS_REVIEW','NO_MATCH')
  and coalesce(r.ai_observation->>'object_type','CARD')<>'GRADED_CARD'
  and p.product_type='CARD'
  and {not_dismissed}
  and {no_inventory_item}
order by l.picked_at desc,r.id
limit $3
"""


def waiting_sql(ready: bool) -> str:
    """The waiting-list query. Before the migration nothing can have been discarded."""
    return (WAITING_SQL.replace("{not_dismissed}", "r.intake_dismissed_at is null" if ready else "true")
            .replace("{no_inventory_item}", NO_INVENTORY_ITEM))


def _waiting_item(row: Any) -> dict[str, Any]:
    return {
        "run_id": str(row["run_id"]),
        "feedback_id": str(row["feedback_id"]),
        "outcome": row["outcome"],
        "scanned_at": row["scanned_at"],
        "picked_at": row["picked_at"],
        "catalogue": {
            "id": str(row["catalogue_id"]), "game": row["game"], "name": row["name"],
            "set_name": row["set_name"], "card_number": row["card_number"], "variant": row["variant"],
            "rarity": row["rarity"], "language": row["language"],
        },
    }


async def waiting_scans(connection, owner_id: Any) -> dict[str, Any]:
    ready = await pick_capture_ready(connection)
    rows = await connection.fetch(waiting_sql(ready), owner_id, WAITING_DAYS, WAITING_LIMIT)
    items = [_waiting_item(row) for row in rows]
    return {"count": len(items), "items": items, "can_discard": ready,
            "note": "Picked in the scanner but not added yet. Nothing is added until you press Add."}


@router.get("/waiting")
async def recognition_waiting(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """The caller's own picked-but-not-added card scans, newest pick first. Read-only."""

    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        owner = await _owner(connection)
        return jsonable_encoder(await waiting_scans(connection, owner["id"]))


DISCARD_STATE_SQL = """
select
    r.id,r.intake_dismissed_at,
    (select f.selected_catalogue_id from tcg.recognition_feedback f
      where f.run_id=r.id and f.owner_id=r.owner_id
      order by f.created_at desc,f.id desc limit 1) as selected_catalogue_id,
    not {no_inventory_item} as in_collection
from tcg.recognition_runs r
where r.id=$1 and r.owner_id=$2
for update of r
""".replace("{no_inventory_item}", NO_INVENTORY_ITEM)

DISCARD_SQL = """
update tcg.recognition_runs
set intake_dismissed_at=clock_timestamp(),updated_at=clock_timestamp(),version=version+1
where id=$1 and owner_id=$2 and intake_dismissed_at is null
"""


async def discard_waiting_scan(connection, owner_id: Any, run_id: UUID) -> dict[str, Any]:
    """Stop listing one of the owner's own picked scans. The pick itself is never changed."""

    if not await pick_capture_ready(connection):
        raise HTTPException(status_code=409, detail=DISCARD_NOT_READY)
    async with connection.transaction():
        run = await connection.fetchrow(DISCARD_STATE_SQL, run_id, owner_id)
        # Another seller's scan is indistinguishable from one that does not exist.
        if run is None:
            raise HTTPException(status_code=404, detail="Recognition run not found")
        if run["in_collection"]:
            raise HTTPException(status_code=409, detail="This scan is already in your collection.")
        if run["selected_catalogue_id"] is None:
            raise HTTPException(status_code=409, detail="This scan has no saved choice to discard.")
        if run["intake_dismissed_at"] is not None:
            return {"run_id": str(run_id), "discarded": True, "replayed": True}
        await connection.execute(DISCARD_SQL, run_id, owner_id)
    return {"run_id": str(run_id), "discarded": True, "replayed": False}


@router.post("/runs/{run_id}/discard")
async def recognition_discard(
    run_id: UUID,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        owner = await _owner(connection)
        return jsonable_encoder(await discard_waiting_scan(connection, owner["id"], run_id))


# ---------------------------------------------------------------- score taps
class ScoreTap(BaseModel):
    """The seller's one-tap score of our first suggestion (phone test 6 Dec 2026)."""

    model_config = ConfigDict(extra="forbid")

    tap: Literal["RIGHT", "WRONG"]


# Kept on the scan beside its answer, never instead of it: the answer is still the
# seller's pick. Merged like client_ms, so later evidence writes keep it; the last tap wins.
SCORE_TAP_SQL = """
update tcg.recognition_runs
set provider_evidence=coalesce(provider_evidence,'{}'::jsonb)
    || jsonb_build_object('score_tap', jsonb_build_object(
         'tap',$1::text,'at',to_char(clock_timestamp() at time zone 'utc','YYYY-MM-DD"T"HH24:MI:SS"Z"')))
where id=$2 and owner_id=$3
returning id
"""


@router.post("/runs/{run_id}/score", status_code=202)
async def recognition_score_tap(
    run_id: UUID,
    payload: ScoreTap,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Keep "Right" / "Wrong" for this owner's scan, so a test session can be counted."""
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        owner = await _owner(connection)
        kept = await connection.fetchval(SCORE_TAP_SQL, payload.tap, run_id, owner["id"])
    if kept is None:
        raise HTTPException(status_code=404, detail="Scan not found")
    log.warning("SCAN_SCORE_TAP run=%s tap=%s", run_id, payload.tap)
    return {"kept": True, "tap": payload.tap}


class VersionChoice(BaseModel):
    """The "Which version?" row on a scan (test 6 Dec 2026): how many versions it showed, and which
    one the seller tapped (1-based, in the order shown) with its label. Shown alone, then with the pick."""

    model_config = ConfigDict(extra="forbid")

    shown: int = Field(ge=2, le=4)
    picked: int | None = Field(default=None, ge=1, le=4)
    label: str | None = Field(default=None, max_length=60)


# Kept beside score_tap; merged, the last write wins (shown first, then shown with the pick).
VERSION_CHOICE_SQL = """
update tcg.recognition_runs
set provider_evidence=coalesce(provider_evidence,'{}'::jsonb)
    || jsonb_build_object('version_choice', $1::jsonb)
where id=$2 and owner_id=$3
returning id
"""


@router.post("/runs/{run_id}/version-choice", status_code=202)
async def recognition_version_choice(
    run_id: UUID,
    payload: VersionChoice,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Keep that "Which version?" was shown on this owner's scan, and what was picked."""
    if payload.picked is not None and payload.picked > payload.shown:
        raise HTTPException(status_code=422, detail="The pick must be one of the versions shown")
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        owner = await _owner(connection)
        kept = await connection.fetchval(VERSION_CHOICE_SQL, json.dumps(payload.model_dump(mode="json")),
                                         run_id, owner["id"])
    if kept is None:
        raise HTTPException(status_code=404, detail="Scan not found")
    log.warning("SCAN_VERSION_CHOICE run=%s shown=%d picked=%s", run_id, payload.shown, payload.picked)
    return {"kept": True}


@router.post("/runs/{run_id}/client-timing", status_code=202)
async def recognition_client_timing(
    run_id: UUID,
    payload: ClientTiming,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Keep the phone's own stage timings with this owner's run (capture_quality.client_ms)."""
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        owner = await _owner(connection)
        timing = payload.model_dump(mode="json")
        if timing.get("pre_read") is None:
            timing.pop("pre_read", None)
        if timing.get("pre_read_stats") is None:
            timing.pop("pre_read_stats", None)          # only founder scans with a green guide carry one
        if timing.get("early") is None:
            timing.pop("early", None)                   # only early-sheet scans (founder and test accounts)
        for key in ("settings", "settings_status"):
            if timing.get(key) is None:
                timing.pop(key, None)                   # older scanners send neither (8 Dec 2026)
        kept = await connection.fetchval(CLIENT_TIMING_SQL, json.dumps(timing), run_id, owner["id"])
    if kept is None:
        raise HTTPException(status_code=404, detail="Scan not found")
    if payload.pre_read is not None:
        # Plan 25 (6 Dec 2026): one line per live pre-read lock, so a phone test shows whether a
        # 2-read exact lock was ever wrong (compare the number with the run's saved answer).
        lock = payload.pre_read
        log.warning("LIVE_PRE_READ_LOCK run=%s number=%s agree=%d exact=%s frames=%d lock_ms=%d",
                    run_id, lock.number, lock.agree, lock.exact, lock.frames, lock.lock_ms)
    return {"kept": True}


class EarlyTap(BaseModel):
    """The early sheet (8 Dec 2026): a tap, recorded against whose card was on screen when it was made."""

    model_config = ConfigDict(extra="forbid", strict=True)

    shown_by: Literal["free", "paid"]
    action: Literal["add", "version", "right", "wrong", "not_this_card", "another_possibility_add", "not_here"]
    before_paid: bool


EARLY_TAP_SQL = """
update tcg.recognition_runs
set provider_evidence=coalesce(provider_evidence,'{}'::jsonb)
    || jsonb_build_object('free_first_early_taps',
         coalesce(provider_evidence->'free_first_early_taps','[]'::jsonb) || jsonb_build_array($1::jsonb))
where id=$2 and owner_id=$3 and jsonb_array_length(coalesce(provider_evidence->'free_first_early_taps','[]'::jsonb)) < 20
returning id
"""


@router.post("/runs/{run_id}/early-tap", status_code=202)
async def recognition_early_tap(
    run_id: UUID,
    payload: EarlyTap,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Keep a tap made on an early-sheet scan with this owner's run (at most 20 per scan)."""
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        owner = await _owner(connection)
        kept = await connection.fetchval(EARLY_TAP_SQL, json.dumps(payload.model_dump(mode="json")), run_id, owner["id"])
    return {"kept": kept is not None}


@router.get("/early-versions")
async def recognition_early_versions(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    number: str = Query(min_length=2, max_length=40),
) -> dict:
    """"Mine isn't here" on the early sheet (Fable, 8 Dec 2026): every printing we hold for this card number, catalogue
    and library, each with its printing label. Shared card data only; founder and test accounts (the early sheet's
    own rule)."""
    from . import free_first  # noqa: PLC0415
    from .live_pre_read import pre_read_allowed  # noqa: PLC0415
    from .settings import get_settings  # noqa: PLC0415
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        if not await pre_read_allowed(connection, get_settings()):
            raise HTTPException(403, "Only founder and test accounts see the early sheet")
        items = await free_first.all_versions(connection, number)
    return {"number": number, "items": items}


# ---------------------------------------------------------------- slab scans
def photo_identity(image_data_url: str) -> tuple[str, str, int]:
    """(sha256, mime type, size) of a photo data URL. Raises ValueError when unreadable."""
    header, _, encoded = str(image_data_url).partition(",")
    mime_type = header[5:].split(";", 1)[0].strip().casefold() if header.startswith("data:") else ""
    if mime_type not in {"image/jpeg", "image/png", "image/webp"} or ";base64" not in header:
        raise ValueError("unsupported photo")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("unreadable photo") from exc
    if not 1 <= len(data) <= 20_000_000:
        raise ValueError("photo size out of range")
    return hashlib.sha256(data).hexdigest(), mime_type, len(data)


def slab_observation(result: dict[str, Any]) -> dict[str, Any]:
    """What the slab's label said, in the shape scans are measured in.

    ``card_number`` / ``card_number_confidence`` sit where a raw card's are, so
    the scoreboard reads both the same way. The whole label reading is kept
    under ``label``. Not a certificate verification.
    """
    label = dict(result.get("observation") or {})
    confidence = label.get("confidence")
    return {
        "object_type": SLAB_OBJECT_TYPE,
        "object_type_confidence": 1.0,
        "scan_kind": SLAB_SCAN_KIND,
        "card_number": str(label.get("card_number") or ""),
        "card_number_confidence": float(confidence) if isinstance(confidence, (int, float)) else 0.0,
        "name_guess": str(label.get("card_name") or ""),
        "set_name_guess": str(label.get("set_name") or ""),
        "language": str(label.get("language") or ""),
        "notes": [],
        "label": label,
        "certificate_verified": bool((result.get("provider_result") or {}).get("verified"))
        and not result.get("conflicts"),
    }


SLAB_RUN_SQL = """
insert into tcg.recognition_runs(
    owner_id,idempotency_key,source_image_sha256,source_mime_type,source_size_bytes,
    status,decision,ai_provider,ai_model,ai_observation,provider_evidence,
    decision_reasons,risk_flags,completed_at,created_by_user_id
) values(
    $1,$2,$3,$4,$5,'NEEDS_REVIEW','NEEDS_REVIEW','OpenAI',$6,$7::jsonb,$8::jsonb,
    $9::jsonb,$10::jsonb,clock_timestamp(),$11
)
returning id
"""


async def record_slab_run(connection, *, owner_id: Any, user_id: Any, request_id: str, image_data_url: str,
                          result: dict[str, Any], model: str, timings_ms: dict[str, float]) -> Any:
    """One scan row for a graded-slab reading. Always review-required."""
    sha256, mime_type, size_bytes = photo_identity(image_data_url)
    evidence = {"scan_kind": SLAB_SCAN_KIND,
                "timings_ms": {key: round(float(value), 2) for key, value in timings_ms.items()}}
    return await connection.fetchval(
        SLAB_RUN_SQL, owner_id, f"slab:{request_id}:{sha256}", sha256, mime_type, size_bytes, model,
        json.dumps(slab_observation(result)), json.dumps(evidence),
        json.dumps([SLAB_REVIEW_REASON]), json.dumps(["SLAB_REVIEW_REQUIRED"]), user_id)


async def record_slab_run_safely(pool: Any, user_id: Any, request_id: str, **values: Any) -> str | None:
    """Record the slab scan as the seller. A failure never fails the slab reading."""
    try:
        async with user_connection(pool, user_id, request_id) as connection:
            owner = await _owner(connection)
            run_id = await record_slab_run(connection, owner_id=owner["id"], user_id=user_id,
                                           request_id=request_id, **values)
            return str(run_id) if run_id else None
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - measuring must never break a scan
        log.warning("SLAB_SCAN_NOT_RECORDED code=%s", type(exc).__name__)
        return None


SLAB_RUN_FOR_CANDIDATES_SQL = """
select r.id,r.system_code,
       exists(select 1 from tcg.recognition_candidates c where c.run_id=r.id) as has_candidates
from tcg.recognition_runs r
where r.id=$1 and r.owner_id=$2
  and r.ai_observation->>'scan_kind'='SLAB'
for update of r
"""

SLAB_CANDIDATE_SQL = """
insert into tcg.recognition_candidates(
    run_id,candidate_key,source_kind,system_code,catalogue_id,
    provider,provider_id,provider_language,rank,score,hard_rejected,
    rejection_reasons,signals,candidate_snapshot
) values($1,$2,$3,$4,$5,$6,$7,$8,$9,0,false,'[]'::jsonb,$10::jsonb,$11::jsonb)
"""


async def store_slab_candidates(connection, *, owner_id: Any, run_id: UUID, rows: list[dict[str, Any]]) -> int:
    """Keep the label suggestions shown for a slab scan as that scan's candidates.

    Written once (the first suggestions shown), in the order shown. A scan has
    one game: rows of another game than the first are left out, keeping their
    place in the order. Returns how many were stored.
    """
    async with connection.transaction():
        run = await connection.fetchrow(SLAB_RUN_FOR_CANDIDATES_SQL, run_id, owner_id)
        if run is None or run["has_candidates"]:
            return 0
        system_code = run["system_code"] or next(
            (row.get("system_code") for row in rows if row.get("system_code")), None)
        if not system_code:
            return 0
        if run["system_code"] is None:
            await connection.execute(
                """
                update tcg.recognition_runs
                set system_code=$1,updated_at=clock_timestamp(),version=version+1
                where id=$2 and owner_id=$3 and system_code is null
                """,
                system_code, run_id, owner_id)
        stored = 0
        for rank, row in enumerate(rows[:SLAB_CANDIDATE_LIMIT], start=1):
            if row.get("system_code") != system_code or not row.get("key"):
                continue
            catalogue_id = row.get("catalogue_id")
            provider = None if catalogue_id else row.get("provider")
            provider_id = None if catalogue_id else row.get("provider_id")
            if not catalogue_id and not (provider and provider_id):
                continue
            snapshot = {key: row.get(key) for key in
                        ("name", "set_name", "card_number", "variant", "rarity", "language")}
            await connection.execute(
                SLAB_CANDIDATE_SQL, run_id, str(row["key"])[:200], "CATALOGUE" if catalogue_id else "PROVIDER",
                system_code, catalogue_id, provider, provider_id,
                None if catalogue_id else row.get("language"), rank,
                json.dumps({"source": "SLAB_LABEL_SUGGESTION"}), json.dumps(snapshot, default=str))
            stored += 1
        return stored


async def store_slab_candidates_safely(pool: Any, user_id: Any, request_id: str, *, owner_id: Any,
                                       run_id: UUID, rows: list[dict[str, Any]]) -> None:
    """Never fails the suggestions the seller is waiting for."""
    try:
        async with user_connection(pool, user_id, request_id) as connection:
            await store_slab_candidates(connection, owner_id=owner_id, run_id=run_id, rows=rows)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("SLAB_CANDIDATES_NOT_RECORDED run_id=%s code=%s", run_id, type(exc).__name__)
