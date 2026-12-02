"""Founder-only vision benchmark on confirmed past scans (2 Dec 2026).

The task-17c harness (``recognition_vision_benchmark``) measures how accurately
and how fast the scan's AI reading works with a given settings profile. To
choose faster settings it has to run on real card photos against the real
provider, and only the production service holds the provider key and the
stored scan photos. These routes run the same measurement there:

* ``GET  /api/v1/recognition/benchmark/profiles``   the profiles and what each changes;
* ``GET  /api/v1/recognition/benchmark/candidates`` confirmed scans usable as ground truth;
* ``POST /api/v1/recognition/benchmark/run``        measure one profile on up to 20 of them.

Ground truth
------------
A past scan counts only when the seller's latest answer on it is
``CONFIRMED_TOP`` or ``CORRECTED_BY_SEARCH`` (the selected catalogue card gives
game, printed number, name and language), and the exact photo the scan read is
still stored: the scanner saves the same bytes as an inventory photo, so
``media_assets.content_sha256`` equals ``recognition_runs.source_image_sha256``.
Saved photos are Shopify Files; the URL is read from the row or, when the row
has none yet, from Shopify (read-only ``node`` query). Nothing is written back.

Reads use the founder's own database access (row security applies, so only
scans of owners the founder belongs to are seen) in a read-only transaction.

What it never does
------------------
It never writes to recognition, media, inventory or settings tables and never
changes a setting: the profile is applied only to this measurement. It refuses
in CI, without the confirm word, while another benchmark runs (one at a time,
in this process; production is one process), and before the audit function
migration is applied. Each run calls the paid provider once per photo (twice
when a fast first-pass model is tried), at most 20 photos per call, within a
time budget of about 90 seconds; photos that cannot start in time are not sent
and are listed as not run.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .recognition_games import SYSTEM_BY_GAME
from .recognition_vision_benchmark import (
    PROFILE_DESCRIPTIONS,
    PROFILES,
    BenchmarkRefused,
    Expected,
    measure,
    photo_data_url_from_bytes,
    profile_settings,
)
from .settings import get_settings

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/recognition/benchmark",
    tags=["recognition-benchmark"],
    dependencies=[Depends(require_platform_admin_request)],
)

CONFIRM_WORD = "RUN_VISION_BENCHMARK"
MAX_PHOTOS_PER_RUN = 20
MAX_CANDIDATES = 200
TIME_BUDGET_SECONDS = 90.0
# A photo is only sent if this much of the budget is left (one reading took
# 15-16.5 s on 29 Nov and 2 Dec 2026).
EXPECTED_SECONDS_PER_PHOTO = 20.0
DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 4
PHOTO_LOAD_SECONDS = 20.0
PHOTO_MAX_BYTES = 12_000_000
PHOTO_HOSTS = frozenset({"cdn.shopify.com"})
GROUND_TRUTH_OUTCOMES = ("CONFIRMED_TOP", "CORRECTED_BY_SEARCH")
CI_VARIABLES = ("CI", "GITHUB_ACTIONS")
AUDIT_STARTED = "RECOGNITION_BENCHMARK_STARTED"
AUDIT_FINISHED = "RECOGNITION_BENCHMARK_FINISHED"

# One benchmark at a time in this process.
_run_lock = asyncio.Lock()

CANDIDATES_SQL = """
with latest as (
    select distinct on (f.run_id) f.run_id,f.outcome,f.selected_catalogue_id,f.created_at
    from tcg.recognition_feedback f
    order by f.run_id,f.created_at desc,f.id desc
)
select r.id as run_id,r.source_image_sha256,l.outcome,l.created_at as confirmed_at,
       p.id as catalogue_id,p.game,p.card_number,p.name,p.language,
       photo.shopify_cdn_url,photo.shopify_file_gid
from latest l
join tcg.recognition_runs r on r.id=l.run_id
join tcg.catalogue_products p on p.id=l.selected_catalogue_id
join lateral (
    select m.shopify_cdn_url,m.shopify_file_gid
    from tcg.media_assets m
    where m.owner_id=r.owner_id
      and m.content_sha256=r.source_image_sha256
      and m.scope='INVENTORY_ITEM' and m.media_kind='IMAGE'
      and m.source_type in ('CONSIGNOR_UPLOAD','FOUNDER_UPLOAD')
      and m.source_status='ACTIVE' and m.revoked_at is null
      and m.approval_status<>'REJECTED'
      and m.shopify_file_status<>'FAILED'
      and (m.shopify_cdn_url is not null or m.shopify_file_gid is not null)
    order by m.created_at desc,m.id
    limit 1
) photo on true
where l.outcome=any($1::text[])
  and r.source_image_sha256 is not null
  and p.product_type='CARD'
  and p.game=any($2::text[])
  and nullif(btrim(p.card_number),'') is not null
  and nullif(btrim(p.name),'') is not null
  and ($4::uuid[] is null or r.id=any($4::uuid[]))
order by l.created_at desc,r.id
limit $3
"""


class BenchmarkRun(BaseModel):
    confirm: str
    profile: str = "today"
    overrides: dict[str, Any] = Field(default_factory=dict)
    limit: int = Field(default=MAX_PHOTOS_PER_RUN, ge=1, le=1000)
    # The same scans for every profile: pass the run_ids the first run returned.
    run_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=MAX_PHOTOS_PER_RUN)
    concurrency: int = Field(default=DEFAULT_CONCURRENCY, ge=1, le=MAX_CONCURRENCY)


def _clean(value: Any) -> str:
    return str(value or "").strip()


async def load_candidates(connection: Any, *, limit: int, run_ids: list[UUID] | None = None) -> list[dict[str, Any]]:
    """Confirmed scans with a stored photo and a known card, newest first, one per photo."""
    rows = await connection.fetch(CANDIDATES_SQL, list(GROUND_TRUTH_OUTCOMES), sorted(SYSTEM_BY_GAME),
                                  min(limit * 2, MAX_CANDIDATES * 2), run_ids)
    seen: set[str] = set()
    result = []
    for row in rows:
        digest = _clean(row["source_image_sha256"]).casefold()
        if not digest or digest in seen:
            continue  # the same photo scanned twice is one test case
        seen.add(digest)
        result.append(dict(row))
        if len(result) >= limit:
            break
    return result


def _public_candidate(row: dict[str, Any]) -> dict[str, Any]:
    language = _clean(row["language"])
    return {
        "run_id": row["run_id"],
        "catalogue_id": row["catalogue_id"],
        "outcome": row["outcome"],
        "confirmed_at": row["confirmed_at"],
        "game": row["game"],
        "card_number": row["card_number"],
        "name": row["name"],
        "language": language or None,
    }


def _expected(row: dict[str, Any]) -> Expected:
    language = _clean(row["language"])
    return Expected(str(row["run_id"]), _clean(row["game"]), _clean(row["card_number"]), _clean(row["name"]),
                    "" if language.casefold() in {"", "unknown"} else language)


def _allowed_photo_url(url: Any) -> bool:
    if not isinstance(url, str) or not 0 < len(url) <= 8192:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname in PHOTO_HOSTS and parts.username is None
            and parts.password is None and parts.port in (None, 443))


async def _shopify_file_url(file_gid: str) -> str | None:
    """Read-only Shopify lookup of a saved photo's URL. Nothing is stored."""
    from .shopify_client import ShopifyAdminClient

    settings = get_settings()
    if not all((settings.shopify_shop_domain, settings.shopify_client_id, settings.shopify_client_secret)):
        return None
    client = ShopifyAdminClient(shop_domain=settings.shopify_shop_domain, client_id=settings.shopify_client_id,
                                client_secret=settings.shopify_client_secret,
                                api_version=settings.shopify_api_version)
    node = await client.get_file(file_gid)
    if node.get("fileStatus") != "READY":
        return None
    return ((node.get("image") or {}).get("url")) or None


async def _download_photo(url: str) -> bytes | None:
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0), follow_redirects=False) as client:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                return None
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > PHOTO_MAX_BYTES:
                    return None
            return bytes(data)


async def _load_photo(row: dict[str, Any]) -> tuple[str | None, bool | None]:
    """The scan photo as the scanner sends it, and whether its bytes equal the scanned ones."""
    url = row.get("shopify_cdn_url")
    if not _allowed_photo_url(url) and row.get("shopify_file_gid"):
        url = await _shopify_file_url(str(row["shopify_file_gid"]))
    if not _allowed_photo_url(url):
        return None, None
    data = await _download_photo(url)
    if not data:
        return None, None
    matches = hashlib.sha256(data).hexdigest() == _clean(row["source_image_sha256"]).casefold()
    try:
        return await asyncio.to_thread(photo_data_url_from_bytes, data), matches
    except Exception:  # noqa: BLE001 - an unreadable picture is reported, not raised
        return None, None


async def _load_photos(rows: list[dict[str, Any]]) -> dict[str, tuple[str | None, bool | None]]:
    slots = asyncio.Semaphore(4)

    async def one(row: dict[str, Any]) -> tuple[str, tuple[str | None, bool | None]]:
        async with slots:
            try:
                return str(row["run_id"]), await asyncio.wait_for(_load_photo(row), PHOTO_LOAD_SECONDS)
            except Exception as exc:  # noqa: BLE001 - one missing photo must not stop the run
                log.warning("RECOGNITION_BENCHMARK_PHOTO_UNAVAILABLE type=%s", type(exc).__name__)
                return str(row["run_id"]), (None, None)

    return dict(await asyncio.gather(*(one(row) for row in rows)))


def _provider_http_client() -> Any:
    """None means the vision adapter's shared client (production). Tests replace this."""
    return None


def _refuse_in_ci(environ: Any = None) -> None:
    environ = os.environ if environ is None else environ
    found = [name for name in CI_VARIABLES if _clean(environ.get(name))]
    if found:
        raise HTTPException(409, f"The vision benchmark never runs in CI ({', '.join(found)} is set).")


async def _audit(request: Request, user: AuthenticatedUser, benchmark_id: UUID, action: str,
                 values: dict[str, Any]) -> None:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await connection.fetchval("select tcg.record_recognition_benchmark_audit($1,$2,$3,$4::jsonb)",
                                  request.state.request_id, benchmark_id, action,
                                  jsonable_encoder(values))


@router.get("/profiles")
async def benchmark_profiles() -> dict:
    """The settings profiles a benchmark run can use and what each changes. Reads nothing."""
    settings = get_settings()
    return jsonable_encoder({
        "profiles": [
            {"name": name, "settings": {**values, "model": settings.recognition_model},
             "changes": PROFILE_DESCRIPTIONS[name]}
            for name, values in PROFILES.items()
        ] + [{"name": "custom", "settings": None, "changes": PROFILE_DESCRIPTIONS["custom"]}],
        "server_settings": {
            "model": settings.recognition_model,
            "image_detail": getattr(settings, "recognition_image_detail", None),
            "max_output_tokens": getattr(settings, "recognition_max_output_tokens", None),
            "reasoning_effort": getattr(settings, "recognition_reasoning_effort", None),
            "fast_model": getattr(settings, "recognition_fast_model", None),
        },
        "max_photos_per_run": MAX_PHOTOS_PER_RUN,
        "time_budget_seconds": TIME_BUDGET_SECONDS,
        "confirm_word": CONFIRM_WORD,
    })


@router.get("/candidates")
async def benchmark_candidates(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    limit: int = Query(default=MAX_PHOTOS_PER_RUN, ge=1, le=MAX_CANDIDATES),
) -> dict:
    """Confirmed past scans usable as ground truth, newest first. Read-only; no photos."""
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        rows = await load_candidates(connection, limit=limit)
    by_game: dict[str, int] = {}
    for row in rows:
        by_game[row["game"]] = by_game.get(row["game"], 0) + 1
    return jsonable_encoder({
        "candidates": [_public_candidate(row) for row in rows],
        "count": len(rows),
        "count_by_game": dict(sorted(by_game.items())),
        "ground_truth": "Seller's latest answer is CONFIRMED_TOP or CORRECTED_BY_SEARCH, the scanned photo is "
                        "still stored and the selected card has a game, printed number and name.",
    })


@router.post("/run")
async def run_benchmark(
    payload: BenchmarkRun,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
) -> dict:
    """Measure one settings profile on confirmed past scans. Changes no setting; writes only an audit row."""
    if payload.confirm != CONFIRM_WORD:
        raise HTTPException(422, f"Type {CONFIRM_WORD} in confirm to run the paid vision benchmark.")
    _refuse_in_ci()
    settings = get_settings()
    if not _clean(settings.openai_api_key):
        raise HTTPException(409, "The vision provider key is not configured on this server.")
    try:
        profile = profile_settings(payload.profile, model=settings.recognition_model, overrides=payload.overrides)
    except BenchmarkRefused as exc:
        raise HTTPException(422, str(exc)) from None
    requested = min(payload.limit, MAX_PHOTOS_PER_RUN, len(payload.run_ids or ()) or MAX_PHOTOS_PER_RUN)
    if _run_lock.locked():
        raise HTTPException(409, "Another vision benchmark is running. Wait for it to finish.")
    async with _run_lock:
        return await _run_locked(payload, request, user, profile, requested, settings)


async def _run_locked(payload: BenchmarkRun, request: Request, user: AuthenticatedUser,
                      profile: dict[str, Any], requested: int, settings: Any) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        rows = await load_candidates(connection, limit=requested, run_ids=payload.run_ids)
    if not rows:
        raise HTTPException(409, "No confirmed scan with a stored photo is available to measure.")
    missing_ids = sorted({str(i) for i in payload.run_ids or []} - {str(row["run_id"]) for row in rows})

    benchmark_id = uuid4()
    started_values = {"profile": payload.profile, "settings": profile, "photos_requested": len(rows),
                      "concurrency": payload.concurrency}
    try:
        await _audit(request, user, benchmark_id, AUDIT_STARTED, started_values)
    except asyncpg.UndefinedFunctionError:
        raise HTTPException(503, "The benchmark audit migration (20261202200000) is not applied yet. "
                                 "Nothing was sent to the provider.") from None
    except asyncpg.InsufficientPrivilegeError:
        raise HTTPException(403, "Platform administrator access required") from None

    photos = await _load_photos(rows)
    by_id = {str(row["run_id"]): row for row in rows}

    async def load(item: Expected) -> str | None:
        return photos.get(item.file, (None, None))[0]

    deadline = time.monotonic() + TIME_BUDGET_SECONDS

    def may_start() -> bool:
        return deadline - time.monotonic() >= EXPECTED_SECONDS_PER_PHOTO

    try:
        result = await measure([_expected(row) for row in rows], load, profile,
                               http_client=_provider_http_client(),
                               api_key=_clean(settings.openai_api_key), concurrency=payload.concurrency,
                               fast_model_timeout=float(settings.recognition_fast_model_timeout_seconds),
                               may_start=may_start)
    except Exception as exc:
        log.error("RECOGNITION_BENCHMARK_FAILED benchmark_id=%s type=%s", benchmark_id, type(exc).__name__)
        try:
            await _audit(request, user, benchmark_id, AUDIT_FINISHED,
                         {**started_values, "status": "FAILED", "error": type(exc).__name__})
        except Exception:  # noqa: BLE001
            log.error("RECOGNITION_BENCHMARK_AUDIT_FAILED benchmark_id=%s", benchmark_id)
        raise HTTPException(502, "The benchmark stopped before finishing. Nothing was changed.") from None

    for row in result["photos"]:
        source = by_id[row["file"]]
        row["run_id"] = row["file"]
        row["catalogue_id"] = source["catalogue_id"]
        row["outcome"] = source["outcome"]
        row["photo_matches_scan"] = photos.get(row["file"], (None, None))[1]
    ran = len(result["photos"])
    not_run = result["not_run"]
    if not_run:
        message = (f"Measured {ran} of {len(rows)} photos: the rest could not start within the "
                   f"{int(TIME_BUDGET_SECONDS)} s budget. Run again with the not_run ids to finish the set.")
    elif len(rows) < requested:
        message = f"Measured {ran} photos; only {len(rows)} confirmed scans with a stored photo were available."
    else:
        message = f"Measured {ran} photos."
    summary = result["summary"]
    audit_ok = True
    try:
        await _audit(request, user, benchmark_id, AUDIT_FINISHED, {
            **started_values, "status": "DONE", "photos_measured": ran, "photos_not_run": len(not_run),
            "summary": summary})
    except Exception as exc:  # noqa: BLE001 - the provider was already paid; return the measurement
        audit_ok = False
        log.error("RECOGNITION_BENCHMARK_AUDIT_FAILED benchmark_id=%s type=%s", benchmark_id, type(exc).__name__)
    return jsonable_encoder({
        "benchmark_id": benchmark_id,
        "profile": payload.profile,
        "settings": profile,
        "models_used": sorted({row["model"] for row in result["photos"] if row.get("model")}),
        "concurrency": payload.concurrency,
        "time_budget_seconds": TIME_BUDGET_SECONDS,
        "requested": requested,
        "limit_capped": payload.limit > MAX_PHOTOS_PER_RUN,
        "available": len(rows),
        "measured": ran,
        "not_run": not_run,
        "run_ids_not_available": missing_ids,
        "message": message,
        "summary": summary,
        "photos": result["photos"],
        "audit_recorded": audit_ok,
        "note": "Vision step only (the scan's AI reading). No setting was changed and nothing was written "
                "except the audit row.",
    })
