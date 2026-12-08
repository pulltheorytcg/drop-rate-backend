"""Scan bench labelling: founders tap what each kept scan truly is (Plan 25 Section D2, 8 Dec 2026).

One kept scan photo at a time, large, with that scan's candidate cards and their stock pictures.
The founder taps the true printing, "right card, can't tell the printing", "not in our catalogue"
or "can't tell", or searches for a card that is not listed. Each tap is one row in
``tcg.recognition_bench_labels`` (who and when set by the database), separate from seller
feedback: ``tcg.recognition_feedback`` is only used to order the queue and is never shown,
written or changed here.

Shown BLIND: no earlier answer, no seller choice, no rank, score or reader guess, no paid or
CardSight output, nothing from PSA. Candidates come in a neutral order (by card number, then
name, then set), never the engine's. Nothing is pre-selected or filled in.

Queue (per founder, scans that founder has not labelled yet, oldest first in each group):

1. UNLABELLED: kept photos with no seller feedback at all.
2. RANK_BUG_8DEC: every kept scan made 8 Dec 2026 13:00-13:20 UTC, while the rank fault was live.
3. PRINTING_UNKNOWN: the 20 scans of five cards whose printing is unknown (tcg.recognition_bench_suspects).
4. FOUNDER_ADDED: scans a founder added by run id.
5. CARDSIGHT_ASSISTED: scans whose feedback was given with CardSight's help.
6. SELLER_RECHECK: a fixed random 20 of the seller's own confirmations, to measure how often they agree
   (``/recheck-agreement``, a founder report never shown while labelling).

Switched by TCG_SCAN_BENCH_ENABLED (founders only, default off).

The photo is streamed by the API from private storage (never a link) with ``no-store``.

Founder only: /api/v1/founder/scan-bench/...
"""
from __future__ import annotations

import json
import logging
import os
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from . import printing_labels

log = logging.getLogger(__name__)

def bench_enabled() -> bool:
    """Founders-only switch TCG_SCAN_BENCH_ENABLED (default off)."""
    return os.getenv("TCG_SCAN_BENCH_ENABLED", "false").strip().lower() in {"true", "1", "yes", "on"}


async def _require_enabled() -> None:
    if not bench_enabled():
        raise HTTPException(404, "The scan bench is switched off")


router = APIRouter(prefix="/api/v1/founder/scan-bench", tags=["scan-bench"],
                   dependencies=[Depends(_require_enabled), Depends(require_platform_admin_request)])

NO_STORE = {"Cache-Control": "no-store, private", "X-Content-Type-Options": "nosniff"}
QUEUE_REASONS = ("UNLABELLED", "RANK_BUG_8DEC", "PRINTING_UNKNOWN", "FOUNDER_ADDED", "CARDSIGHT_ASSISTED",
                 "SELLER_RECHECK")
ENABLED_SWITCH = "TCG_SCAN_BENCH_ENABLED"
MAX_BATCH = 3
MAX_SKIP = 200
MAX_CANDIDATES = 40
RECHECK_SIZE = 20

# Seller recheck (Fable, 8 Dec): a fixed random sample of 20 tier-A seller confirmations (no
# CardSight help, not in another suspect group), shown blind; the agreement rate is reported.
# Fixed: scans before 9 Dec, ordered by a hash of the scan id, so the sample does not move.
RECHECK_CTE = """
recheck as (
    select p.run_id
    from tcg.recognition_scan_photos p
    join tcg.recognition_runs r on r.id = p.run_id
    where p.deleted_at is null and r.created_at < timestamptz '2026-12-09 00:00+00'
      and not (r.created_at >= timestamptz '2026-12-08 13:00+00' and r.created_at < timestamptz '2026-12-08 13:20+00')
      and not exists (select 1 from tcg.recognition_bench_suspects s where s.run_id = p.run_id)
      and not exists (select 1 from tcg.recognition_feedback f where f.run_id = p.run_id and f.assist_provider is not null)
      and (select f.outcome from tcg.recognition_feedback f where f.run_id = p.run_id
            order by f.created_at desc, f.id desc limit 1)
          in ('CONFIRMED_TOP', 'CORRECTED_TO_CANDIDATE', 'CORRECTED_BY_SEARCH')
    order by md5(p.run_id::text)
    limit 20
)"""

# The groups, decided only from facts about the scan; the answers themselves are never selected.
QUEUE_SQL = """
with """ + RECHECK_CTE + """,
kept as (
    select p.run_id, r.created_at
    from tcg.recognition_scan_photos p
    join tcg.recognition_runs r on r.id = p.run_id
    where p.deleted_at is null
      and not exists (select 1 from tcg.recognition_bench_label_current l
                      where l.run_id = p.run_id and l.labelled_by = tcg.current_user_id())
      and p.run_id <> all($1::uuid[])
), grouped as (
    select k.run_id, k.created_at,
           case
             when k.created_at >= timestamptz '2026-12-08 13:00+00'
              and k.created_at < timestamptz '2026-12-08 13:20+00'
               then 'RANK_BUG_8DEC'
             when exists (select 1 from tcg.recognition_bench_suspects s where s.run_id = k.run_id)
               then 'PRINTING_UNKNOWN'
             when exists (select 1 from tcg.recognition_bench_queue_extra x where x.run_id = k.run_id)
               then 'FOUNDER_ADDED'
             when exists (select 1 from tcg.recognition_feedback f
                          where f.run_id = k.run_id and f.assist_provider is not null)
               then 'CARDSIGHT_ASSISTED'
             when not exists (select 1 from tcg.recognition_feedback f where f.run_id = k.run_id)
               then 'UNLABELLED'
             when exists (select 1 from recheck c where c.run_id = k.run_id)
               then 'SELLER_RECHECK'
           end as queue_reason
    from kept k
)
select run_id, queue_reason, count(*) over () as remaining,
       count(*) over (partition by queue_reason) as remaining_in_group
from grouped
where queue_reason is not null
order by array_position(array['UNLABELLED','RANK_BUG_8DEC','PRINTING_UNKNOWN','FOUNDER_ADDED',
                              'CARDSIGHT_ASSISTED','SELLER_RECHECK'], queue_reason),
         created_at, run_id
limit $2
"""

# Only identity fields and the stock picture: never rank, score, signals, rejection or evidence.
CANDIDATES_SQL = """
select c.id as candidate_id, c.catalogue_id, c.provider, c.provider_id, c.provider_language,
       coalesce(nullif(c.candidate_snapshot->>'game', ''), c.system_code) as game,
       coalesce(nullif(c.candidate_snapshot->>'name', ''), cp.name) as name,
       coalesce(nullif(c.candidate_snapshot->>'card_number', ''), nullif(c.candidate_snapshot->>'base_card_id', ''),
                nullif(c.candidate_snapshot->>'provider_local_id', ''), cp.card_number) as card_number,
       coalesce(nullif(c.candidate_snapshot->>'set_id', ''), nullif(c.candidate_snapshot->>'pack_id', ''),
                nullif(split_part(coalesce(c.candidate_snapshot->>'card_number', cp.card_number, ''), '-', 1), ''))
         as set_code,
       coalesce(nullif(c.candidate_snapshot->>'set_name', ''), cp.set_name) as set_name,
       coalesce(nullif(c.candidate_snapshot->>'rarity', ''), cp.rarity) as rarity,
       coalesce(nullif(c.candidate_snapshot->>'variant', ''), nullif(c.candidate_snapshot->>'art_treatment', ''),
                nullif(c.candidate_snapshot->>'event_label', ''), cp.variant) as version,
       coalesce(nullif(c.candidate_snapshot->>'finish', ''),
                nullif(c.candidate_snapshot->'printing_attributes'->>'finish', '')) as finish,
       coalesce(nullif(c.candidate_snapshot->>'language', ''), c.provider_language, cp.language) as language,
       coalesce(nullif(c.candidate_snapshot->>'reference_image_url', ''),
                nullif(c.candidate_snapshot->>'image_url', '')) as image_url,
       -- the library printing this candidate is (for the on-read printing label)
       case when c.provider_id is not null then c.provider else m.source_provider end as label_provider,
       case when c.provider_id is not null then c.system_code else m.system_code end as label_system,
       case when c.provider_id is not null then c.provider_language else m.provider_language end as label_language,
       coalesce(c.provider_id, m.provider_id) as label_provider_id
from tcg.recognition_candidates c
left join tcg.catalogue_products cp on cp.id = c.catalogue_id
left join lateral (
    select pm.source_provider, pm.system_code, pm.provider_language, pm.provider_id
    from tcg.provider_catalogue_mappings pm
    where pm.catalogue_id = c.catalogue_id and pm.provider_entity_type = 'CARD_PRINTING'
      and pm.match_status = 'VERIFIED'
    order by pm.provider_id
    limit 1
) m on c.catalogue_id is not null
where c.run_id = $1
  and coalesce(c.provider, '') !~* 'cardsight|psa'
  and coalesce(c.source_kind, '') !~* 'cardsight|psa'
"""

# Founder report only: how often the founders' blind labels agree with the seller's own answer
# on the 20 recheck scans. Never shown on the labelling screen.
RECHECK_AGREEMENT_SQL = """
with """ + RECHECK_CTE + """,
seller as (
    select distinct on (f.run_id) f.run_id, f.selected_catalogue_id
    from tcg.recognition_feedback f
    where f.run_id in (select run_id from recheck)
    order by f.run_id, f.created_at desc, f.id desc
)
select l.run_id, l.level, l.labelled_by, upper(coalesce(l.card_number, '')) as label_number,
       coalesce(l.catalogue_id, c.catalogue_id) as label_catalogue_id,
       upper(coalesce(cp.card_number, '')) as seller_number, s.selected_catalogue_id as seller_catalogue_id
from tcg.recognition_bench_label_current l
join recheck r on r.run_id = l.run_id
join seller s on s.run_id = l.run_id
left join tcg.recognition_candidates c on c.id = l.candidate_id
left join tcg.catalogue_products cp on cp.id = s.selected_catalogue_id
"""

PHOTO_SQL = """
select object_key, sha256, size_bytes, content_type
from tcg.recognition_scan_photos where run_id = $1 and deleted_at is null
"""

CATALOGUE_SQL = "select id, game, name, card_number from tcg.catalogue_products where id = $1"

INSERT_SQL = """
insert into tcg.recognition_bench_labels(run_id, level, candidate_id, catalogue_id, provider, provider_id, game,
  card_number, card_name, picked_from, queue_reason, seconds_on_screen, supersedes_label_id, labelled_by)
values ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, tcg.current_user_id())
returning id, labelled_at
"""

COUNTS_SQL = """
select l.level, count(*)::int as n
from tcg.recognition_bench_label_current l
where l.labelled_by = tcg.current_user_id()
group by l.level
"""

# Both founders labelled a scan, differently (card level): left out of the truth until rechecked.
DISPUTED_SQL = """
select count(*)::int from (
  select l.run_id
  from tcg.recognition_bench_label_current l
  where l.level <> 'CANT_TELL'
  group by l.run_id
  having count(distinct l.labelled_by) > 1
     and count(distinct coalesce(l.level = 'NOT_IN_CATALOGUE', false)::text
                        || ':' || coalesce(lower(l.game), '') || ':' || coalesce(upper(l.card_number), '')) > 1
) d
"""

EXTRA_SQL = """
insert into tcg.recognition_bench_queue_extra(run_id, added_by, note)
select p.run_id, tcg.current_user_id(), $2
from tcg.recognition_scan_photos p
where p.run_id = any($1::uuid[]) and p.deleted_at is null
on conflict (run_id) do nothing
returning run_id
"""


def _https(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return url if parts.scheme == "https" and parts.netloc else None


def _number_key(value: Any) -> tuple:
    text = str(value or "").upper()
    digits = "".join(ch for ch in text if ch.isdigit())
    return (text.rstrip("0123456789"), int(digits) if digits else 10**9, text)


def neutral_groups(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Candidates grouped by card in a fixed neutral order (number, name, then set): never by rank or score."""
    seen: set[tuple] = set()
    cards: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        identity = (row.get("catalogue_id"), row.get("provider"), row.get("provider_id"))
        if identity in seen:
            continue
        seen.add(identity)
        game, number, name = row.get("game") or "", row.get("card_number") or "", row.get("name") or ""
        key = (str(game).lower(), str(number).upper(), str(name).casefold())
        card = cards.setdefault(key, {"game": game, "card_number": number, "name": name, "printings": []})
        card["printings"].append({
            "candidate_id": str(row["candidate_id"]),
            "set_code": row.get("set_code"), "set_name": row.get("set_name"), "rarity": row.get("rarity"),
            "version": row.get("version"), "finish": row.get("finish"), "language": row.get("language"),
            "provider": row.get("provider"), "image_url": _https(row.get("image_url")),
            **({"printing_label": row["printing_label"], "label_class": row.get("label_class"),
                "label_evidence": row.get("label_evidence") or []} if row.get("printing_label") else {}),
        })
    ordered = sorted(cards.values(), key=lambda c: (_number_key(c["card_number"]), str(c["name"]).casefold(),
                                                    str(c["game"]).lower()))
    for card in ordered:
        card["printings"].sort(key=lambda p: (str(p.get("set_code") or "").casefold(),
                                              str(p.get("set_name") or "").casefold(),
                                              str(p.get("version") or "").casefold(),
                                              str(p.get("language") or ""), p["candidate_id"]))
    total = 0
    for card in ordered:
        card["printings"] = card["printings"][:max(0, MAX_CANDIDATES - total)]
        total += len(card["printings"])
    return [card for card in ordered if card["printings"]]


def _request_id(request: Request, prefix: str) -> str:
    return getattr(request.state, "request_id", None) or f"{prefix}:{uuid4()}"


@router.get("/queue")
async def bench_queue(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                      limit: int = Query(default=1, ge=1, le=MAX_BATCH),
                      skip: str = Query(default="", max_length=MAX_SKIP * 37)) -> Response:
    """The next scans for this founder to label (up to 3, for prefetching), each with its candidates."""
    try:
        skipped = [UUID(part) for part in skip.split(",") if part.strip()][:MAX_SKIP]
    except ValueError as exc:
        raise HTTPException(422, "skip must be scan ids") from exc
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, "scan-bench"),
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = await connection.fetch(QUEUE_SQL, skipped, limit)
        items = []
        for row in rows:
            candidates = [dict(c) for c in await connection.fetch(CANDIDATES_SQL, row["run_id"])]
            if printing_labels.enabled():
                await _attach_labels(connection, candidates)
            items.append({"run_id": str(row["run_id"]), "queue_reason": row["queue_reason"],
                          "photo_url": f"/api/v1/founder/scan-bench/photo/{row['run_id']}",
                          "cards": neutral_groups(candidates)})
        counts = {r["level"]: r["n"] for r in await connection.fetch(COUNTS_SQL)}
        disputed = await connection.fetchval(DISPUTED_SQL)
    remaining = int(rows[0]["remaining"]) if rows else 0
    body = {"items": items, "remaining": remaining, "done": sum(counts.values()), "labelled": counts,
            "disputed": int(disputed or 0), "blind": True}
    return Response(json.dumps(jsonable_encoder(body)), media_type="application/json", headers=NO_STORE)


@router.get("/photo/{run_id}")
async def bench_photo(run_id: UUID, request: Request,
                      user: Annotated[AuthenticatedUser, Depends(require_user)]) -> Response:
    """The kept scan photo's bytes, read server-side from private storage. Never a link; never cached."""
    from .recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415

    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, "scan-bench"),
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        row = await connection.fetchrow(PHOTO_SQL, run_id)
    if row is None:
        raise HTTPException(404, "No kept photo for this scan")
    try:
        data = await read_kept_photo_bytes(row["object_key"], row["sha256"], int(row["size_bytes"]))
    except PhotoUnavailable as exc:
        log.warning("SCAN_BENCH_PHOTO_UNAVAILABLE code=%s run_id=%s", exc, run_id)
        raise HTTPException(503, "The photo could not be read just now") from exc
    return Response(data, media_type=row["content_type"], headers=NO_STORE)


class BenchLabel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    level: Literal["PRINTING", "CARD", "NOT_IN_CATALOGUE", "CANT_TELL"]
    candidate_id: UUID | None = None
    catalogue_id: UUID | None = None
    picked_from: Literal["CANDIDATES", "SEARCH"] | None = None
    queue_reason: Literal["UNLABELLED", "RANK_BUG_8DEC", "PRINTING_UNKNOWN", "FOUNDER_ADDED", "CARDSIGHT_ASSISTED",
                          "SELLER_RECHECK", "OTHER"]
    seconds_on_screen: float | None = Field(default=None, ge=0, le=3600)
    supersedes_label_id: UUID | None = None

    @model_validator(mode="after")
    def _shape(self) -> "BenchLabel":
        named = self.level in ("PRINTING", "CARD")
        if named:
            if (self.candidate_id is None) == (self.catalogue_id is None):
                raise ValueError("Name the card with exactly one of candidate_id or catalogue_id")
            if self.picked_from is None:
                raise ValueError("picked_from is required")
            if (self.picked_from == "SEARCH") != (self.catalogue_id is not None):
                raise ValueError("A search pick names a catalogue card; a list pick names a candidate")
        elif self.candidate_id or self.catalogue_id or self.picked_from:
            raise ValueError("This answer names no card")
        return self


@router.post("/label")
async def bench_label(payload: BenchLabel, request: Request,
                      user: Annotated[AuthenticatedUser, Depends(require_user)]) -> Response:
    """Store one founder label (append-only). The card's identity is read from the scan's own candidate
    or the catalogue, never taken from the client."""
    import asyncpg  # noqa: PLC0415

    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, "scan-bench")
                               ) as connection:
        await require_platform_admin(connection)
        provider = provider_id = game = number = name = None
        if payload.candidate_id is not None:
            rows = [dict(r) for r in await connection.fetch(CANDIDATES_SQL, payload.run_id)]
            match = next((r for r in rows if r["candidate_id"] == payload.candidate_id), None)
            if match is None:
                raise HTTPException(422, "That card is not one of this scan's candidates")
            game, number, name = match["game"], match["card_number"], match["name"]
            if payload.level == "PRINTING":
                provider, provider_id = match["provider"], match["provider_id"]
        elif payload.catalogue_id is not None:
            card = await connection.fetchrow(CATALOGUE_SQL, payload.catalogue_id)
            if card is None:
                raise HTTPException(422, "Catalogue card not found")
            game, number, name = card["game"], card["card_number"], card["name"]
        try:
            row = await connection.fetchrow(
                INSERT_SQL, payload.run_id, payload.level, payload.candidate_id, payload.catalogue_id, provider,
                provider_id, (game or None) and str(game)[:80], (number or None) and str(number)[:60],
                (name or None) and str(name)[:200], payload.picked_from, payload.queue_reason,
                payload.seconds_on_screen, payload.supersedes_label_id)
        except asyncpg.UniqueViolationError as exc:
            raise HTTPException(409, "That label was already replaced") from exc
        except (asyncpg.CheckViolationError, asyncpg.ObjectNotInPrerequisiteStateError,
                asyncpg.ForeignKeyViolationError) as exc:
            raise HTTPException(422, "That label cannot be stored for this scan") from exc
    return Response(json.dumps({"label_id": str(row["id"]), "labelled_at": row["labelled_at"].isoformat()}),
                    media_type="application/json", headers=NO_STORE)


class QueueExtra(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_ids: list[UUID] = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=200)


@router.post("/queue-extra")
async def bench_queue_extra(payload: QueueExtra, request: Request,
                            user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Add named kept scans to the queue (append-only). Unknown or deleted scans are ignored."""
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, "scan-bench")
                               ) as connection:
        await require_platform_admin(connection)
        added = await connection.fetch(EXTRA_SQL, list(dict.fromkeys(payload.run_ids)), payload.note)
    return {"added": len(added), "asked": len(payload.run_ids)}


def agreement(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Founder labels against the seller's own answer on the recheck scans, card and printing level."""
    out = {"labels": len(rows), "scans": len({r["run_id"] for r in rows}), "card_compared": 0, "card_agree": 0,
           "printing_compared": 0, "printing_agree": 0, "founder_not_in_catalogue": 0, "founder_cant_tell": 0}
    for r in rows:
        if r["level"] == "NOT_IN_CATALOGUE":
            out["founder_not_in_catalogue"] += 1
            continue
        if r["level"] == "CANT_TELL":
            out["founder_cant_tell"] += 1
            continue
        if r["label_number"] and r["seller_number"]:
            out["card_compared"] += 1
            out["card_agree"] += int(r["label_number"] == r["seller_number"])
        if r["level"] == "PRINTING" and r["label_catalogue_id"] and r["seller_catalogue_id"]:
            out["printing_compared"] += 1
            out["printing_agree"] += int(r["label_catalogue_id"] == r["seller_catalogue_id"])
    for level in ("card", "printing"):
        compared = out[f"{level}_compared"]
        out[f"{level}_agreement_rate"] = round(out[f"{level}_agree"] / compared, 3) if compared else None
    return out


@router.get("/recheck-agreement")
async def bench_recheck_agreement(request: Request,
                                  user: Annotated[AuthenticatedUser, Depends(require_user)]) -> Response:
    """Founder report: agreement of blind founder labels with seller answers on the 20 recheck scans."""
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, "scan-bench"),
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(RECHECK_AGREEMENT_SQL)]
    body = {"sample_size": RECHECK_SIZE, **agreement(rows),
            "note": "Printing level is compared only where both answers name a catalogue printing."}
    return Response(json.dumps(jsonable_encoder(body)), media_type="application/json", headers=NO_STORE)


# --- Printing labels, worked out on read (Fable approved 8 Dec 2026; app/printing_labels.py) -------

def _label_key(row: dict[str, Any]) -> tuple | None:
    key = (row.get("label_provider"), row.get("label_system"), row.get("label_language"), row.get("label_provider_id"))
    return tuple(str(v) for v in key) if all(key) else None


async def _attach_labels(connection: Any, candidates: list[dict[str, Any]]) -> None:
    """Add the on-read printing label to each candidate tile. Founders only; a failure adds nothing."""
    try:
        keys = [k for k in (_label_key(c) for c in candidates) if k]
        labels = await printing_labels.labels_for(connection, keys)
        for c in candidates:
            item = labels.get(_label_key(c) or ())
            if item:
                c["printing_label"], c["label_class"], c["label_evidence"] = item["label"], item["class"], item["evidence"]
    except Exception as exc:  # noqa: BLE001 - tiles still show set, version, language and finish
        log.warning("SCAN_BENCH_LABELS_FAILED type=%s", type(exc).__name__)


async def _require_labels() -> None:
    if not printing_labels.enabled():
        raise HTTPException(404, "Printing labels are switched off")


# The review sample: 50 groups, half One Piece and half Fusion World, fixed by a hash of the group,
# mixing groups clear by text or suffix (10 + 10), decided by picture (8 + 7) and the ones that need
# a glance or share their art (8 + 7). A group's class is its least certain printing's class.
REVIEW_SAMPLE_SQL = """
with c as (
    select r.provider, r.system_code, r.language, r.number_key, r.provider_id,
           coalesce(r.set_id, '') || '|' || coalesce(r.rarity, '') || '|' || coalesce(r.finish, '') as tk,
           f.source_hashes[1] as h
    from tcg.reference_cards r
    left join tcg.recognition_provider_reference_fingerprints f
      on (f.provider, f.system_code, f.language, f.provider_id) = (r.provider, r.system_code, r.language, r.provider_id)
    where r.system_code in ('ONE_PIECE_CARD_GAME', 'DRAGON_BALL_SUPER_FUSION_WORLD')
      and r.provider in ('Punk Records', 'Bandai Official') and coalesce(r.number_key, '') <> ''
      and r.provider_id !~ '_b([.]png)?$'
), g as (
    select provider, system_code, language, number_key
    from c group by 1, 2, 3, 4 having count(*) > 1 and bool_or(provider_id ~ '_[pr][0-9]+$')
), ties as (
    select a.provider, a.system_code, a.language, a.number_key,
           min(bit_count(a.h # b.h)) filter (where a.h is not null and b.h is not null) as dmin,
           bool_or(a.h is null or b.h is null) as missing,
           bool_or(a.h is not null and b.h is not null and bit_count(a.h # b.h) between 31 and 59) as middle
    from c a join c b
      on (a.provider, a.system_code, a.language, a.number_key) = (b.provider, b.system_code, b.language, b.number_key)
     and a.provider_id < b.provider_id and a.tk = b.tk
    group by 1, 2, 3, 4
), cls as (
    select g.*, case
        when t.number_key is null then 'TEXT'
        when t.dmin <= 30 then 'SAME_ART'
        when t.missing or t.middle then 'UNCLEAR'
        else 'PICTURE' end as sample_class
    from g left join ties t using (provider, system_code, language, number_key)
), ranked as (
    select cls.*, row_number() over (partition by system_code,
                                       case when sample_class in ('SAME_ART', 'UNCLEAR') then 'GLANCE'
                                            else sample_class end
                                     order by md5(provider || system_code || language || number_key)) as n
    from cls
)
select provider, system_code, language, number_key, sample_class
from ranked
where (sample_class = 'TEXT' and n <= 10)
   or (sample_class = 'PICTURE' and n <= case when system_code = 'ONE_PIECE_CARD_GAME' then 8 else 7 end)
   or (sample_class in ('SAME_ART', 'UNCLEAR') and n <= case when system_code = 'ONE_PIECE_CARD_GAME' then 8 else 7 end)
order by md5(provider || system_code || language || number_key)
"""

REVIEWED_SQL = """
select provider, system_code, language, number_key from tcg.printing_label_reviews
where reviewed_by = tcg.current_user_id()
"""

REVIEW_GROUP_SQL = """
select r.provider_id, r.set_id, s.name as set_name, r.rarity, r.finish, r.image_url,
       f.source_hashes[1]::text as fingerprint
from tcg.reference_cards r
left join tcg.reference_sets s
  on (s.provider, s.system_code, s.language, s.set_id) = (r.provider, r.system_code, r.language, r.set_id)
left join tcg.recognition_provider_reference_fingerprints f
  on (f.provider, f.system_code, f.language, f.provider_id) = (r.provider, r.system_code, r.language, r.provider_id)
where (r.provider, r.system_code, r.language, r.number_key) = ($1, $2, $3, $4)
order by r.provider_id
"""

REVIEW_INSERT_SQL = """
insert into tcg.printing_label_reviews(provider, system_code, language, number_key, sample_class, labels_shown,
  verdict, note, reviewed_by)
values ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, tcg.current_user_id())
returning id
"""

REVIEW_RESULTS_SQL = """
select sample_class, verdict, count(*)::int as n
from (select distinct on (provider, system_code, language, number_key, reviewed_by) *
      from tcg.printing_label_reviews
      order by provider, system_code, language, number_key, reviewed_by, reviewed_at desc) latest
group by 1, 2
"""


async def _review_group(connection: Any, key: tuple) -> dict[str, Any]:
    rows = [dict(r) for r in await connection.fetch(REVIEW_GROUP_SQL, *key)]
    labels = printing_labels.label_group(rows)
    printings = [{"provider_id": r["provider_id"], "set_name": r.get("set_name"), "rarity": r.get("rarity"),
                  "image_url": _https(r.get("image_url")), **labels[r["provider_id"]]}
                 for r in rows if r["provider_id"] in labels]
    printings.sort(key=lambda p: (str(p.get("set_name") or "").casefold(), p["provider_id"]))
    return {"provider": key[0], "system_code": key[1], "language": key[2], "number_key": key[3],
            "printings": printings}


@router.get("/label-review", dependencies=[Depends(_require_labels)])
async def label_review_next(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> Response:
    """The next sample group this founder has not reviewed, with its printings and on-read labels."""
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, "scan-bench"),
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        sample = [dict(r) for r in await connection.fetch(REVIEW_SAMPLE_SQL)]
        done = {tuple(r.values()) for r in (dict(x) for x in await connection.fetch(REVIEWED_SQL))}
        left = [r for r in sample if (r["provider"], r["system_code"], r["language"], r["number_key"]) not in done]
        group = None
        if left:
            first = left[0]
            group = await _review_group(connection, (first["provider"], first["system_code"], first["language"],
                                                     first["number_key"]))
            group["sample_class"] = first["sample_class"]
    body = {"group": group, "done": len(sample) - len(left), "left": len(left), "sample_size": len(sample)}
    return Response(json.dumps(jsonable_encoder(body)), media_type="application/json", headers=NO_STORE)


class LabelReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(min_length=1, max_length=120)
    system_code: str = Field(min_length=1, max_length=80)
    language: str = Field(min_length=1, max_length=40)
    number_key: str = Field(min_length=1, max_length=80)
    sample_class: Literal["TEXT", "PICTURE", "SAME_ART", "UNCLEAR"]
    verdict: Literal["RIGHT", "WRONG", "CANT_TELL"]
    note: str | None = Field(default=None, max_length=500)


@router.post("/label-review", dependencies=[Depends(_require_labels)])
async def label_review_save(payload: LabelReview, request: Request,
                            user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Store one founder verdict on a sample group's labels (append-only). The labels shown are recomputed
    on the server, never taken from the client."""
    key = (payload.provider, payload.system_code, payload.language, payload.number_key)
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, "scan-bench")
                               ) as connection:
        await require_platform_admin(connection)
        group = await _review_group(connection, key)
        if not group["printings"]:
            raise HTTPException(422, "Unknown printing group")
        shown = {p["provider_id"]: {"label": p["label"], "class": p["class"]} for p in group["printings"]}
        row = await connection.fetchrow(REVIEW_INSERT_SQL, *key, payload.sample_class, json.dumps(shown),
                                        payload.verdict, payload.note)
    return {"review_id": str(row["id"])}


def review_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Error rate per class: wrong / (right + wrong); "can't tell" is counted apart."""
    out: dict[str, Any] = {}
    for klass in printing_labels.CLASSES:
        counts = {v: sum(r["n"] for r in rows if r["sample_class"] == klass and r["verdict"] == v)
                  for v in ("RIGHT", "WRONG", "CANT_TELL")}
        judged = counts["RIGHT"] + counts["WRONG"]
        out[klass] = {**counts, "error_rate": round(counts["WRONG"] / judged, 3) if judged else None}
    right = sum(v["RIGHT"] for v in out.values())
    wrong = sum(v["WRONG"] for v in out.values())
    out["ALL"] = {"RIGHT": right, "WRONG": wrong, "CANT_TELL": sum(v["CANT_TELL"] for v in out.values()),
                  "error_rate": round(wrong / (right + wrong), 3) if right + wrong else None}
    return out


@router.get("/label-review/results", dependencies=[Depends(_require_labels)])
async def label_review_results(request: Request,
                               user: Annotated[AuthenticatedUser, Depends(require_user)]) -> Response:
    """Founder report: the labels' error rate on the reviewed sample, per class."""
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, "scan-bench"),
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(REVIEW_RESULTS_SQL)]
    body = {"by_class": review_summary(rows),
            "note": "Each founder's latest verdict per group. Labels are not stored or shown to sellers."}
    return Response(json.dumps(jsonable_encoder(body)), media_type="application/json", headers=NO_STORE)


# Per-printing report: each founder printing label against the scanner's first answer for that scan,
# scored at printing level with the on-read labels (same art, different release = not separable).
PRINTING_REPORT_SQL = """
select l.run_id, l.level,
       coalesce(tc.provider, tm.source_provider) as truth_provider,
       coalesce(tc.system_code, tm.system_code) as truth_system,
       coalesce(tc.provider_language, tm.provider_language) as truth_language,
       coalesce(tc.provider_id, tm.provider_id) as truth_provider_id,
       case when fc.provider_id is not null then fc.provider else fm.source_provider end as first_provider,
       case when fc.provider_id is not null then fc.system_code else fm.system_code end as first_system,
       case when fc.provider_id is not null then fc.provider_language else fm.provider_language end as first_language,
       coalesce(fc.provider_id, fm.provider_id) as first_provider_id
from tcg.recognition_bench_label_current l
left join tcg.recognition_candidates tc on tc.id = l.candidate_id and tc.provider_id is not null
left join lateral (
    select pm.source_provider, pm.system_code, pm.provider_language, pm.provider_id
    from tcg.provider_catalogue_mappings pm
    where pm.catalogue_id = coalesce(l.catalogue_id,
                                     (select c2.catalogue_id from tcg.recognition_candidates c2 where c2.id = l.candidate_id))
      and pm.provider_entity_type = 'CARD_PRINTING' and pm.match_status = 'VERIFIED'
    order by pm.provider_id limit 1
) tm on tc.id is null
left join lateral (
    select c.* from tcg.recognition_candidates c
    where c.run_id = l.run_id and not coalesce(c.hard_rejected, false)
    order by c.rank nulls last, c.id limit 1
) fc on true
left join lateral (
    select pm.source_provider, pm.system_code, pm.provider_language, pm.provider_id
    from tcg.provider_catalogue_mappings pm
    where pm.catalogue_id = fc.catalogue_id and fc.provider_id is null
      and pm.provider_entity_type = 'CARD_PRINTING' and pm.match_status = 'VERIFIED'
    order by pm.provider_id limit 1
) fm on true
where l.level = 'PRINTING'
"""


@router.get("/printing-report", dependencies=[Depends(_require_labels)])
async def printing_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> Response:
    """Founder report: bench printing labels against the scanner's first answer, at printing level."""
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, "scan-bench"),
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(PRINTING_REPORT_SQL)]
        keys = set()
        for r in rows:
            for side in ("truth", "first"):
                key = tuple(r.get(f"{side}_{f}") for f in ("provider", "system", "language", "provider_id"))
                if all(key):
                    keys.add(tuple(str(v) for v in key))
        labels = await printing_labels.labels_for(connection, keys)
    counts: dict[str, int] = {}
    for r in rows:
        truth = tuple(str(r.get(f"truth_{f}")) for f in ("provider", "system", "language", "provider_id"))
        first = tuple(str(r.get(f"first_{f}")) for f in ("provider", "system", "language", "provider_id"))
        if truth not in labels or first not in labels:
            outcome = "UNKNOWN"
        elif truth[:3] != first[:3]:
            outcome = "WRONG_CARD"
        else:
            group = {k[3]: v for k, v in labels.items() if k[:3] == truth[:3]}
            if first[3] not in group or truth[3] not in group:
                outcome = "UNKNOWN"
            else:
                outcome = printing_labels.printing_outcome(truth[3], first[3], group)
                if outcome == "WRONG_PRINTING" and not _same_number(labels, truth, first):
                    outcome = "WRONG_CARD"
        counts[outcome] = counts.get(outcome, 0) + 1
    body = {"labels": len(rows), "outcomes": counts,
            "note": "NOT_SEPARABLE = same art, different release: a catalogue limit, reported apart, not wrong."}
    return Response(json.dumps(jsonable_encoder(body)), media_type="application/json", headers=NO_STORE)


def _same_number(labels: dict[tuple, Any], a: tuple, b: tuple) -> bool:
    """Both printings came back in one labelled group, i.e. the same card number."""
    return a in labels and b in labels and a[:3] == b[:3] and (
        b[3] in (labels[a].get("same_art_as") or []) or _base_number(a[3]) == _base_number(b[3]))


def _base_number(provider_id: str) -> str:
    """OP06-007_p1 -> OP06-007; 583905:FB01-101_p3 -> FB01-101 (set prefix and variant suffix removed)."""
    return printing_labels._SUFFIX.sub("", str(provider_id)).split(":")[-1]
