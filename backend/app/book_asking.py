"""eBay UK asking prices for exact comic and manga editions, kept for the catalogue (6 Dec 2026).

Comics and manga have had no price since the UK sold feed stopped (1 Nov 2026). The owner's rule
is eBay first, then Cardmarket, nothing paid, and Cardmarket does not carry books. The book listing
context (book_ebay_context) already finds active eBay UK fixed-price listings for an exact ISBN and
checks each one (the ISBN on the listing, binding, language, no lots, no signed or graded copies);
it keeps nothing. This module runs that same look-up for catalogue editions, stock first, and keeps
the result in tcg.book_asking_prices: the lowest, middle and highest of up to three exact listings.

These are ASKING prices. They are labelled as asking, not sold, wherever they are shown (no marketplace named on collector or seller screens) and are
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

eBay US step (owner decision 19 Dec 2026: "if that's the only place that we can get pricing, that's
just what the market is... we can build that route for comics and manga"). Most visible books are US
editions that few UK sellers list. Where the UK look-up found no exact listing, the same exact-ISBN
look-up, with every one of the same edition checks, is made on eBay US (items located in the US,
priced in USD). Off unless TCG_BOOK_ASKING_US_ENABLED is true, and it needs migration
20261219170000_book_asking_us_market.sql; without it the step reports MIGRATION_MISSING and asks
nothing. Choices, and why:

* UK first, always. A UK price is never replaced by a US one (the save refuses to).
* Three listings from three different sellers (US_MIN_SELLERS), where the UK look-up keeps one.
  A UK listing is the buyer's own market; a US figure is converted and shown bare, so it follows
  the card rule (asking prices need three sellers) and its middle is a real middle, not one seller.
* Item price only, no postage. The UK figure is the item price alone, and US-to-UK postage is not
  what a UK collector pays a UK seller; adding it would swamp an ordinary volume's price.
* USD to GBP at the ECB reference rate (fx.EcbHistoricalFxProvider, as the Cardmarket guides use).
  No rate, a rate older than seven days or an implausible one: no price is saved (fail closed).
* The row keeps marketplace, source currency, the USD middle and the rate used.
* Single issues have no ISBN and never enter this route.

Turns (20 Dec 2026): the UK part used to run first and take the whole pass and day, so eBay US was
never asked. Now an edition the UK has just found nothing for is asked on eBay US in the same pass,
and older "nothing in the UK" editions take turns with the UK queue. See ``_pass``.

Founder only, to measure the US hit rate on real books once deployed:
    POST /api/v1/founder/book-asking/us-run    {"confirm": "RUN_BOOK_ASKING_US", "limit": 1..50}

eBay's own window (20 Dec 2026). eBay's Browse allowance is 5,000 calls in a window that resets at
08:00 UTC, but the ledger's day starts at 00:00 UTC. On 19-20 Dec this job spent its 500 at 18:54 UTC
and again at 00:06 UTC (1,000 calls in one eBay window) and the card asking runs stopped on their
headroom from 00:15. Every pass that can call eBay (the automatic pass, the founder run and the
founder US run) now plans by eBay's window, with the rule the football sweep uses (``ebay_window``):
* the 500-call share is counted inside eBay's window (reset to reset), so it is spent once a window
  (the ledger's own 500 a UTC day still applies as well);
* cards first: no call that would take eBay's remaining allowance below the others' level pace to
  the reset or the card collector's 500 headroom; eBay's allowance unreadable = no call;
* the automatic pass spreads the share across the window (PACE_SECONDS ahead, at most
  PASS_MAX_CALLS a pass, and an edition is only started with a whole look-up's calls left);
* after a 429 nothing is asked until eBay's Retry-After, or without one eBay's reset; the wait is
  kept in a receipt row of this job on the shared ledger (``resume_after``), so a restart keeps it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import comic_scope, ebay_shares, ebay_window
from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .book_ebay_context import PASS_GUARD_CODES, BookListingContextService, edition_target
from .catalogue_asking import StopPass
from .database_capacity import operator_bulk_hold_requested
from .db import user_connection
from .ebay_call_ledger import (BOOK_ASKING_JOB, NEW_LINE_DAILY_CAP, NEW_LINE_JOBS, NEW_LINES_USED_TODAY_SQL,
                               LedgerRefused, ledger_hook)
from .ebay_official_client import EbayOfficialClient
from .fx import ECB_SOURCE, EcbHistoricalFxProvider

log = logging.getLogger(__name__)

CONFIRMATION = "RUN_BOOK_ASKING"
MAX_RUN = 50
FOUND_DAYS = 7          # an asking price found is looked up again after a week
NOT_FOUND_DAYS = 14     # an edition with no exact listing is tried again after two weeks
# Calls one edition can use at most (one search plus item details; book_ebay_context.MAX_LOOKUP_CALLS).
CALLS_PER_EDITION = 7
STOP_REASONS = {"DAILY_CALL_LIMIT", "CALL_LEDGER_REQUIRED", "CALL_LEDGER_UNAVAILABLE", "PROVIDER_ACCESS_REQUIRED",
                "PROVIDER_RATE_LIMIT", "PROVIDER_UNAVAILABLE", "CREDENTIALS_REQUIRED"} | set(PASS_GUARD_CODES)

# eBay's window (20 Dec 2026; see the module notes and ebay_window).
WINDOW_SHARE = NEW_LINE_DAILY_CAP   # this job's calls in one eBay window (reset to reset), not raised
PASS_MAX_CALLS = 35                 # one automatic pass: five whole look-ups at worst (5 x 7 calls)
PACE_SECONDS = 1800                 # the share due 30 minutes ahead may be spent now, never more
WINDOW_USED_SQL = """select coalesce(sum(requests),0)::integer from tcg.reference_asking_runs
 where started_at>=$1::timestamptz and budget_day>=($1::timestamptz at time zone 'UTC')::date
   and report->>'job' = any($2::text[])"""
# The newest back-off this job stored (a provider refusal: 429, access, outage). Rows of this job made
# by the ledger carry no 'resume_after', so only these receipts are read.
COOL_DOWN_SQL = """select report from tcg.reference_asking_runs
 where report->>'job'=$1 and report ? 'resume_after' and started_at>=$2::timestamptz
   and budget_day>=($2::timestamptz at time zone 'UTC')::date
 order by (report->>'resume_after')::timestamptz desc limit 1"""
COOL_DOWN_LOOKBACK = timedelta(days=2)
# A back-off receipt: opened empty (the ledger's trigger requires it), then closed STOPPED with no
# request charged, so it never counts as a call and never reads as a successful asking run.
RECEIPT_OPEN_SQL = "insert into tcg.reference_asking_runs(id,actor_user_id,report) values($1,$2,$3::jsonb)"
RECEIPT_STOP_SQL = """update tcg.reference_asking_runs set status='STOPPED',finished_at=clock_timestamp(),
  report=$2::jsonb where id=$1 and status='RUNNING'"""

AUTO_FLAG = "TCG_BOOK_ASKING_AUTO_ENABLED"
AUTO_MAX_EDITIONS = 60       # one maintenance pass looks up at most this many editions
AUTO_TIMEOUT_SECONDS = 300   # and gives the rest of the pass its turn after five minutes
# Editions whose look-up ended in nothing that can be saved (for example BUSY) are left until the
# next UTC day in this process, so one stubborn edition cannot use the day's calls by itself.
_auto_unconcluded: dict[str, Any] = {}
_us_unconcluded: dict[str, Any] = {}

US_FLAG = "TCG_BOOK_ASKING_US_ENABLED"
US_CONFIRMATION = "RUN_BOOK_ASKING_US"
US_MIN_SELLERS = 3           # exact listings from different sellers before a US figure is kept
FX_MAX_AGE_DAYS = 7
# USD to GBP has stayed between 0.47 and 0.93 since 1985; outside this band the rate is not believed.
FX_RATE_BAND = (Decimal("0.3"), Decimal("1.5"))
US_READY_SQL = """select exists(select 1 from information_schema.columns where table_schema='tcg'
  and table_name='book_asking_prices' and column_name='marketplace')"""
# Editions the UK look-up has just found nothing for, and the US look-up has not yet been asked about.
US_QUEUE_SQL = """select catalogue_id from tcg.book_asking_prices
 where status='NO_EXACT_LISTINGS' and marketplace='EBAY_GB' and expires_at>$1 order by checked_at,catalogue_id"""
# Only ever replaces the UK "nothing found" row it came from: a UK price is never overwritten.
SAVE_US_SQL = """update tcg.book_asking_prices set status=$3,item_count=$4,asking_low_minor=$5,
  asking_median_minor=$6,asking_high_minor=$7,listings=$8::jsonb,checked_at=$9,expires_at=$10,
  marketplace='EBAY_US',source_currency='USD',source_median_minor=$11,fx=$12::jsonb
 where catalogue_id=$1 and isbn=$2 and status='NO_EXACT_LISTINGS' and marketplace='EBAY_GB'"""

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


# Once the US columns exist, a fresh UK result also clears what an earlier US result left on the row,
# so a row never reads as a US figure with a UK price (or the other way round).
SAVE_UK_OVER_US_SQL = SAVE_SQL + """,
  marketplace='EBAY_GB',source_currency='GBP',source_median_minor=null,fx=null"""


async def save_uk(connection: Any, row: tuple) -> None:
    ready = await connection.fetchval(US_READY_SQL)
    await connection.execute(SAVE_UK_OVER_US_SQL if ready else SAVE_SQL, *row)


def plan(rows: list[dict[str, Any]], *, now: datetime) -> dict[str, Any]:
    """Editions that can be looked up (a checked ISBN edition), stock first, and which are due."""
    editions, skipped = [], 0
    for row in rows:
        # Comics hidden from the catalogue (comic_scope, default off) spend no eBay call; their
        # stored prices are kept.
        target = None if comic_scope.hidden(row.get("system_code")) else edition_target(row)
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


async def _read(request: Request, user: AuthenticatedUser) -> tuple[list[dict[str, Any]], int, dict]:
    request_id = getattr(request.state, "request_id", None) or f"book-asking:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows = [dict(r) for r in await connection.fetch(EDITIONS_SQL)]
        used = int(await connection.fetchval(NEW_LINES_USED_TODAY_SQL, sorted(NEW_LINE_JOBS)))
        # eBay's window as last 08:00 UTC (eBay itself is not asked by this dry run).
        start = ebay_window.fallback_window_start(datetime.now(timezone.utc))
        in_window = int(await connection.fetchval(WINDOW_USED_SQL, start, sorted(NEW_LINE_JOBS)) or 0)
    return rows, used, {"ebay_window_start": start.isoformat(), "calls_used_in_ebay_window": in_window,
                        "ebay_window_share": WINDOW_SHARE,
                        "calls_left_in_ebay_window": max(0, WINDOW_SHARE - in_window)}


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
    rows, used, window = await _read(request, user)
    return {"mode": "DRY_RUN", **_summary(plan(rows, now=datetime.now(timezone.utc)), used), **window,
            "apply": {"confirm": CONFIRMATION, "max_per_run": MAX_RUN},
            "note": "Nothing was changed. Each look-up uses up to 7 eBay calls, charged to the shared daily "
                    "allowance; prices kept are eBay asking prices, never sold prices."}


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["RUN_BOOK_ASKING"]
    limit: int = Field(default=10, ge=1, le=MAX_RUN)


def _service(settings: Any, actor: str, pool: Any, *, us: bool = False,
             guard: PassGuard | None = None) -> BookListingContextService:
    """The UK look-up, or (us=True) the same look-up on eBay US: US items, USD prices, one listing a
    seller. Both charge the same shared ledger job, so the 500-call share covers the two together.
    With ``guard`` every call also passes the pass's eBay-window guard first."""
    market = {"currency": "USD", "country": "US", "distinct_sellers": True} if us else {}
    ledger = ledger_hook(BOOK_ASKING_JOB, actor, pool=pool)
    service = BookListingContextService(None, daily_call_limit=NEW_LINE_DAILY_CAP,
                                        ledger=guard.wrap(ledger) if guard is not None else ledger, **market)
    if settings.ebay_client_id and settings.ebay_client_secret and settings.ebay_marketplace_id == "EBAY_GB":
        service.client = EbayOfficialClient(client_id=settings.ebay_client_id,
            client_secret=settings.ebay_client_secret, marketplace_id="EBAY_US" if us else "EBAY_GB",
            timeout_seconds=8, before_browse_request=service.reserve_call)
    return service


@router.post("/run")
async def book_asking_run(payload: RunRequest, request: Request,
                          user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Look up the next due editions (stock first) and save each result. Stops when the day's calls run out."""
    settings = request.app.state.settings
    if not (settings.ebay_client_id and settings.ebay_client_secret and settings.ebay_marketplace_id == "EBAY_GB"):
        raise HTTPException(503, "eBay UK is not configured on the server.")
    return await founder_run(request.app.state.db_pool, settings, user.user_id, limit=payload.limit,
                             clock=lambda: datetime.now(timezone.utc),
                             request_id=getattr(request.state, "request_id", None))


async def founder_run(pool: Any, settings: Any, actor: Any, *, limit: int, clock: Any, service: Any = None,
                      quota_reader: Any = None, request_id: str | None = None) -> dict:
    """The founder UK run. Same eBay-window rules as the automatic pass (20 Dec 2026): a stored or
    in-process back-off, eBay's allowance unreadable, the 500 share already spent in eBay's window or
    the cards-first floor all mean no call. It is not paced (a founder asked for it now), but it can
    never spend more than the share left in eBay's window, nor take eBay below the cards' floor."""
    now = clock()
    base = {"mode": "APPLIED", "saved": 0, "found": 0, "results": [], "daily_cap": NEW_LINE_DAILY_CAP}
    if _backing_off(now):
        return {**base, "stopped": "PROVIDER_BACKOFF", "provider": _backoff["reason"],
                "until": _backoff["until"].isoformat()}
    if _in_flight["on"]:
        return {**base, "stopped": "BOOK_ASKING_RUNNING"}
    _in_flight["on"] = True
    try:
        async with user_connection(pool, actor, request_id or f"book-asking:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            if await _stored_backoff(connection, now):
                return {**base, "stopped": "PROVIDER_BACKOFF", "provider": _backoff["reason"],
                        "until": _backoff["until"].isoformat()}
            rows = [dict(r) for r in await connection.fetch(EDITIONS_SQL)]
        planned = plan(rows, now=now)
        gate = await window_plan(pool, actor, settings, now=now, quota_reader=quota_reader, paced=False,
                                 max_calls=limit * CALLS_PER_EDITION)
        base["ebay_window"] = gate["plan"]
        if gate["reason"]:
            return {**base, "stopped": gate["reason"]}
        guard = PassGuard(pool, actor, budget=gate["budget"], start=gate["start"])
        # Calls are charged as the signed-in founder, like every other founder-started eBay look-up.
        if service is None:
            service = _service(settings, str(actor), pool, guard=guard)
            injected = False
        else:
            guard.attach(service)
            injected = True
        results, stopped = [], None
        try:
            for edition in planned["queue"][:limit]:
                if guard.left < CALLS_PER_EDITION:
                    stopped = "PASS_CALL_LIMIT"
                    break
                target = edition["target"]
                result = await service.get(target)
                row = stored(result, target, now=clock())
                if row is None:
                    stopped = result.get("reason") or "NOT_CONCLUDED"
                    if stopped in STOP_REASONS:
                        break
                    results.append({"catalogue_id": target.catalogue_id, "title": target.title,
                                    "status": "NOT_SAVED", "reason": stopped})
                    stopped = None
                    continue
                async with user_connection(pool, actor, f"book-asking-run:{uuid4()}") as connection:
                    await require_platform_admin(connection)
                    await save_uk(connection, row)
                results.append({"catalogue_id": target.catalogue_id, "title": target.title, "volume": target.volume,
                                "status": row[2], "asking_median_minor": row[5], "listings": row[3]})
        finally:
            if injected:
                _detach(service)
        out = {**base, "saved": sum(1 for r in results if r["status"] != "NOT_SAVED"),
               "found": sum(1 for r in results if r["status"] == "AVAILABLE"), "stopped": stopped,
               "results": results, "calls_this_run": guard.calls}
        await _stop_for_provider(pool, actor, stopped, (service,), clock(), gate["reset"], out, market="EBAY_GB")
    finally:
        _in_flight["on"] = False
    log.info("BOOK_ASKING_RUN saved=%s stopped=%s actor=%s", out["saved"], out["stopped"], actor)
    async with user_connection(pool, actor, f"book-asking:{uuid4()}", readonly_snapshot=True) as connection:
        out["calls_used_today"] = int(await connection.fetchval(NEW_LINES_USED_TODAY_SQL, sorted(NEW_LINE_JOBS)))
    return out


def auto_enabled() -> bool:
    return os.getenv(AUTO_FLAG, "false").strip().lower() in {"1", "true", "yes"}


def us_enabled() -> bool:
    return os.getenv(US_FLAG, "false").strip().lower() in {"1", "true", "yes"}


async def usd_rate(provider: Any, *, now: datetime) -> dict[str, Any] | None:
    """Today's USD to GBP reference rate with its provenance, or None when it cannot be trusted."""
    try:
        quote = await provider.quote(base_currency="USD", quote_currency="GBP", at=now)
        rate = Decimal(str(quote.rate))
        if (quote.base_currency != "USD" or quote.quote_currency != "GBP" or quote.source != ECB_SOURCE
                or not rate.is_finite() or not FX_RATE_BAND[0] < rate < FX_RATE_BAND[1]
                or quote.effective_at.utcoffset() is None or quote.effective_at > now
                or now - quote.effective_at > timedelta(days=FX_MAX_AGE_DAYS)):
            return None
        return {"rate": rate, "source": quote.source, "effective_at": quote.effective_at.isoformat(),
                "retrieved_at": quote.retrieved_at.isoformat()}
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("BOOK_ASKING_FX_FAILED type=%s", type(exc).__name__)
        return None


def us_stored(result: dict[str, Any], target: Any, fx: dict[str, Any], *, now: datetime) -> tuple | None:
    """The row to save for one US look-up, or None when nothing can be concluded.

    A price needs US_MIN_SELLERS exact listings from different sellers, each priced in whole USD cents.
    Fewer is saved as "nothing found" (now for both markets), never as a thinner price.
    """
    if result.get("currency") != "USD":
        return None
    nothing = (target.catalogue_id, target.isbn, "NO_EXACT_LISTINGS", 0, None, None, None, "[]", now,
               now + timedelta(days=NOT_FOUND_DAYS), None, None)
    if result.get("status") == "UNAVAILABLE" and result.get("reason") == "NO_EXACT_ACTIVE_LISTINGS":
        return nothing
    if result.get("status") != "AVAILABLE" or not isinstance(result.get("items"), list):
        return None
    items, sellers = [], set()
    for item in result["items"]:
        cents, seller = item.get("price_minor"), item.get("seller_ref")
        if isinstance(cents, bool) or not isinstance(cents, int) or cents <= 0 or not seller or seller in sellers:
            return None       # the look-up promises a positive price and a new seller for every item
        sellers.add(seller)
        items.append((cents, item))
    if len(items) < US_MIN_SELLERS:
        return nothing
    def gbp(cents: int) -> int:
        return int((Decimal(cents) * fx["rate"]).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    converted = sorted(gbp(cents) for cents, _ in items)
    if converted[0] <= 0:
        return None
    listings = [{"price_minor": gbp(cents), "source_price_minor": cents, "source_currency": "USD",
                 "url": item.get("url"), "title": str(item.get("title") or "")[:200]} for cents, item in items][:10]
    proof = {"rate": str(fx["rate"]), "source": fx["source"], "effective_at": fx["effective_at"],
             "retrieved_at": fx["retrieved_at"], "base": "USD", "quote": "GBP", "figure": "ITEM_PRICE_ONLY"}
    return (target.catalogue_id, target.isbn, "AVAILABLE", len(converted), converted[0], int(median(converted)),
            converted[-1], json.dumps(listings), now, now + timedelta(days=FOUND_DAYS),
            int(median(cents for cents, _ in items)), json.dumps(proof))


async def us_step(pool: Any, settings: Any, actor: Any, *, limit: int, clock: Any, service: Any = None,
                  fx_provider: Any = None, quota_reader: Any = None) -> dict[str, Any]:
    """eBay US for editions whose UK look-up found nothing. Saves each result; stops as the UK pass does.

    Only editions that pass the look-up's own readiness rule today are asked about, so a book hidden
    as out of scope, a changed edition or a book with no ISBN is never queried.
    """
    report = {"market": "EBAY_US", "due": 0, "looked_up": 0, "found": 0, "not_found": 0, "not_saved": 0,
              "stopped": None, "min_sellers": US_MIN_SELLERS}
    async with user_connection(pool, actor, f"book-asking-us:{uuid4()}", readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        if not await connection.fetchval(US_READY_SQL):
            return {**report, "reason": "MIGRATION_MISSING"}
        if await _stored_backoff(connection, clock()):
            return {**report, "reason": "PROVIDER_BACKOFF", "until": _backoff["until"].isoformat()}
        waiting = [str(r["catalogue_id"]) for r in await connection.fetch(US_QUEUE_SQL, clock())]
        rows = [dict(r) for r in await connection.fetch(EDITIONS_SQL)]
        used = int(await connection.fetchval(NEW_LINES_USED_TODAY_SQL, sorted(NEW_LINE_JOBS)))
    targets = {}
    for row in rows:
        target = edition_target(row)
        if target is not None:
            targets[target.catalogue_id] = target
    today = clock().date()
    queue = [targets[c] for c in waiting if c in targets and _us_unconcluded.get(c) != today]
    report["due"] = len(queue)
    if not queue or limit < 1:
        return {**report, "reason": "NOTHING_DUE"}
    if used >= NEW_LINE_DAILY_CAP:
        return {**report, "reason": "DAILY_CALL_LIMIT"}
    if _backing_off(clock()):
        return {**report, "reason": "PROVIDER_BACKOFF", "until": _backoff["until"].isoformat()}
    if _in_flight["on"]:
        return {**report, "reason": "BOOK_ASKING_RUNNING"}
    _in_flight["on"] = True
    try:
        # The same eBay-window rules as the automatic pass, not paced (a founder asked for it now).
        gate = await window_plan(pool, actor, settings, now=clock(), quota_reader=quota_reader, paced=False,
                                 max_calls=limit * CALLS_PER_EDITION)
        report["ebay_window"] = gate["plan"]
        if gate["reason"]:
            return {**report, "reason": gate["reason"]}
        fx = await usd_rate(fx_provider or EcbHistoricalFxProvider(), now=clock())
        if fx is None:
            return {**report, "reason": "FX_RATE_UNAVAILABLE"}
        report["fx_rate"] = str(fx["rate"])
        guard = PassGuard(pool, actor, budget=gate["budget"], start=gate["start"])
        injected = service is not None
        service = guard.attach(service) if injected else _service(settings, str(actor), pool, us=True, guard=guard)
        try:
            for target in queue[:limit]:
                if guard.left < CALLS_PER_EDITION:
                    report["stopped"] = "PASS_CALL_LIMIT"
                    break
                result = await service.get(target)
                row = us_stored(result, target, fx, now=clock())
                if row is None:
                    reason = result.get("reason") or "NOT_CONCLUDED"
                    if reason in STOP_REASONS:
                        report["stopped"] = reason
                        break
                    _us_unconcluded[target.catalogue_id] = today
                    report["not_saved"] += 1
                    continue
                async with user_connection(pool, actor, f"book-asking-us:{uuid4()}") as connection:
                    await require_platform_admin(connection)
                    outcome = await connection.execute(SAVE_US_SQL, *row)
                if isinstance(outcome, str) and outcome.endswith(" 0"):
                    report["not_saved"] += 1
                    continue
                report["looked_up"] += 1
                report["found" if row[2] == "AVAILABLE" else "not_found"] += 1
        finally:
            if injected:
                _detach(service)
        report["calls_this_run"] = guard.calls
        await _stop_for_provider(pool, actor, report["stopped"], (service,), clock(), gate["reset"], report,
                                 market="EBAY_US")
    finally:
        _in_flight["on"] = False
    return report


class UsRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal["RUN_BOOK_ASKING_US"]
    limit: int = Field(default=30, ge=1, le=MAX_RUN)


@router.post("/us-run")
async def book_asking_us_run(payload: UsRunRequest, request: Request,
                             user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Look up the next editions the UK found nothing for on eBay US, save each result, and say how many
    were found: the way to measure the US hit rate. Needs the switch and the migration."""
    if not us_enabled():
        raise HTTPException(409, f"The eBay US step is switched off ({US_FLAG}).")
    settings = request.app.state.settings
    if not (settings.ebay_client_id and settings.ebay_client_secret and settings.ebay_marketplace_id == "EBAY_GB"):
        raise HTTPException(503, "eBay is not configured on the server.")
    report = await us_step(request.app.state.db_pool, settings, user.user_id, limit=payload.limit,
                           clock=lambda: datetime.now(timezone.utc))
    log.info("BOOK_ASKING_US_RUN %s actor=%s", json.dumps(report, sort_keys=True), user.user_id)
    return {"mode": "APPLIED", **report}


# A provider refusal (429, access, outage) stops the pass, and the next passes ask nothing on either
# market until the wait has passed. Kept in this process (``_backoff``) and, since 20 Dec 2026, in a
# receipt on the shared ledger, so a restart does not forget it (``_persist_backoff``/``_stored_backoff``).
# A 429 waits for eBay's Retry-After, or without one for eBay's reset (as the football sweep does).
PROVIDER_STOPS = {"PROVIDER_RATE_LIMIT": 3600, "PROVIDER_ACCESS_REQUIRED": 86400, "PROVIDER_UNAVAILABLE": 300}
_backoff: dict[str, Any] = {"until": None, "reason": None}


def _resume_at(reason: str, services: tuple, now: datetime, reset: datetime | None) -> datetime:
    if reason == "PROVIDER_RATE_LIMIT":
        # eBay's own Retry-After when the look-up service saw one, else eBay's reset.
        waits = [svc.last_retry_after for svc in services
                 if getattr(svc, "last_provider_status", None) == 429
                 and isinstance(getattr(svc, "last_retry_after", None), (int, float))
                 and not isinstance(svc.last_retry_after, bool) and svc.last_retry_after >= 0]
        until = ebay_window.resume_after(max(waits) if waits else None, now, reset)
        return min(until, now + timedelta(days=1))
    # The wait the look-up service set from eBay's answer, else the default for that refusal.
    waits = []
    for svc in services:
        until, clock = getattr(svc, "blocked_until", None), getattr(svc, "monotonic", None)
        if isinstance(until, (int, float)) and not isinstance(until, bool) and callable(clock):
            if until - clock() > 0:
                waits.append(until - clock())
    wait = max(waits) if waits else float(PROVIDER_STOPS[reason])
    return now + timedelta(seconds=min(wait, 86400))


def _remember_backoff(reason: str | None, services: tuple, now: datetime,
                      reset: datetime | None = None) -> datetime | None:
    """Keep a provider refusal's wait in this process. Returns the wait's end (None: not a refusal)."""
    if reason not in PROVIDER_STOPS:
        return None
    until = _resume_at(reason, services, now, reset)
    if _backoff["until"] is None or until > _backoff["until"]:
        _backoff.update(until=until, reason=reason)
    return until


def _backing_off(now: datetime) -> str | None:
    if _backoff["until"] is not None and now < _backoff["until"]:
        return _backoff["reason"]
    _backoff.update(until=None, reason=None)
    return None


def _backoff_report() -> dict:
    return {"reason": "PROVIDER_BACKOFF", "provider": _backoff["reason"], "looked_up": 0,
            "until": _backoff["until"].isoformat()}


async def _stored_backoff(connection: Any, now: datetime) -> str | None:
    """A wait stored by an earlier pass (in this or another process) that has not passed yet.

    Loaded into this process's ``_backoff`` and returned as its reason. A stored value that cannot be
    read is ignored only when it is not a receipt at all; the query itself failing fails the pass."""
    stored = await connection.fetchval(COOL_DOWN_SQL, BOOK_ASKING_JOB, now - COOL_DOWN_LOOKBACK)
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except ValueError:
            stored = None
    if not isinstance(stored, dict):
        return None
    try:
        until = datetime.fromisoformat(str(stored["resume_after"]))
    except (KeyError, TypeError, ValueError):
        return None
    if until.tzinfo is None or until <= now:
        return None
    reason = stored.get("provider_stop") if stored.get("provider_stop") in PROVIDER_STOPS else "PROVIDER_RATE_LIMIT"
    if _backoff["until"] is None or until > _backoff["until"]:
        _backoff.update(until=until, reason=reason)
    return _backoff["reason"]


async def _persist_backoff(pool: Any, actor: Any, reason: str, until: datetime, services: tuple,
                           *, market: str) -> bool:
    """Store the wait in a receipt row of this job (no request charged), so a restart keeps it."""
    retry = [getattr(svc, "last_retry_after", None) for svc in services]
    report = {"version": 1, "job": BOOK_ASKING_JOB, "kind": "PROVIDER_BACKOFF", "provider_stop": reason,
              "resume_after": until.isoformat(), "market": market,
              "retry_after_seconds": max((r for r in retry if isinstance(r, (int, float))), default=None)}
    try:
        run_id = uuid4()
        async with user_connection(pool, actor, f"book-asking-backoff:{run_id}") as connection:
            await require_platform_admin(connection)
            await connection.execute(RECEIPT_OPEN_SQL, run_id, UUID(str(actor)),
                                     json.dumps({"version": 1, "job": BOOK_ASKING_JOB, "kind": "PROVIDER_BACKOFF"}))
            await connection.execute(RECEIPT_STOP_SQL, run_id, json.dumps(report))
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the wait is still kept in this process
        log.error("BOOK_ASKING_BACKOFF_NOT_STORED type=%s", type(exc).__name__)
        return False


async def _stop_for_provider(pool: Any, actor: Any, reason: str | None, services: tuple, now: datetime,
                             reset: datetime | None, report: dict, *, market: str) -> None:
    until = _remember_backoff(reason, services, now, reset)
    if until is not None:
        report["resume_after"] = until.isoformat()
        report["backoff_stored"] = await _persist_backoff(pool, actor, reason, until, services, market=market)


# --- eBay's window: one plan for every pass that can call eBay ------------------------------------------

async def read_quota(settings: Any, now: datetime) -> Any:
    """eBay's own answer about the Browse allowance (the analytics rate-limit call, not a Browse call)."""
    from .reference_asking_backfill import read_browse_quota
    client = EbayOfficialClient(client_id=settings.ebay_client_id, client_secret=settings.ebay_client_secret,
                                marketplace_id="EBAY_GB", timeout_seconds=8)
    return await read_browse_quota(client)


async def _used_in_window(pool: Any, actor: Any, start: datetime) -> int:
    async with user_connection(pool, actor, f"book-asking-window:{uuid4()}", readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        return int(await connection.fetchval(WINDOW_USED_SQL, start, sorted(NEW_LINE_JOBS)) or 0)


async def window_plan(pool: Any, actor: Any, settings: Any, *, now: datetime, quota_reader: Any = None,
                      paced: bool = True, max_calls: int = PASS_MAX_CALLS) -> dict:
    """How many calls this pass may make inside eBay's window, or why none.

    ``{"budget", "plan", "reset", "start", "reason"}``; ``reason`` is None when at least one whole
    look-up (CALLS_PER_EDITION) fits. Reasons: BROWSE_QUOTA_UNREADABLE (fail closed), DAILY_CALL_LIMIT
    (the 500 share is spent in this eBay window), CARDS_FIRST, PACED. ``paced=False`` (the founder
    runs) drops only the spreading: the share, the cards-first floor and the back-off still hold.
    """
    try:
        window = ebay_window.browse_window(await (quota_reader or read_quota)(settings, now), now)
    except asyncio.CancelledError:
        raise
    except StopPass as exc:
        return {"budget": 0, "reason": "BROWSE_QUOTA_UNREADABLE", "plan": {"detail": exc.code}}
    except Exception as exc:  # noqa: BLE001 - an unreadable allowance means no Browse call
        return {"budget": 0, "reason": "BROWSE_QUOTA_UNREADABLE", "plan": {"error_class": type(exc).__name__}}
    start = ebay_window.window_start(window)
    if ebay_shares.enabled():
        return await _shared_window_plan(pool, actor, window, start, now=now, paced=paced, max_calls=max_calls)
    used = await _used_in_window(pool, actor, start)
    budget, detail = ebay_window.plan_budget(
        window, used, WINDOW_SHARE, now, pass_max_calls=max_calls,
        pace_seconds=PACE_SECONDS if paced else int(window["seconds"]))
    detail["window_start"] = start.isoformat()
    reason = None
    if budget < CALLS_PER_EDITION:
        room = detail["ebay_remaining"] - detail["reserve_for_others"]
        if detail.get("reason") == "DAILY_CALLS_USED" or WINDOW_SHARE - used < CALLS_PER_EDITION:
            reason = "DAILY_CALL_LIMIT"
        elif detail.get("reason") == "CARDS_FIRST" or room < CALLS_PER_EDITION:
            reason = "CARDS_FIRST"
        else:
            reason = "PACED"
    return {"budget": budget, "plan": detail, "reset": window["reset"], "start": start, "reason": reason}


async def _usage_by_consumer(pool: Any, actor: Any, start: datetime) -> dict:
    async with user_connection(pool, actor, f"book-asking-shares:{uuid4()}", readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        return await ebay_shares.read_usage(connection, start)


async def _shared_window_plan(pool: Any, actor: Any, window: dict, start: datetime, *, now: datetime,
                              paced: bool, max_calls: int) -> dict:
    """``window_plan`` with fair shares on (``ebay_shares``): the books' guaranteed minimum in eBay's
    window, protected from the others until the release point, plus a quarter of what is released.
    The book job's own 500 a window (``WINDOW_SHARE``, checked again before every call) still holds.
    Reasons: SHARE_COUNTER_UNREADABLE (fail closed), DAILY_CALL_LIMIT, SHARES_PROTECTED, PACED."""
    base = {"window_start": start.isoformat(), "shares": ebay_shares.summary()}
    try:
        used = await _usage_by_consumer(pool, actor, start)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - ShareRefused or the database: no call
        return {"budget": 0, "reason": "SHARE_COUNTER_UNREADABLE", "plan": base, "reset": window["reset"],
                "start": start}
    budget, detail = ebay_shares.paced_allowance(
        ebay_shares.BOOKS, window, used, now, pass_max_calls=max_calls,
        pace_seconds=PACE_SECONDS if paced else int(window["seconds"]))
    own = used[ebay_shares.BOOKS]
    budget = min(budget, max(0, WINDOW_SHARE - own))
    detail.update(base)
    reason = None
    if budget < CALLS_PER_EDITION:
        if WINDOW_SHARE - own < CALLS_PER_EDITION or detail.get("reason") == "SHARE_USED":
            reason = "DAILY_CALL_LIMIT"
        elif detail.get("reason") == "PACED":
            reason = "PACED"
        else:
            reason = "SHARES_PROTECTED"
    return {"budget": budget, "plan": detail, "reset": window["reset"], "start": start, "reason": reason}


class PassGuard:
    """Every eBay call of one pass goes through here before the shared ledger reserves it.

    Refuses (and so the call is never made) past the pass's budget, or when this job's calls inside
    eBay's window, read again before each call, have reached the share: two passes at once (the
    automatic pass and a founder run, or two processes) cannot spend the share twice."""

    def __init__(self, pool: Any, actor: Any, *, budget: int, start: datetime, used_reader: Any = None):
        self.pool, self.actor, self.budget, self.start = pool, actor, budget, start
        self.used_reader = used_reader or (lambda: _used_in_window(pool, actor, start))
        self.calls = 0

    @property
    def left(self) -> int:
        return self.budget - self.calls

    def wrap(self, inner: Any) -> Any:
        if getattr(inner, "_book_pass_guard", None) is self:
            return inner

        async def reserve():
            if self.calls >= self.budget:
                raise LedgerRefused("PASS_CALL_LIMIT")
            try:
                used = int(await self.used_reader())
            except asyncio.CancelledError:
                raise
            except Exception:
                raise LedgerRefused("EBAY_WINDOW_UNREADABLE") from None
            if used >= WINDOW_SHARE:
                raise LedgerRefused("EBAY_WINDOW_SHARE_USED")
            result = await inner()
            self.calls += 1
            return result
        reserve._book_pass_guard = self
        reserve._inner = inner
        return reserve

    def attach(self, service: Any) -> Any:
        """Route a look-up service's ledger through this guard (a service with no ledger is left alone)."""
        if service is not None and callable(getattr(service, "ledger", None)):
            service.ledger = self.wrap(service.ledger)
        return service


def _detach(service: Any) -> None:
    ledger = getattr(service, "ledger", None)
    if callable(ledger) and getattr(ledger, "_book_pass_guard", None) is not None:
        service.ledger = ledger._inner


# One pass at a time in this process (the automatic pass, the founder run and the founder US run).
_in_flight = {"on": False}


def _interleave(first: list, second: list) -> list:
    out = []
    for i in range(max(len(first), len(second))):
        out += first[i:i + 1] + second[i:i + 1]
    return out


async def _pass(pool: Any, settings: Any, actor: Any, service: Any, us_service: Any, fx_provider: Any,
                clock: Any, quota_reader: Any = None) -> dict:
    """One automatic pass over both markets, sharing one bound and the one 500-call day.

    Until 20 Dec 2026 the UK part ran first and took the whole per-pass bound and then the whole day
    while any UK edition was due, so eBay US was never asked (logged as "NOTHING_DUE" with 159
    waiting). Now:
    * an edition whose UK look-up has just found no exact listing is asked on eBay US straight away,
      in the same pass (UK first, always, per edition);
    * editions the UK found nothing for earlier wait in a US queue that takes turns with the UK
      queue, one each, stock first in both, so neither market starves the other.
    A stop (day's calls, ledger, provider) ends the pass for both markets.

    eBay's window (20 Dec 2026): a stored back-off is honoured first; then, with work due, eBay's
    allowance is read and the pass gets the calls ``window_plan`` allows (cards first, share counted
    in eBay's window, paced). An edition is only started with a whole look-up's calls left.
    """
    uk_on, us_on = auto_enabled(), us_enabled()
    now = clock()
    today = now.date()
    for memo in (_auto_unconcluded, _us_unconcluded):
        for key in [k for k, day in memo.items() if day != today]:
            del memo[key]
    async with user_connection(pool, actor, f"book-asking-auto:{uuid4()}", readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        if await _stored_backoff(connection, now):
            return _backoff_report()
        rows = [dict(r) for r in await connection.fetch(EDITIONS_SQL)]
        used = int(await connection.fetchval(NEW_LINES_USED_TODAY_SQL, sorted(NEW_LINE_JOBS)))
        us_ready = bool(us_on and await connection.fetchval(US_READY_SQL))
        waiting = [str(r["catalogue_id"]) for r in await connection.fetch(US_QUEUE_SQL, now)] if us_ready else []
    planned = plan(rows, now=now)
    uk_queue = [e for e in planned["queue"] if e["target"].catalogue_id not in _auto_unconcluded] if uk_on else []
    ready = {}
    for r in rows:
        target = edition_target(r)
        if target is not None:
            ready[target.catalogue_id] = {"target": target, "in_stock": bool(r.get("in_stock"))}
    # Only editions that pass the look-up's own readiness rule today are asked about on eBay US.
    us_queue = [ready[c] for c in waiting if c in ready and c not in _us_unconcluded]
    us_queue.sort(key=lambda e: not e["in_stock"])         # stable: stock first, then oldest checked
    report = ({"editions": planned["editions"], "due": len(uk_queue), "looked_up": 0, "found": 0, "not_found": 0,
               "not_saved": 0, "stopped": None, "calls_used_today": used, "daily_cap": NEW_LINE_DAILY_CAP}
              if uk_on else {"looked_up": 0, "stopped": None, "calls_used_today": used, "daily_cap": NEW_LINE_DAILY_CAP})
    us = {"market": "EBAY_US", "due": len(us_queue), "looked_up": 0, "found": 0, "not_found": 0, "not_saved": 0,
          "after_uk": 0, "stopped": None, "min_sellers": US_MIN_SELLERS}
    if us_on:
        report["us"] = us
        if not us_ready:
            us["reason"] = "MIGRATION_MISSING"
    if not uk_queue and not us_queue:
        report["reason"] = "NOTHING_DUE"
        if us_ready:
            us["reason"] = "NOTHING_DUE"
        return report
    if used >= NEW_LINE_DAILY_CAP:
        report["reason"] = "DAILY_CALL_LIMIT"
        if us_ready:
            us["reason"] = "DAILY_CALL_LIMIT"
        return report
    gate = await window_plan(pool, actor, settings, now=now, quota_reader=quota_reader)
    report["ebay_window"] = gate["plan"]
    if gate["reason"]:
        report["reason"] = gate["reason"]
        if us_ready:
            us["reason"] = gate["reason"]
        return report
    guard = PassGuard(pool, actor, budget=gate["budget"], start=gate["start"])
    report["pass_call_budget"] = gate["budget"]
    attached = [svc for svc in (service, us_service) if svc is not None]
    for svc in attached:
        guard.attach(svc)
    try:
        return await _work(pool, settings, actor, service, us_service, fx_provider, clock, report, us, us_ready,
                           uk_queue, us_queue, guard, gate["reset"], today)
    finally:
        for svc in attached:
            _detach(svc)


async def _work(pool, settings, actor, service, us_service, fx_provider, clock, report, us, us_ready,
                uk_queue, us_queue, guard, reset, today) -> dict:
    uk_service = None
    state: dict[str, Any] = {"fx": None, "fx_asked": False, "us_service": us_service, "us_off": None}
    room = AUTO_MAX_EDITIONS

    async def us_lookup(target: Any) -> str | None:
        """One eBay US look-up and its save. Returns a stop reason, or None to carry on."""
        nonlocal room
        if state["us_off"]:
            return None
        if not state["fx_asked"]:
            state["fx_asked"] = True
            state["fx"] = await usd_rate(fx_provider or EcbHistoricalFxProvider(), now=clock())
            if state["fx"] is None:
                state["us_off"] = us["reason"] = "FX_RATE_UNAVAILABLE"
                return None
            us["fx_rate"] = str(state["fx"]["rate"])
        if guard.left < CALLS_PER_EDITION:
            state["us_off"] = us["reason"] = "PASS_CALL_LIMIT"
            return None
        if state["us_service"] is None:
            state["us_service"] = _service(settings, str(actor), pool, us=True, guard=guard)
        room -= 1
        try:
            result = await state["us_service"].get(target)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # What was saved stays saved; the US part is retried by the next pass.
            log.error("BOOK_ASKING_US_FAILED type=%s", type(exc).__name__)
            state["us_off"] = us["reason"] = type(exc).__name__
            return None
        row = us_stored(result, target, state["fx"], now=clock())
        if row is None:
            reason = result.get("reason") or "NOT_CONCLUDED"
            if reason in STOP_REASONS:
                us["stopped"] = reason
                return reason
            _us_unconcluded[target.catalogue_id] = today
            us["not_saved"] += 1
            return None
        async with user_connection(pool, actor, f"book-asking-us:{uuid4()}") as connection:
            await require_platform_admin(connection)
            outcome = await connection.execute(SAVE_US_SQL, *row)
        if isinstance(outcome, str) and outcome.endswith(" 0"):
            # The UK row changed meanwhile (for example a UK price was found): nothing is overwritten.
            us["not_saved"] += 1
            return None
        us["looked_up"] += 1
        us["found" if row[2] == "AVAILABLE" else "not_found"] += 1
        return None

    work = (_interleave([("UK", e) for e in uk_queue if e["in_stock"]], [("US", e) for e in us_queue if e["in_stock"]])
            + _interleave([("UK", e) for e in uk_queue if not e["in_stock"]],
                          [("US", e) for e in us_queue if not e["in_stock"]]))
    stopped = None
    for market, edition in work:
        if room < 1:
            break
        target = edition["target"]
        if market == "US":
            if state["us_off"]:
                continue
            stopped = await us_lookup(target)
            if stopped:
                break
            continue
        if guard.left < CALLS_PER_EDITION:
            report["pass_call_limit_reached"] = True
            break
        uk_service = uk_service or service or _service(settings, str(actor), pool, guard=guard)
        room -= 1
        result = await uk_service.get(target)
        row = stored(result, target, now=clock())
        if row is None:
            reason = result.get("reason") or "NOT_CONCLUDED"
            if reason in STOP_REASONS:
                stopped = report["stopped"] = reason
                break
            _auto_unconcluded[target.catalogue_id] = today
            report["not_saved"] += 1
            continue
        async with user_connection(pool, actor, f"book-asking-auto:{uuid4()}") as connection:
            await require_platform_admin(connection)
            await save_uk(connection, row)
        report["looked_up"] += 1
        report["found" if row[2] == "AVAILABLE" else "not_found"] += 1
        if row[2] == "NO_EXACT_LISTINGS" and us_ready and room > 0:
            before = us["looked_up"] + us["not_saved"]
            stopped = await us_lookup(target)
            us["after_uk"] += us["looked_up"] + us["not_saved"] - before
            if stopped:
                report["stopped"] = stopped
                break
    if us_ready and not us.get("reason") and not (us["looked_up"] or us["not_saved"] or us["stopped"]):
        us["reason"] = "NOTHING_DUE" if not us_queue and not state["fx_asked"] else "NO_ROOM_THIS_PASS"
    report["pass_calls"] = guard.calls
    await _stop_for_provider(pool, actor, stopped, tuple(s for s in (uk_service, state["us_service"]) if s is not None),
                             clock(), reset, report, market="EBAY_GB+EBAY_US")
    return report


async def auto_pass(pool: Any, settings: Any, actor: Any, *, service: Any = None, us_service: Any = None,
                    fx_provider: Any = None, clock: Any = None, quota_reader: Any = None) -> dict | None:
    """Catalogue-pass hook. Does nothing with both switches off; never raises (except cancellation).

    Every result already saved stays saved when a later edition fails, times out or the day's calls
    run out; the next pass carries on from the same queue, because a saved row is no longer due.
    """
    if not (auto_enabled() or us_enabled()):
        return None
    clock = clock or (lambda: datetime.now(timezone.utc))
    try:
        if operator_bulk_hold_requested():
            report = {"reason": "OPERATOR_BULK_HOLD", "looked_up": 0}
        elif service is None and us_service is None and not (
                getattr(settings, "ebay_client_id", None) and getattr(settings, "ebay_client_secret", None)
                and getattr(settings, "ebay_marketplace_id", None) == "EBAY_GB"):
            report = {"reason": "CREDENTIALS_REQUIRED", "looked_up": 0}
        else:
            if _backing_off(clock()):
                report = _backoff_report()
            elif _in_flight["on"]:
                report = {"reason": "BOOK_ASKING_RUNNING", "looked_up": 0}
            else:
                _in_flight["on"] = True
                try:
                    report = await asyncio.wait_for(
                        _pass(pool, settings, actor, service, us_service, fx_provider, clock, quota_reader),
                        timeout=AUTO_TIMEOUT_SECONDS)
                finally:
                    _in_flight["on"] = False
        log.warning("BOOK_ASKING_AUTO %s", json.dumps(report, sort_keys=True))
        return report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = "TIMEOUT" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
        log.error("BOOK_ASKING_AUTO_FAILED reason=%s", reason)
        return {"reason": reason, "looked_up": 0}
