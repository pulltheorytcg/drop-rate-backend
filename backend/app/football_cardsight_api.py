"""Routes for football pictures and prices from CardSight (football_cardsight_live.py).

* ``GET /api/v1/catalogue-browser/football-live-picture?key=x:...&size=grid|detail``: the picture
  of exactly this checklist card, through our server (the phone never talks to CardSight and the
  key never leaves the server). A tile asks only when it scrolls into view. Any miss is a 404, so
  the app keeps its placeholder; a passing fault is a 502 with Retry-After.
* ``GET /api/v1/catalogue-browser/football-live-price?key=x:...[&parallel=..&print_run=..]``: one
  figure for the card being viewed, only where no Drop Rate price is on file. Collector and
  seller screens get the figure alone; founders also get the basis.
* Founder: ``GET /api/v1/founder/football-cardsight/status`` and
  ``POST /api/v1/founder/football-cardsight/purge-all`` (confirm ``DELETE_ALL_CARDSIGHT_CACHE``):
  deletes every cached CardSight row and empties memory (subscription end).

Nothing here writes anything except the short-lived cache table through its own functions.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from . import football_cardsight_live as live
from .auth import AuthenticatedUser, require_user
from .db import user_connection

log = logging.getLogger(__name__)
router = APIRouter(tags=["football-cardsight"])
PURGE_CONFIRM = "DELETE_ALL_CARDSIGHT_CACHE"
PURGE_LOOP_SECONDS = 1800


async def _record(connection, key: str) -> dict | None:
    from . import r2_first_service
    if not re.fullmatch(r"x:[a-f0-9]{64}", key or ""):
        return None
    item = await r2_first_service.resolve(connection, key)
    return dict(item) if item and item.get("provider") == live.PROVIDER else None


def _picture_response(data: bytes, content_type: str) -> Response:
    return Response(data, media_type=content_type, headers={
        "Content-Disposition": "inline", "Cache-Control": "private, max-age=86400",
        "Vary": "Authorization", "X-Content-Type-Options": "nosniff", "X-Drop-Rate-Image": "REFERENCE_ONLY"})


async def picture_for(connection, record: dict, *, parallel=None, print_run=None) -> Response:
    """The picture answer for one of our checklist cards (and a copy's parallel)."""
    config = live.LiveConfig.from_env()
    card, _ = live.our_card(record, parallel=parallel, print_run=print_run)
    if card is None or not (config.pictures and config.api_key):
        raise HTTPException(404, "Reference artwork not available")
    data, kind, retry_after = await live.shared().picture(config, card, live.PgCacheStore(connection))
    if data is None:
        if retry_after:
            raise HTTPException(502, "Reference artwork could not load", headers={"Retry-After": str(retry_after)})
        raise HTTPException(404, "Reference artwork not available")
    return _picture_response(data, kind)


@router.get("/api/v1/catalogue-browser/football-live-picture")
async def football_live_picture(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                                key: Annotated[str, Query(max_length=80)],
                                size: Literal["grid", "detail"] = "detail"):
    config = live.LiveConfig.from_env()
    if not config.pictures or (size == "grid" and not config.grid_pictures) or not config.api_key:
        raise HTTPException(404, "Reference artwork not available")   # no call is made
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        record = await _record(connection, key)
        if record is None:
            raise HTTPException(404, "Reference artwork not available")
        return await picture_for(connection, record)


def price_answer(result: dict, *, founder: bool, config: live.LiveConfig) -> dict:
    """Collector and seller screens: the figure only. Founders: the basis too (PRICING_RULES)."""
    if result.get("status") != "READY" or not isinstance(result.get("price_gbp_minor"), int):
        answer = {"status": "NO_PRICE"}
        if founder:
            answer["reason"] = str(result.get("reason") or result.get("status") or "")
        return answer
    answer = {"status": "READY", "price_minor": result["price_gbp_minor"], "currency": "GBP",
              "display": config.price_display}
    if founder:
        answer["basis"] = {"source": live.SOURCE, "method": "FOOTBALL_CARDSIGHT_LIVE_V1",
                           "listing_type": result.get("listing_type"), "listings": result.get("count"),
                           "window_days": config.price_window_days, "converted_from": config.price_currency,
                           "fx": "ECB", "use": "DISPLAY_ONLY_NOT_A_MARKET_PRICE"}
    return answer


@router.get("/api/v1/catalogue-browser/football-live-price")
async def football_live_price(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                              key: Annotated[str, Query(max_length=80)],
                              parallel: Annotated[str, Query(max_length=120)] = "",
                              print_run: Annotated[str, Query(max_length=12)] = ""):
    from .access_control import current_access_context, is_founder
    config = live.LiveConfig.from_env()
    if not config.prices or not config.api_key:
        return {"status": "NO_PRICE"}   # switched off: no call, the screen is unchanged
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        founder = is_founder(await current_access_context(connection))
        record = await _record(connection, key)
        if record is None:
            raise HTTPException(404, "Football checklist reference not found")
        if live.has_stored_price(record):
            return {"status": "STORED_PRICE"}   # a Drop Rate price on file always wins
        card, reason = live.our_card(record, parallel=parallel or None, print_run=print_run or None)
        if card is None:
            return price_answer({"status": "NO_MATCH", "reason": reason}, founder=founder, config=config)
        result = await live.shared().price(config, card, live.PgCacheStore(connection))
    return price_answer(result, founder=founder, config=config)


class PurgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: str


async def _require_founder(connection) -> None:
    from .access_control import current_access_context, is_founder
    if not is_founder(await current_access_context(connection)):
        raise HTTPException(403, "Founder access required")


@router.get("/api/v1/founder/football-cardsight/status")
async def football_cardsight_status(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]):
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await _require_founder(connection)
        try:
            stored = await connection.fetchval("select tcg_private.football_cardsight_cache_stats()")
        except Exception as exc:  # noqa: BLE001 - migration not applied yet
            log.warning("FOOTBALL_CARDSIGHT_CACHE_STATS_FAILED type=%s", type(exc).__name__)
            stored = None
    return {"live": live.shared().status(), "stored": stored}


@router.post("/api/v1/founder/football-cardsight/purge-all")
async def football_cardsight_purge_all(payload: PurgeRequest, request: Request,
                                       user: Annotated[AuthenticatedUser, Depends(require_user)]):
    if payload.confirm != PURGE_CONFIRM:
        raise HTTPException(422, "Confirmation required: " + PURGE_CONFIRM)
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await _require_founder(connection)
        deleted = await connection.fetchval("select tcg_private.football_cardsight_cache_purge_all($1)",
                                            PURGE_CONFIRM)
    live.shared().clear()
    log.warning("FOOTBALL_CARDSIGHT_CACHE_PURGED_ALL rows=%s", deleted)
    return {"deleted_rows": deleted, "memory_cleared": True}


async def run_cache_purge_loop(pool, actor, *, interval: float = PURGE_LOOP_SECONDS) -> None:
    """Every 30 minutes: expired stored rows deleted, expired memory entries dropped."""
    from uuid import UUID
    warned = False
    config = live.LiveConfig.from_env()
    # One line at boot so the switches and the key's presence (never its value) show in the logs.
    log.info("FOOTBALL_CARDSIGHT_LIVE pictures=%s grid=%s prices=%s key_set=%s", config.pictures,
             config.grid_pictures, config.prices, bool(config.api_key))
    while True:
        try:
            live.purge_memory()
            if actor:
                async with user_connection(pool, UUID(str(actor)), "football-cardsight-purge") as connection:
                    removed = await connection.fetchval(
                        "select tcg_private.football_cardsight_cache_purge_expired(5000)")
                if removed:
                    log.info("FOOTBALL_CARDSIGHT_CACHE_PURGED rows=%s", removed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - migration missing or a passing fault; try again later
            (log.info if warned else log.warning)("FOOTBALL_CARDSIGHT_CACHE_PURGE_FAILED type=%s", type(exc).__name__)
            warned = True
        await asyncio.sleep(interval)


async def inventory_reference(connection, catalogue_id) -> tuple[dict, str | None, int | None] | None:
    """(checklist record, the copy's parallel, its print run) for a seller's football card linked to
    our checklist, when the copy's player and number are that card's; else None. Read only."""
    import json
    from .football_checklist_api import LINKED_SQL, _plain
    if not catalogue_id:
        return None
    row = await connection.fetchrow(LINKED_SQL, [catalogue_id])
    if row is None:
        return None
    sports = row["sports_card"]
    sports = json.loads(sports) if isinstance(sports, str) else (sports or {})
    record = await _record(connection, row["reference_key"])
    reference = (record or {}).get("sports_card") or {}
    if record is None or not isinstance(sports, dict) or any(
            not _plain(sports.get(field)) or _plain(sports.get(field)) != _plain(reference.get(field))
            for field in ("subject_name", "card_number")):
        return None
    parallel = sports.get("parallel")
    run = sports.get("print_run")
    return record, (None if live.parallel_key(parallel) is None else str(parallel)), run


async def inventory_picture(connection, catalogue_id) -> Response | None:
    """The owner item screen's picture for a football copy with no checklist picture, or None."""
    config = live.LiveConfig.from_env()
    if not (config.pictures and config.api_key):
        return None
    found = await inventory_reference(connection, catalogue_id)
    if found is None:
        return None
    record, parallel, run = found
    return await picture_for(connection, record, parallel=parallel, print_run=run)
