"""Founder-only scan-vision benchmark on real, seller-confirmed scan photos (task 17d).

The command-line harness (``backend/scripts/recognition_vision_benchmark.py``)
needs the AI provider key and real card photos, and both exist only inside the
production service. These three routes run the same measurement there:

* ``GET  /api/v1/recognition/benchmark/candidates`` - confirmed scans usable as
  ground truth (ids and card identity only).
* ``GET  /api/v1/recognition/benchmark/profiles`` - the named settings sets.
* ``POST /api/v1/recognition/benchmark/run`` - read up to 20 of those photos with
  one profile and score them with the harness's own functions. With
  ``test_set: "v1"`` only the scans of the fixed test set are read
  (``tcg.recognition_test_set_runs``, frozen by
  ``POST /api/v1/recognition/test-set/freeze``), and up to 200 may be named in
  one call; the time budget is unchanged, so a long set is finished by calling
  again with the ``skipped_for_time`` ids.

Ground truth: the seller's latest label on a scan is a confirmation
(CONFIRMED_TOP, CORRECTED_TO_CANDIDATE or CORRECTED_BY_SEARCH, the same set the
quick-sell flow trusts) and names a CARD catalogue product with a printed
number and a game the scanner knows.

Where the photo comes from (either is enough):

* a **kept scan photo** (``tcg.recognition_scan_photos``, owner decision 2 Dec
  2026): the scan's own bytes in the private object store, not marked deleted.
  The server reads the bytes directly with its storage credentials
  (``S3ObjectStorage.read_scan_photo``, size and SHA-256 verified); no link is
  made, signed or returned;
* a **saved inventory photo**: when the seller saves the scan as the item's
  physical photo, the scanner uploads the exact same bytes, kept as an
  ``INVENTORY_ITEM`` media asset in Shopify Files with ``content_sha256`` equal
  to ``recognition_runs.source_image_sha256`` (active, not rejected, file READY
  on cdn.shopify.com).

The kept photo is preferred when both exist.

Safety: platform admins only; the run needs the confirm word; at most 20
photos and about 90 seconds (fewer photos are read, and the answer says so);
one run at a time (production runs one process); never in CI; reads the
database in a read-only snapshot and never writes to recognition tables or
changes settings. Each run writes two audit rows (started, finished) to
``tcg.marketplace_audit_events`` against the founder owner running it (the app
role may not write ``tcg.audit_events``); the started row is written before
any paid call.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import statistics
import time
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .recognition_cardsight import provenance_ready
from .recognition_label_policy import training_label_sql
from .recognition_picks import pick_capture_ready
from .auth import AuthenticatedUser, require_user
from .comic_listing_preparation import _photo_preview_url
from .db import user_connection
from .language import clean_language
from .object_storage import ObjectStorageError, configured_object_storage
from .ownership import current_owner
from .quick_sell import SELLER_CONFIRMATION_OUTCOMES
from .recognition_games import SYSTEM_BY_GAME
from .recognition_vision import IMAGE_DETAILS, REASONING_EFFORTS
from .recognition_vision_benchmark import (
    PROFILE_DESCRIPTIONS,
    PROFILES,
    Expected,
    photo_data_url_from_bytes,
    read_photo,
    summarize,
    token_totals,
    vision_settings,
)
from .settings import get_settings

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/recognition/benchmark", tags=["recognition-benchmark"])

CONFIRM_WORD = "RUN_VISION_BENCHMARK"
MAX_PHOTOS = 20
# The fixed test set only (test_set: "v1"): the whole set may be named in one
# call. Still one run at a time, the confirm word and the same time budget.
MAX_TEST_SET_PHOTOS = 200
MAX_CANDIDATES = 200
TIME_BUDGET_SECONDS = 90.0
# Used to decide whether another photo still fits the budget until the first
# reading of this run finishes (a scan's vision call is ~16 s today).
ESTIMATED_PHOTO_SECONDS = 20.0
MAX_PHOTO_BYTES = 12 * 1024 * 1024
PHOTO_FETCH_TIMEOUT_SECONDS = 15.0
FAST_MODEL_TIMEOUT_SECONDS = 20.0
# Real CI only. RAILWAY_ENVIRONMENT is set in the live service itself, which is
# where this route is meant to run, so it is not a refusal reason here.
CI_VARIABLES = ("CI", "GITHUB_ACTIONS")
SCAN_LANGUAGES = frozenset({"English", "Japanese", "Chinese", "Korean", "French", "German",
                            "Italian", "Spanish", "Portuguese"})
GAME_BY_SYSTEM = {system: game for game, system in SYSTEM_BY_GAME.items()}
MODEL_NAME = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$"

AUDIT_ENTITY = "RECOGNITION_BENCHMARK"
AUDIT_STARTED = "RECOGNITION_VISION_BENCHMARK_STARTED"
AUDIT_FINISHED = "RECOGNITION_VISION_BENCHMARK_FINISHED"
AUDIT_NOTES = {
    AUDIT_STARTED: "Scan-vision benchmark started by a platform admin (paid AI calls follow).",
    AUDIT_FINISHED: "Scan-vision benchmark finished; nothing was saved to scans or settings.",
}

_RUN_LOCK = asyncio.Lock()
_now = time.monotonic


class PhotoUnavailable(RuntimeError):
    pass


# Latest label per scan; a later label supersedes an earlier one. The photo is
# the privately kept scan photo, or the seller's saved physical photo with
# exactly the scanned bytes.
CANDIDATES_SQL = """
with latest as (
    select distinct on (f.run_id) f.run_id,f.outcome,f.selected_catalogue_id,f.created_at{label_column}
    from tcg.recognition_feedback f
    order by f.run_id,f.created_at desc,f.id desc
), usable as (
    select distinct on (r.source_image_sha256)
        r.id as run_id,r.created_at as scanned_at,l.outcome,l.created_at as confirmed_at,
        cp.id as catalogue_id,cp.name,cp.card_number,cp.language,pr.system_code,
        photo.id as photo_asset_id,photo.shopify_cdn_url,
        kept.object_key as kept_object_key,kept.sha256 as kept_sha256,kept.size_bytes as kept_size_bytes
    from latest l
    join tcg.recognition_runs r on r.id=l.run_id
    join tcg.catalogue_products cp on cp.id=l.selected_catalogue_id
    join tcg.catalogue_product_profiles pr on pr.catalogue_id=cp.id
    left join tcg.recognition_scan_photos kept
      on kept.run_id=r.id
     and kept.owner_id=r.owner_id
     and kept.sha256=r.source_image_sha256
     and kept.deleted_at is null
    left join lateral (
        select m.id,m.shopify_cdn_url
        from tcg.media_assets m
        where m.owner_id=r.owner_id
          and m.scope='INVENTORY_ITEM'
          and m.content_sha256=r.source_image_sha256
          and m.source_type in ('FOUNDER_UPLOAD','CONSIGNOR_UPLOAD')
          and m.source_status='ACTIVE'
          and m.approval_status<>'REJECTED'
          and m.shopify_file_status='READY'
          and m.shopify_cdn_url is not null
        order by m.created_at desc,m.id desc
        limit 1
    ) photo on true
    where l.outcome=any($1::text[])
      and {label_filter}
      and (kept.run_id is not null or photo.id is not null)
      and l.selected_catalogue_id is not null
      and r.source_image_sha256 ~ '^[0-9a-f]{64}$'
      and cp.product_type='CARD'
      and nullif(btrim(coalesce(cp.card_number,'')),'') is not null
      and pr.system_code=any($2::text[])
      and {test_set_filter}
    order by r.source_image_sha256,l.created_at desc,r.id
)
select * from usable
order by scanned_at desc,run_id
limit $3
"""


TEST_SET_FILTER = ("exists(select 1 from tcg.recognition_test_set_runs t "
                   "where t.test_set=$4 and t.run_id=r.id)")


def candidates_sql(provenance_ready: bool, test_set: bool = False) -> str:
    """The candidate query; with label provenance, only labels the policy lets test a model.

    A CardSight-accepted label is never ground truth (recognition_label_policy.py).
    Before migration 20261203090000 no CardSight label can exist. With
    ``test_set`` only scans of the fixed test set named in ``$4`` are returned;
    every other rule (label policy, stored photo) still applies to them.
    """
    sql = CANDIDATES_SQL.replace("{test_set_filter}", TEST_SET_FILTER if test_set else "true")
    if provenance_ready:
        return (sql.replace("{label_column}", ",f.label_provenance")
                .replace("{label_filter}", training_label_sql("l", run_column="r.id")))
    return sql.replace("{label_column}", "").replace("{label_filter}", "true")

# tcg_api may not insert into tcg.audit_events (only triggers and tcg_auditor
# do), so the run is recorded in the app's own audit table, against the founder
# owner running it. Needs migration 20261202220000 (entity RECOGNITION_BENCHMARK).
AUDIT_SQL = """
insert into tcg.marketplace_audit_events(
  owner_id,actor_user_id,action,entity_type,entity_id,old_values,new_values,notes
) values ($1,$2,$3,$4,$5,null,$6::jsonb,$7)
"""


def _language(value: Any) -> str:
    language = clean_language(value) or ""
    return language if language in SCAN_LANGUAGES else ""


def _candidate(row: Any) -> dict[str, Any]:
    return {
        "run_id": str(row["run_id"]),
        "catalogue_id": str(row["catalogue_id"]),
        "outcome": row["outcome"],
        "scanned_at": row["scanned_at"],
        "game": GAME_BY_SYSTEM[row["system_code"]],
        "card_number": str(row["card_number"]).strip(),
        "name": str(row["name"] or "").strip(),
        "language": _language(row["language"]),
    }


async def _load_candidates(request: Request, user: AuthenticatedUser, limit: int,
                           test_set: str | None = None) -> list[Any]:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        arguments: list[Any] = [sorted(SELLER_CONFIRMATION_OUTCOMES), sorted(GAME_BY_SYSTEM), limit]
        if test_set:
            if not await pick_capture_ready(connection):
                raise HTTPException(409, "The fixed test set is not in the database yet (migration 20261204130000).")
            arguments.append(test_set)
        sql = candidates_sql(await provenance_ready(connection), bool(test_set))
        return list(await connection.fetch(sql, *arguments))


async def _audit(request: Request, user: AuthenticatedUser, action: str, benchmark_id: UUID,
                 values: dict[str, Any]) -> None:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        owner = await current_owner(connection)
        new_values = {**jsonable_encoder(values), "request_id": str(request.state.request_id)}
        await connection.execute(AUDIT_SQL, owner["id"], user.user_id, action, AUDIT_ENTITY, benchmark_id,
                                 json.dumps(new_values), AUDIT_NOTES[action])


def provider_http_client() -> Any | None:
    """None means the scan's own shared provider client. Tests replace this."""
    return None


async def fetch_photo_bytes(url: str) -> bytes:
    """The saved scan photo from Shopify Files (cdn.shopify.com only, at most 12 MB)."""
    if _photo_preview_url(url) is None:
        raise PhotoUnavailable("PHOTO_URL_NOT_ALLOWED")
    body = bytearray()
    async with httpx.AsyncClient(timeout=httpx.Timeout(PHOTO_FETCH_TIMEOUT_SECONDS), follow_redirects=False) as client:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise PhotoUnavailable(f"PHOTO_HTTP_{response.status_code}")
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_PHOTO_BYTES:
                    raise PhotoUnavailable("PHOTO_TOO_LARGE")
    if not body:
        raise PhotoUnavailable("PHOTO_EMPTY")
    return bytes(body)


def scan_photo_storage() -> Any | None:
    """The private object store holding kept scan photos. Tests replace this."""
    try:
        return configured_object_storage()
    except ObjectStorageError:
        return None


async def read_kept_photo_bytes(key: str, sha256: str, size_bytes: int) -> bytes:
    """A kept scan photo, read server-side from private storage as bytes (no link is made)."""
    storage = scan_photo_storage()
    if storage is None:
        raise PhotoUnavailable("KEPT_PHOTO_STORAGE_OFF")
    try:
        return await asyncio.wait_for(asyncio.to_thread(
            storage.read_scan_photo, key, expected_sha256=sha256, expected_size=int(size_bytes)),
            PHOTO_FETCH_TIMEOUT_SECONDS)
    except ObjectStorageError as exc:
        raise PhotoUnavailable("KEPT_PHOTO_UNAVAILABLE") from exc
    except asyncio.TimeoutError as exc:
        raise PhotoUnavailable("KEPT_PHOTO_TIMEOUT") from exc


async def candidate_photo_bytes(row: Any) -> bytes:
    """Kept scan photo first; the saved inventory photo if there is no kept one."""
    if row.get("kept_object_key"):
        try:
            return await read_kept_photo_bytes(row["kept_object_key"], row["kept_sha256"], row["kept_size_bytes"])
        except PhotoUnavailable:
            if not row.get("shopify_cdn_url"):
                raise
    if not row.get("shopify_cdn_url"):
        raise PhotoUnavailable("PHOTO_NOT_STORED")
    return await fetch_photo_bytes(row["shopify_cdn_url"])


def _live_settings(settings: Any) -> dict[str, Any]:
    return {
        "model": settings.recognition_model,
        "image_detail": getattr(settings, "recognition_image_detail", "high"),
        "max_output_tokens": getattr(settings, "recognition_max_output_tokens", 3000),
        "reasoning_effort": getattr(settings, "recognition_reasoning_effort", None),
        "fast_model": getattr(settings, "recognition_fast_model", None) or None,
    }


class BenchmarkOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_detail: Literal[IMAGE_DETAILS] | None = None  # type: ignore[valid-type]
    max_output_tokens: int | None = Field(default=None, ge=800, le=16_000)  # the range the live setting accepts
    # "unset" leaves the effort out of the request (the model's own level).
    reasoning_effort: Literal[(*REASONING_EFFORTS, "unset")] | None = None  # type: ignore[valid-type]
    model: str | None = Field(default=None, pattern=MODEL_NAME)
    fast_model: str | None = Field(default=None, pattern=MODEL_NAME)


class BenchmarkRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: Literal["RUN_VISION_BENCHMARK"]
    profile: str = Field(default="today", min_length=1, max_length=40)
    overrides: BenchmarkOverrides = Field(default_factory=BenchmarkOverrides)
    # Capped at MAX_PHOTOS below (a larger number is reduced, and the answer says so).
    limit: int = Field(default=10, ge=1)
    # Pin the exact photos so several profiles are compared on the same set.
    # More than MAX_PHOTOS ids are accepted only together with test_set.
    run_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=MAX_TEST_SET_PHOTOS)
    # Read only scans of the fixed test set (and allow up to 200 of them).
    test_set: Literal["v1"] | None = None
    concurrency: int = Field(default=2, ge=1, le=4)


def resolve_profile(name: str, overrides: BenchmarkOverrides, settings: Any) -> dict[str, Any]:
    if name not in PROFILES and name != "custom":
        raise HTTPException(422, f"Unknown profile {name!r}; choose from {', '.join([*PROFILES, 'custom'])}")
    profile = dict(PROFILES.get(name, PROFILES["today"]))
    if overrides.image_detail:
        profile["image_detail"] = overrides.image_detail
    if overrides.max_output_tokens:
        profile["max_output_tokens"] = overrides.max_output_tokens
    if overrides.reasoning_effort:
        profile["reasoning_effort"] = None if overrides.reasoning_effort == "unset" else overrides.reasoning_effort
    profile["model"] = overrides.model or settings.recognition_model
    profile["fast_model"] = overrides.fast_model or None
    return profile


@router.get("/profiles", dependencies=[Depends(require_platform_admin_request)])
async def benchmark_profiles() -> dict:
    """The named settings sets and what each changes. Reads nothing, costs nothing."""

    settings = get_settings()
    return jsonable_encoder({
        "profiles": [{"name": name, "settings": settings_set, "changes": PROFILE_DESCRIPTIONS.get(name, "")}
                     for name, settings_set in PROFILES.items()],
        "custom": "Name 'custom' starts from 'today'; anything in 'overrides' replaces that setting on any profile.",
        "overrides": {"image_detail": list(IMAGE_DETAILS), "max_output_tokens": "800-16000",
                      "reasoning_effort": [*REASONING_EFFORTS, "unset"], "model": "provider model name",
                      "fast_model": "optional quicker first-pass model"},
        "live_settings": _live_settings(settings),
        "max_photos": MAX_PHOTOS,
        "max_photos_fixed_test_set": MAX_TEST_SET_PHOTOS,
        "time_budget_seconds": TIME_BUDGET_SECONDS,
    })


@router.get("/candidates", dependencies=[Depends(require_platform_admin_request)])
async def benchmark_candidates(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = Query(default=20, ge=1, le=MAX_CANDIDATES),
) -> dict:
    """Seller-confirmed scans whose photo is still stored, newest first. Read-only."""

    rows = await _load_candidates(request, user, limit)
    candidates = [_candidate(row) for row in rows]
    per_game: dict[str, int] = {}
    for item in candidates:
        per_game[item["game"]] = per_game.get(item["game"], 0) + 1
    return jsonable_encoder({"count": len(candidates), "per_game": per_game, "candidates": candidates})


@router.post("/run", dependencies=[Depends(require_platform_admin_request)])
async def benchmark_run(
    payload: BenchmarkRun,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Read up to 20 confirmed scan photos with one settings profile (paid AI calls)."""

    ci = [name for name in CI_VARIABLES if str(os.environ.get(name, "")).strip()]
    if ci:
        raise HTTPException(409, f"The vision benchmark never runs in CI ({', '.join(ci)} is set).")
    settings = get_settings()
    api_key = str(getattr(settings, "openai_api_key", None) or "").strip()
    if not api_key:
        raise HTTPException(409, "The AI provider key is not configured on this service.")
    profile = resolve_profile(payload.profile, payload.overrides, settings)
    cap = MAX_TEST_SET_PHOTOS if payload.test_set else MAX_PHOTOS
    if payload.run_ids and len(payload.run_ids) > cap:
        raise HTTPException(422, f"At most {cap} scans can be named in one run.")
    requested = len(payload.run_ids) if payload.run_ids else payload.limit
    limit = min(requested, cap)
    if _RUN_LOCK.locked():
        raise HTTPException(409, "A vision benchmark is already running. Wait for it to finish.")
    async with _RUN_LOCK:
        return await _run(request, user, payload, profile, settings, api_key, requested, limit)


async def _run(request: Request, user: AuthenticatedUser, payload: BenchmarkRun, profile: dict[str, Any],
               settings: Any, api_key: str, requested: int, limit: int) -> dict:
    notes: list[str] = []
    if requested > limit:
        notes.append(f"Asked for {requested} photos; at most "
                     f"{MAX_TEST_SET_PHOTOS if payload.test_set else MAX_PHOTOS} are read per run.")
    rows = await _load_candidates(request, user, MAX_CANDIDATES if payload.run_ids else limit, payload.test_set)
    by_id = {str(row["run_id"]): row for row in rows}
    not_usable: list[str] = []
    if payload.run_ids:
        chosen = []
        for run_id in dict.fromkeys(str(value) for value in payload.run_ids):
            if run_id in by_id:
                chosen.append(by_id[run_id])
            else:
                not_usable.append(run_id)
        if not_usable:
            notes.append(f"{len(not_usable)} named scan(s) are not usable as ground truth and were left out.")
    else:
        chosen = rows[:limit]
    if not chosen:
        raise HTTPException(409, f"Test set {payload.test_set} has no usable scans (freeze it first)."
                            if payload.test_set else
                            "No confirmed scans with a stored photo are available to benchmark.")
    if len(chosen) < limit and not payload.run_ids:
        notes.append(f"Only {len(chosen)} usable confirmed scan(s) were found.")

    benchmark_id = uuid4()
    run_ids = [str(row["run_id"]) for row in chosen]
    # Written before any paid call: if the audit row cannot be written, nothing runs.
    await _audit(request, user, AUDIT_STARTED, benchmark_id, {
        "profile": payload.profile, "settings": profile, "photos_planned": len(chosen), "run_ids": run_ids,
        "test_set": payload.test_set})

    expected = {str(row["run_id"]): Expected(file=str(row["run_id"]), **{
        key: value for key, value in _candidate(row).items() if key in {"game", "card_number", "name", "language"}})
        for row in chosen}
    photo_rows = {str(row["run_id"]): row for row in chosen}
    vision = vision_settings(profile, api_key=api_key, fast_model_timeout=FAST_MODEL_TIMEOUT_SECONDS)
    slots = asyncio.Semaphore(payload.concurrency)
    http_client = provider_http_client()
    queue = list(run_ids)
    results: dict[str, dict[str, Any]] = {}
    durations: list[float] = []
    started = _now()
    deadline = started + TIME_BUDGET_SECONDS

    async def one(run_id: str) -> dict[str, Any]:
        item = expected[run_id]
        try:
            data = await candidate_photo_bytes(photo_rows[run_id])
            image = await asyncio.to_thread(photo_data_url_from_bytes, data)
        except PhotoUnavailable as exc:
            return {"file": run_id, "error": str(exc), "all_correct": False, "checks": {}}
        except (httpx.HTTPError, OSError, ValueError) as exc:
            return {"file": run_id, "error": f"PHOTO_UNREADABLE_{type(exc).__name__}",
                    "all_correct": False, "checks": {}}
        try:
            return await read_photo(item, image, settings=vision, http_client=http_client, slots=slots)
        except Exception as exc:  # noqa: BLE001 - one bad reading must not lose the others
            log.warning("RECOGNITION_BENCHMARK_READ_FAILED run_id=%s type=%s", run_id, type(exc).__name__)
            return {"file": run_id, "error": f"READ_FAILED_{type(exc).__name__}", "all_correct": False, "checks": {}}

    async def worker() -> None:
        while queue:
            estimate = statistics.fmean(durations) if durations else ESTIMATED_PHOTO_SECONDS
            if deadline - _now() < estimate:
                return
            run_id = queue.pop(0)
            began = _now()
            results[run_id] = await one(run_id)
            durations.append(_now() - began)

    await asyncio.gather(*(worker() for _ in range(payload.concurrency)))
    skipped = list(queue)
    if skipped:
        notes.append(f"Stopped at the {int(TIME_BUDGET_SECONDS)}-second budget: {len(results)} of "
                     f"{len(run_ids)} photos read, {len(skipped)} not read (not charged). "
                     "Run again with the skipped run_ids to finish the set.")
    photos = [{"run_id": run_id, **{key: value for key, value in results[run_id].items() if key != "file"}}
              for run_id in run_ids if run_id in results]
    summary = summarize([results[run_id] for run_id in run_ids if run_id in results])
    summary["wall_clock_ms"] = round((_now() - started) * 1000, 1)
    tokens = token_totals(list(results.values()))
    models = sorted({row["model"] for row in results.values() if row.get("model")})
    live = _live_settings(settings)
    report = {
        "benchmark_id": str(benchmark_id),
        "profile": payload.profile,
        "test_set": payload.test_set,
        "settings": profile,
        "models_used": models,
        "live_settings": live,
        "matches_live_settings": all(profile.get(key) == live.get(key) for key in live),
        "concurrency": payload.concurrency,
        "photos_requested": requested,
        "photos_planned": len(run_ids),
        "photos_read": len(results),
        "skipped_for_time": skipped,
        "not_usable_run_ids": not_usable,
        "run_ids": run_ids,
        "summary": summary,
        "tokens": tokens,
        "photos": photos,
        "notes": notes,
        "note": "Vision step only (the scan's AI reading). Database, matching and pictures are not included. "
                "Nothing was saved to scans or settings.",
    }
    try:
        await _audit(request, user, AUDIT_FINISHED, benchmark_id, {
            "profile": payload.profile, "settings": profile, "models_used": models,
            "photos_planned": len(run_ids), "photos_read": len(results), "skipped_for_time": len(skipped),
            "summary": summary, "tokens": tokens})
        report["audit_recorded"] = True
    except Exception as exc:  # noqa: BLE001 - the paid readings are still returned
        log.error("RECOGNITION_BENCHMARK_AUDIT_FAILED benchmark_id=%s type=%s", benchmark_id, type(exc).__name__)
        report["audit_recorded"] = False
    log.info("RECOGNITION_BENCHMARK_DONE benchmark_id=%s profile=%s read=%s skipped=%s",
             benchmark_id, payload.profile, len(results), len(skipped))
    return jsonable_encoder(report)
