"""eBay UK asking prices for exact comic and manga editions, kept for the catalogue (6 Dec 2026).

Comics and manga have had no price since the UK sold feed stopped (1 Nov 2026). The owner's rule
is eBay first, then Cardmarket, nothing paid, and Cardmarket does not carry books. The book listing
context (book_ebay_context) already finds active eBay UK fixed-price listings for an exact ISBN and
checks each one (the ISBN on the listing, binding, language, no lots, no signed or graded copies);
it keeps nothing. This module runs that same look-up for catalogue editions, stock first, and keeps
the result in tcg.book_asking_prices: the lowest, middle and highest of up to three exact listings.

These are ASKING prices. They are labelled "eBay asking, not sold" wherever they are shown and are
never written to the sold snapshots.

Budget (lead decision, 6 Dec 2026): the new price lines share at most 500 eBay calls a day
(ebay_call_ledger.NEW_LINE_DAILY_CAP); each call is charged to the shared ledger before it is made.

Founder only:
    GET  /api/v1/founder/book-asking/report    dry run: editions with an ISBN, stock first, how many
                                               are due, calls left today. Changes nothing.
    POST /api/v1/founder/book-asking/run       {"confirm": "RUN_BOOK_ASKING", "limit": 1..50}: looks
                                               up the next due editions and saves each result.

Automatic pass (19 Dec 2026): until now a price was only looked up when a founder pressed run, so the
one price found on 6 Dec lapsed after its week and no book showed a price. ``auto_pass`` does the same
look-up from the catalogue maintenance pass: the same queue (stock first), the same checks, the same
table, the same shared 500-call day. Off unless TCG_BOOK_ASKING_AUTO_ENABLED is true. It adds no new
source, rule or figure; an edition with no exact listing stays without a price.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .book_ebay_context import BookListingContextService, edition_target
from .database_capacity import operator_bulk_hold_requested
from .db import user_connection
from .ebay_call_ledger import (BOOK_ASKING_JOB, NEW_LINE_DAILY_CAP, NEW_LINE_JOBS, NEW_LINES_USED_TODAY_SQL,
                               ledger_hook)
from .ebay_official_client import EbayOfficialClient

log = logging.getLogger(__name__)

CONFIRMATION = "RUN_BOOK_ASKING"
MAX_RUN = 50
FOUND_DAYS = 7          # an asking price found is looked up again after a week
NOT_FOUND_DAYS = 14     # an edition with no exact listing is tried again after two weeks
# Calls one edition can use at most (one search plus item details; book_ebay_context.MAX_LOOKUP_CALLS).
CALLS_PER_EDITION = 7
STOP_REASONS = {"DAILY_CALL_LIMIT", "CALL_LEDGER_REQUIRED", "CALL_LEDGER_UNAVAILABLE", "PROVIDER_ACCESS_REQUIRED",
                "PROVIDER_RATE_LIMIT", "PROVIDER_UNAVAILABLE", "CREDENTIALS_REQUIRED"}

AUTO_FLAG = "TCG_BOOK_ASKING_AUTO_ENABLED"
AUTO_MAX_EDITIONS = 60       # one maintenance pass looks up at most this many editions
AUTO_TIMEOUT_SECONDS = 300   # and gives the rest of the pass its turn after five minutes
# Editions whose look-up ended in nothing that can be saved (for example BUSY) are left until the
# next UTC day in this process, so one stubborn edition cannot use the day's calls by itself.
_auto_unconcluded: dict[str, Any] = {}

EDITIONS_SQL = """select b.*,p.product_type,p.language,p.identity_key,
    pr.identity_status as profile_status,pr.release_date as profile_release_date,
    exists(select 1 from tcg.inventory_items i where i.catalogue_id=p.id
           and i.status not in ('SOLD','WITHDRAWN')) as in_stock,
    a.expires_at as asking_expires_at
  from tcg.catalogue_products p
  join tcg.comic_printing_details b on b.catalogue_id=p.id
  join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
    and pr.system_code=b.system_code and pr.collectible_type='COMIC'
  left join tcg.book_asking_prices a on a.catalogue_id=p.id
  where p.product_type='COMIC'
    and (pr.release_date<=current_date or
      (pr.release_date is null and b.release_year<extract(year from current_date)))
  order by in_stock desc, p.id"""
SAVE_SQL = """insert into tcg.book_asking_prices(catalogue_id,isbn,status,item_count,asking_low_minor,
    asking_median_minor,asking_high_minor,listings,checked_at,expires_at)
values($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10)
on conflict (catalogue_id) do update set isbn=excluded.isbn,status=excluded.status,
  item_count=excluded.item_count,asking_low_minor=excluded.asking_low_minor,
  asking_median_minor=excluded.asking_median_minor,asking_high_minor=excluded.asking_high_minor,
  listings=excluded.listings,checked_at=excluded.checked_at,expires_at=excluded.expires_at"""


def plan(rows: list[dict[str, Any]], *, now: datetime) -> dict[str, Any]:
    """Editions that can be looked up (a checked ISBN edition), stock first, and which are due."""
    editions, skipped = [], 0
    for row in rows:
        target = edition_target(row)
        if target is None:
            skipped += 1
            continue
        due = row.get("asking_expires_at") is None or row["asking_expires_at"] <= now
        editions.append({"target": target, "in_stock": bool(row.get("in_stock")), "due": due})
    due = [e for e in editions if e["due"]]
    return {"editions": len(editions), "not_lookup_ready": skipped,
            "in_stock": sum(1 for e in editions if e["in_stock"]),
            "due": len(due), "due_in_stock": sum(1 for e in due if e["in_stock"]), "queue": due}


def stored(result: dict[str, Any], target: Any, *, now: datetime) -> tuple | None:
    """The row to save for one look-up, or None when nothing can be concluded (budget, provider)."""
    if result.get("status") == "AVAILABLE" and result.get("items"):
        prices = sorted(int(item["price_minor"]) for item in result["items"] if int(item.get("price_minor") or 0) > 0)
        if not prices:
            return None
        listings = [{"price_minor": int(item["price_minor"]), "url": item.get("url"),
                     "title": str(item.get("title") or "")[:200]} for item in result["items"]][:10]
        return (target.catalogue_id, target.isbn, "AVAILABLE", len(prices), prices[0], int(median(prices)),
                prices[-1], json.dumps(listings), now, now + timedelta(days=FOUND_DAYS))
    if result.get("status") == "UNAVAILABLE" and result.get("reason") == "NO_EXACT_ACTIVE_LISTINGS":
        return (target.catalogue_id, target.isbn, "NO_EXACT_LISTINGS", 0, None, None, None, "[]", now,
                now + timedelta(days=NOT_FOUND_DAYS))
    return None


router = APIRouter(prefix="/api/v1/founder/book-asking", tags=["catalogue"],
                   dependencies=[Depends(require_platform_admin_request)])


async def _read(request: Request, user: AuthenticatedUser) -> tuple[list[dict[str, Any]], int]:
    request_id = getattr(request.state, "request_id", None) or f"book-asking:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(EDITIONS_SQL)]
        used = int(await connection.fetchval(NEW_LINES_USED_TODAY_SQL, sorted(NEW_LINE_JOBS)))
    return rows, used


def _summary(planned: dict[str, Any], used: int) -> dict[str, Any]:
    left = max(0, NEW_LINE_DAILY_CAP - used)
    return {"editions_with_isbn": planned["editions"], "not_lookup_ready": planned["not_lookup_ready"],
            "in_stock": planned["in_stock"], "due": planned["due"], "due_in_stock": planned["due_in_stock"],
            "calls_used_today": used, "daily_cap": NEW_LINE_DAILY_CAP, "calls_left_today": left,
            "editions_possible_today": left // CALLS_PER_EDITION,
            "next": [{"catalogue_id": e["target"].catalogue_id, "title": e["target"].title,
                      "volume": e["target"].volume, "in_stock": e["in_stock"]} for e in planned["queue"][:10]]}


@router.get("/report")
async def book_asking_report(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Dry run: what would be looked up, in which order, within today's calls. Changes nothing."""
    rows, used = await _read(request, user)
    return {"mode": "DRY_RUN", **_summary(plan(rows, now=datetime.now(timezone.utc)), used),
            "apply": {"confirm": CONFIRMATION, "max_per_run": MAX_RUN},
            "note": "Nothing was changed. Each look-up uses up to 7 eBay calls, charged to the shared daily "
                    "allowance; prices kept are eBay asking prices, never sold prices."}


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["RUN_BOOK_ASKING"]
    limit: int = Field(default=10, ge=1, le=MAX_RUN)


def _service(settings: Any, actor: str, pool: Any) -> BookListingContextService:
    service = BookListingContextService(None, daily_call_limit=NEW_LINE_DAILY_CAP,
                                        ledger=ledger_hook(BOOK_ASKING_JOB, actor, pool=pool))
    if settings.ebay_client_id and settings.ebay_client_secret and settings.ebay_marketplace_id == "EBAY_GB":
        service.client = EbayOfficialClient(client_id=settings.ebay_client_id,
            client_secret=settings.ebay_client_secret, marketplace_id="EBAY_GB", timeout_seconds=8,
            before_browse_request=service.reserve_call)
    return service


@router.post("/run")
async def book_asking_run(payload: RunRequest, request: Request,
                          user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Look up the next due editions (stock first) and save each result. Stops when the day's calls run out."""
    now = datetime.now(timezone.utc)
    rows, used = await _read(request, user)
    planned = plan(rows, now=now)
    settings = request.app.state.settings
    if not (settings.ebay_client_id and settings.ebay_client_secret and settings.ebay_marketplace_id == "EBAY_GB"):
        raise HTTPException(503, "eBay UK is not configured on the server.")
    # Calls are charged as the signed-in founder, like every other founder-started eBay look-up.
    service = _service(settings, str(user.user_id), request.app.state.db_pool)
    results, stopped = [], None
    for edition in planned["queue"][:payload.limit]:
        target = edition["target"]
        result = await service.get(target)
        row = stored(result, target, now=datetime.now(timezone.utc))
        if row is None:
            stopped = result.get("reason") or "NOT_CONCLUDED"
            if stopped in STOP_REASONS:
                break
            results.append({"catalogue_id": target.catalogue_id, "title": target.title, "status": "NOT_SAVED",
                            "reason": stopped})
            stopped = None
            continue
        request_id = getattr(request.state, "request_id", None) or f"book-asking-run:{uuid4()}"
        async with user_connection(request.app.state.db_pool, user.user_id, request_id) as connection:
            await require_platform_admin(connection)
            await connection.execute(SAVE_SQL, *row)
        results.append({"catalogue_id": target.catalogue_id, "title": target.title, "volume": target.volume,
                        "status": row[2], "asking_median_minor": row[5], "listings": row[3]})
    log.info("BOOK_ASKING_RUN saved=%s stopped=%s actor=%s", len(results), stopped, user.user_id)
    _, used_after = await _read(request, user)
    return {"mode": "APPLIED", "saved": sum(1 for r in results if r["status"] != "NOT_SAVED"),
            "found": sum(1 for r in results if r["status"] == "AVAILABLE"), "stopped": stopped,
            "results": results, "calls_used_today": used_after, "daily_cap": NEW_LINE_DAILY_CAP}


def auto_enabled() -> bool:
    return os.getenv(AUTO_FLAG, "false").strip().lower() in {"1", "true", "yes"}


async def _auto(pool: Any, settings: Any, actor: Any, service: Any, clock: Any) -> dict:
    async def read() -> tuple[list[dict[str, Any]], int]:
        async with user_connection(pool, actor, f"book-asking-auto:{uuid4()}", readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            return ([dict(r) for r in await connection.fetch(EDITIONS_SQL)],
                    int(await connection.fetchval(NEW_LINES_USED_TODAY_SQL, sorted(NEW_LINE_JOBS))))

    rows, used = await read()
    today = clock().date()
    for key in [k for k, day in _auto_unconcluded.items() if day != today]:
        del _auto_unconcluded[key]
    planned = plan(rows, now=clock())
    queue = [e for e in planned["queue"] if e["target"].catalogue_id not in _auto_unconcluded]
    report = {"editions": planned["editions"], "due": len(queue), "looked_up": 0, "found": 0, "not_found": 0,
              "not_saved": 0, "stopped": None, "calls_used_today": used, "daily_cap": NEW_LINE_DAILY_CAP}
    if not queue:
        return {**report, "reason": "NOTHING_DUE"}
    if used >= NEW_LINE_DAILY_CAP:
        return {**report, "reason": "DAILY_CALL_LIMIT"}
    service = service or _service(settings, str(actor), pool)
    for edition in queue[:AUTO_MAX_EDITIONS]:
        target = edition["target"]
        result = await service.get(target)
        row = stored(result, target, now=clock())
        if row is None:
            reason = result.get("reason") or "NOT_CONCLUDED"
            if reason in STOP_REASONS:
                report["stopped"] = reason
                break
            _auto_unconcluded[target.catalogue_id] = today
            report["not_saved"] += 1
            continue
        async with user_connection(pool, actor, f"book-asking-auto:{uuid4()}") as connection:
            await require_platform_admin(connection)
            await connection.execute(SAVE_SQL, *row)
        report["looked_up"] += 1
        report["found" if row[2] == "AVAILABLE" else "not_found"] += 1
    return report


async def auto_pass(pool: Any, settings: Any, actor: Any, *, service: Any = None, clock: Any = None) -> dict | None:
    """Catalogue-pass hook. Does nothing with the switch off; never raises (except cancellation).

    Every result already saved stays saved when a later edition fails, times out or the day's calls
    run out; the next pass carries on from the same queue, because a saved row is no longer due.
    """
    if not auto_enabled():
        return None
    clock = clock or (lambda: datetime.now(timezone.utc))
    try:
        if operator_bulk_hold_requested():
            report = {"reason": "OPERATOR_BULK_HOLD", "looked_up": 0}
        elif service is None and not (getattr(settings, "ebay_client_id", None)
                                      and getattr(settings, "ebay_client_secret", None)
                                      and getattr(settings, "ebay_marketplace_id", None) == "EBAY_GB"):
            report = {"reason": "CREDENTIALS_REQUIRED", "looked_up": 0}
        else:
            report = await asyncio.wait_for(_auto(pool, settings, actor, service, clock),
                                            timeout=AUTO_TIMEOUT_SECONDS)
        log.warning("BOOK_ASKING_AUTO %s", json.dumps(report, sort_keys=True))
        return report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = "TIMEOUT" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
        log.error("BOOK_ASKING_AUTO_FAILED reason=%s", reason)
        return {"reason": reason, "looked_up": 0}
