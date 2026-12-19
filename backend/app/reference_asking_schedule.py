"""Hourly UK eBay asking-price collection, stock first.

Owner rule (28 Nov 2026): the first price for a card is the average of what
UK sellers are asking on eBay, checked against Cardmarket. Until now nothing
collected those asking prices on a schedule, so the rule had no data.

This module only chooses which cards to ask about and when. Every Browse
call, quota reservation, identity check, median and outlier rule stays in
``reference_asking_backfill`` and ``reference_asking_estimator``. It writes
asking evidence for catalogue references only: never inventory rows, Store
Prices, Shopify, ownership or sold observations.

Priority each run (owner decision A2, 1 Dec 2026; the arithmetic is in
``ebay_budget``):
  1. cards the business holds as approved stock, never displaced;
  2. asked-for products (the list arrives in a later package);
  3. the rotation claims in the owner's order, each taking its share of the
     run from its own lines' highest Cardmarket guide values.
A card is skipped while it has a current asking price, and for three days
after it was last asked about, so one card that eBay cannot price does not
spend the allowance again every hour.

Owner decision (28 Nov 2026): cards under GBP 3 that Cardmarket already
prices are not asked about. They rarely have three UK sellers, and on 28 Nov
they took 37% of the calls for 19 prices; their Cardmarket guide stands.

The selection is four small reads combined in Python. One statement joining
stock, both price tables and every catalogue card took 11 to 62 seconds in
production; each read below is an index lookup or a bounded top-N.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .access_control import require_platform_admin
from .db import user_connection
from .ebay_budget import (
    ASKED_FOR, ASKED_FOR_HOLD_BACK, CLAIMS, DEFAULT_CALLS_PER_SLOT, NO_CARDMARKET, SLOTS_PER_RUN, STOCK, claim_of,
    held_back, runs_until_release, slots_for_run,
)
from . import catalogue_asking, figure_market, no_cardmarket_asking
from .ebay_official_client import EbayOfficialClient
from .reference_applicability import DIGITAL_REFERENCE_SQL
from .reference_asking_backfill import (
    BackfillStop, MAX_DAILY, MAX_TARGET_REFERENCES, backfill_reference_asking,
)
from .reference_asking_display import CARDMARKET_SOURCES
from .reference_asking_estimator import _GRADE_ASPECTS, _aspects, estimate_reference_asking_price

log = logging.getLogger(__name__)

KEYS = ("provider", "system_code", "language", "provider_id")
SYSTEMS = ["POKEMON_TCG", "ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_MASTERS",
           "DRAGON_BALL_SUPER_FUSION_WORLD"]
LANGUAGES = ["English", "Japanese"]
TARGETS_PER_RUN = MAX_TARGET_REFERENCES
# One search plus at most six item details per card.
MAX_QUERIES_PER_RUN = TARGETS_PER_RUN * 7
ATTEMPT_MEMORY = timedelta(days=3)
RUN_TIMEOUT_SECONDS = 600
RUN_EVERY_MINUTES = 15
DAILY_HEADROOM = 10
# How many of the highest guide values are considered beyond stock each run,
# and how many candidates are checked against the catalogue per run. With a
# 4,500-call day (about 2,400 cards) a 2,000-card pool was used up within a
# day and then sat out the three-day memory; 15,000 per price table covers
# every card with a guide of GBP 3 or more (28 Nov 2026: 12,321 price rows,
# 9,216 distinct cards, about 3.7 days of asking at 2,400 cards a day).
CATALOGUE_POOL = 15000
VALIDATE_LIMIT = 200
# Cards whose current Cardmarket guide is below this are not asked about.
MIN_GUIDE_MINOR = 300
# The pool read scans both price tables (about 126 MB). Cold, it took 6-12 s
# on 28 Nov 2026 and passed the 15 s statement limit while other jobs ran, so
# every pass failed before asking eBay anything. Guide values change daily,
# so the pool is read at most once an hour and kept in memory; the selection
# reads get their own longer limit. Busy cards are still left out every pass.
POOL_REFRESH = timedelta(hours=1)
SELECTION_TIMEOUT_SECONDS = 60
SELECTION_TIMEOUT_SQL = "set local statement_timeout = '60s'"
_pool_cache: dict = {"read_at": None, "rows": None}

STATE_SQL = """select
 max(started_at) filter (where actor_user_id=$1
   and jsonb_typeof(report#>'{scope,reference_keys}')='array') as last_started,
 coalesce(sum(requests) filter (
   where budget_day=(clock_timestamp() at time zone 'UTC')::date),0)::integer as used_today,
 coalesce(sum(requests) filter (where actor_user_id=$1 and requests>0
   and budget_day=(clock_timestamp() at time zone 'UTC')::date
   and jsonb_typeof(report#>'{scope,reference_keys}')='array'),0)::integer as paced_requests,
 coalesce(sum(jsonb_array_length(case when jsonb_typeof(report#>'{scope,reference_keys}')='array'
   then report#>'{scope,reference_keys}' else '[]'::jsonb end)) filter (where actor_user_id=$1 and requests>0
   and budget_day=(clock_timestamp() at time zone 'UTC')::date),0)::integer as paced_targets
,
 count(*) filter (where budget_day=(clock_timestamp() at time zone 'UTC')::date
   and report->>'provider_status'='429')::integer as throttled_today,
 coalesce(sum(requests) filter (where budget_day=(clock_timestamp() at time zone 'UTC')::date
   and report ? 'job'),0)::integer as others_used_today
 from tcg.reference_asking_runs
 where started_at>=clock_timestamp()-interval '2 days'"""

# Reference cards for approved stock. ``held`` carries plain columns so both
# joins are equality joins on indexed or hashable values.
STOCK_SQL = """with held as materialized (
 select distinct i.language,lower(p.name) as name,lower(p.set_name) as set_name,
  upper(replace(p.card_number,' ','')) as card_number,
  case p.game when 'Pokemon' then 'POKEMON_TCG' when 'One Piece' then 'ONE_PIECE_CARD_GAME'
   when 'Dragon Ball Super' then 'DRAGON_BALL_SUPER_MASTERS'
   when 'Dragon Ball Super Fusion World' then 'DRAGON_BALL_SUPER_FUSION_WORLD' end as system_code
 from tcg.inventory_items i
 join tcg.catalogue_products p on p.id=i.catalogue_id and p.product_type='CARD'
 where i.status='APPROVED'
)
select r.provider,r.system_code,r.language,r.provider_id
 from held h
 join tcg.reference_cards r on r.system_code=h.system_code and r.language=h.language
  and lower(r.name)=h.name and r.provider='TCGdex'
 join tcg.reference_sets s on (s.provider,s.system_code,s.language,s.set_id)=
  (r.provider,r.system_code,r.language,r.set_id)
 where h.system_code='POKEMON_TCG' and lower(s.name)=h.set_name
union
select r.provider,r.system_code,r.language,r.provider_id
 from held h
 join tcg.reference_cards r on r.system_code=h.system_code and r.language=h.language
  and r.card_number=h.card_number
 where h.system_code<>'POKEMON_TCG'
  and (r.provider='Bandai Official'
       or (r.provider='Punk Records' and r.system_code='ONE_PIECE_CARD_GAME'))"""

TOP_GUIDE_SQL = """(select provider,system_code,language,provider_id,market_value_minor as guide_minor
  from tcg.reference_market_prices
  where market_value_minor>=$4 and system_code=any($1::text[]) and language=any($2::text[])
  order by market_value_minor desc limit $3)
union all
(select provider,system_code,language,provider_id,market_value_minor as guide_minor
  from tcg.reference_catalogue_prices
  where market_value_minor>=$4 and system_code=any($1::text[]) and language=any($2::text[])
  order by market_value_minor desc limit $3)"""

# The current Cardmarket guide of each stock card, if any: primary-key reads
# of the two price tables for the stock keys only. A price from another
# source, or an expired one, does not count.
STOCK_GUIDE_SQL = """with wanted as materialized (
 select * from jsonb_to_recordset($1::jsonb) as x(
   provider text,system_code text,language text,provider_id text)
)
select w.provider,w.system_code,w.language,w.provider_id,
 greatest(
  case when m.expires_at>now() and m.quotes->0->>'source'=any($2::text[]) then m.market_value_minor end,
  case when b.expires_at>now() and b.quotes->0->>'source'=any($2::text[]) then b.market_value_minor end
 ) as cardmarket_minor
 from wanted w
 left join tcg.reference_market_prices m using(provider,system_code,language,provider_id)
 left join tcg.reference_catalogue_prices b using(provider,system_code,language,provider_id)"""

# Cards with a current asking price, and cards the collector already moved
# past since $1. The row comparison is the collector's own cursor order.
BUSY_SQL = """select provider,system_code,language,provider_id
 from tcg.reference_asking_prices where expires_at>now()
union
select k->>0,k->>1,k->>2,k->>3
 from tcg.reference_asking_runs run,
  jsonb_array_elements(run.report#>'{scope,reference_keys}') k
 where run.started_at>=$1
  and jsonb_typeof(run.report#>'{scope,reference_keys}')='array'
  and (run.status='COMPLETE' or (jsonb_typeof(run.report->'cursor')='array'
    and (k->>0,k->>1,k->>2,k->>3)<=(run.report->'cursor'->>0,run.report->'cursor'->>1,
      run.report->'cursor'->>2,run.report->'cursor'->>3)))"""

# Plan 28 stage 2 (11 Dec 2026), behind TCG_ASKING_DEAD_END_BACKOFF_ENABLED (default off): a card
# asked about on 2 or more days in the last 60 that never got a price since its first try is a dead
# end (fewer than 3 UK sellers). It is asked again 14 days after its last try, and after 3 or more
# tries only every 30 days: a slow re-check, so a card that later gains sellers is still found.
# Stock and asked-for cards are never held back. Measured 11 Dec: 2,490 cards had been asked on 3+
# days in 60, and 88% of them never priced.
DEAD_END_LOOKBACK = timedelta(days=60)
DEAD_END_AFTER_TWO = timedelta(days=14)
DEAD_END_AFTER_THREE = timedelta(days=30)
DEAD_END_SQL = """with tried as (
 select k->>0 as provider,k->>1 as system_code,k->>2 as language,k->>3 as provider_id,run.started_at
 from tcg.reference_asking_runs run,
  jsonb_array_elements(run.report#>'{scope,reference_keys}') k
 where run.started_at>=$1
  and jsonb_typeof(run.report#>'{scope,reference_keys}')='array'
  and (run.status='COMPLETE' or (jsonb_typeof(run.report->'cursor')='array'
    and (k->>0,k->>1,k->>2,k->>3)<=(run.report->'cursor'->>0,run.report->'cursor'->>1,
      run.report->'cursor'->>2,run.report->'cursor'->>3)))
), per as (
 select provider,system_code,language,provider_id,count(distinct started_at::date) as attempts,
  max(started_at) as last_attempt,min(started_at) as first_attempt
 from tried group by 1,2,3,4
)
select provider,system_code,language,provider_id
 from per
 where ((attempts>=3 and last_attempt>$3) or (attempts=2 and last_attempt>$2))
  and not exists (select 1 from tcg.reference_asking_history h
   where (h.provider,h.system_code,h.language,h.provider_id)=(per.provider,per.system_code,per.language,per.provider_id)
    and h.observed_at>=per.first_attempt)"""

VALID_SQL = f"""with wanted as materialized (
 select * from jsonb_to_recordset($1::jsonb) as x(
   provider text,system_code text,language text,provider_id text)
)
select r.provider,r.system_code,r.language,r.provider_id,
 greatest(coalesce(m.market_value_minor,0),coalesce(b.market_value_minor,0)) as guide_minor
 from wanted w
 join tcg.reference_cards r using(provider,system_code,language,provider_id)
 join tcg.reference_sets s using(provider,system_code,language,set_id)
 left join tcg.reference_market_prices m using(provider,system_code,language,provider_id)
 left join tcg.reference_catalogue_prices b using(provider,system_code,language,provider_id)
 where (r.language=any($2::text[]) or (r.language='Unknown' and r.system_code=any($3::text[])))
  and (s.release_date is null or s.release_date<=current_date)
  and not ({DIGITAL_REFERENCE_SQL})"""


# Owner rule 7 Dec 2026 ("eBay asking unless fewer than 3 sellers"), behind its own setting
# (asking_wide_stock_enabled, default off): held DRAFT cards count as stock, the under-GBP-3 "cheap"
# skip is dropped and library-made Masters cards ("Dragon Ball Super Masters") are recognised. The
# whole day's Browse use (this schedule and any later exact-number query) is then capped at
# WIDE_DAILY_CAP. Order is unchanged: stock by guide value, highest first, so the cheapest come last,
# and a card asked about in the last three days is left out (BUSY_SQL).
WIDE_DAILY_CAP = 2500
# Owner, 11 Dec 2026: the wide day may use up to eBay's full allowance (4,500 after the 500
# headroom), set by TCG_ASKING_WIDE_DAILY_CAP (default 2,500, so nothing changes until it is
# raised). Above 2,500 two guards apply:
# * the other ledger callers (book and new-line prices, graded markers, probes: rows with a
#   report job) keep OTHER_CALLERS_RESERVE calls, less what they used today, until the asked-for
#   release hour (20:00 UTC), so a full asking day cannot starve them;
# * a 429 watch: once eBay has answered "too many requests" today, the day steps back down to
#   WIDE_DAILY_CAP and EBAY_ASKING_429_STEP_DOWN is logged (once an hour).
OTHER_CALLERS_RESERVE = 500
# Lead, 7 Dec 2026: in wide mode ask about the exact printing that is held, never every printing
# that shares its number (an un-held parallel is not priced, 30 Nov rule). The held card's own
# VERIFIED printing link names it: the '' link, or the one keyed with the card's own finish (the
# same links the one market price reads). A held card with no such link is left out: it cannot be
# priced until it is linked.
WIDE_STOCK_SQL = """select distinct m.source_provider as provider, m.system_code, m.provider_language as language,
       m.provider_id
 from tcg.inventory_items i
 join tcg.catalogue_products p on p.id=i.catalogue_id and p.product_type='CARD'
 join tcg.provider_catalogue_mappings m on m.catalogue_id=p.id and m.provider_entity_type='CARD_PRINTING'
  and m.match_status='VERIFIED' and m.provider_language=p.language and m.provider_variant_key in ('',p.variant)
 where i.status in ('APPROVED','DRAFT')
  and m.system_code in ('POKEMON_TCG','ONE_PIECE_CARD_GAME','DRAGON_BALL_SUPER_MASTERS',
                        'DRAGON_BALL_SUPER_FUSION_WORLD')"""
# The asked-for hold-back scales with the day: 900 of 4,500 is 500 of 2,500. Without this, a day
# whose use passed 1,600 before the wide cap came on had nothing left outside the hold-back.
SKIP_LOG_EVERY = timedelta(hours=1)
_last_skip_log = {"at": None}


def reserve_for(cap: int) -> int:
    return ASKED_FOR_HOLD_BACK * min(cap, MAX_DAILY) // MAX_DAILY


def log_skip(now, reason, **detail):
    """EBAY_ASKING_SCHEDULE_SKIPPED at most once an hour, so a stalled schedule is visible."""
    last = _last_skip_log["at"]
    if last is not None and timedelta(0) <= now - last < SKIP_LOG_EVERY:
        return False
    _last_skip_log["at"] = now
    log.warning("EBAY_ASKING_SCHEDULE_SKIPPED %s", json.dumps({"reason": reason, **detail}, sort_keys=True,
                                                              default=str))
    return True


_last_step_down_log = {"at": None}


def log_step_down(now, **detail):
    """EBAY_ASKING_429_STEP_DOWN at most once an hour while today's cap is stepped down."""
    last = _last_step_down_log["at"]
    if last is not None and timedelta(0) <= now - last < SKIP_LOG_EVERY:
        return False
    _last_step_down_log["at"] = now
    log.warning("EBAY_ASKING_429_STEP_DOWN %s", json.dumps(detail, sort_keys=True, default=str))
    return True


def wide_stock(settings) -> bool:
    return bool(getattr(settings, "asking_wide_stock_enabled", False))


def wide_cap_setting(settings) -> int:
    value = getattr(settings, "asking_wide_daily_cap", WIDE_DAILY_CAP)
    return min(MAX_DAILY, max(WIDE_DAILY_CAP, value)) if type(value) is int else WIDE_DAILY_CAP


def daily_cap(settings, *, throttled=False, others_used=0, now=None) -> int:
    """Today's Browse ceiling for the asking schedule."""
    if not wide_stock(settings):
        return MAX_DAILY
    cap = wide_cap_setting(settings)
    if cap <= WIDE_DAILY_CAP:
        return cap
    if throttled:
        return WIDE_DAILY_CAP
    if now is None or runs_until_release(now) > 0:
        cap -= max(0, OTHER_CALLERS_RESERVE - max(0, others_used))
    return max(WIDE_DAILY_CAP, cap)


def schedule_enabled(settings):
    """Collection needs the UK eBay application and the shop postcode."""
    return bool(getattr(settings, "ebay_asking_schedule_enabled", True)
                and getattr(settings, "ebay_client_id", None)
                and getattr(settings, "ebay_client_secret", None)
                and getattr(settings, "ebay_marketplace_id", None) == "EBAY_GB"
                and getattr(settings, "ebay_origin_postcode", None)
                and getattr(settings, "catalogue_maintenance_actor_user_id", None))


def schedule_due(last_started, now, used_today, *, cap=MAX_DAILY):
    """One bounded run per quarter hour while today's allowance has room.

    A run spends about 40 to 175 Browse calls on 25 cards. Hourly runs left
    half of a 2,000-call day unused and took a day to pass over stock.
    """
    if used_today >= cap - DAILY_HEADROOM:
        return False
    now = now.astimezone(timezone.utc)
    slot = now.replace(minute=now.minute - now.minute % RUN_EVERY_MINUTES, second=0, microsecond=0)
    return last_started is None or last_started < slot


def _key(row):
    return tuple(row[name] for name in KEYS)


def cheap_stock(guide_rows, *, floor=MIN_GUIDE_MINOR):
    """Stock keys whose current Cardmarket guide is above zero and below the floor.

    A stock card with no current Cardmarket guide is never cheap: eBay is
    its only possible price, so it stays in the queue.
    """
    return {_key(row) for row in guide_rows
            if type(row.get("cardmarket_minor")) is int and 0 < row["cardmarket_minor"] < floor}


def candidate_keys(stock_rows, guide_rows, busy_rows, *, asked_rows=(), limit=VALIDATE_LIMIT,
                   dead_end_rows=(), no_cardmarket_stock=(), no_cardmarket_rows=()):
    """Stock first, asked-for next, then each claim's highest guide values.

    Returns ``(keys, held)``: an ordered, de-duplicated list and the set of
    keys that are stock. Busy cards are left out. A stock card is never
    crowded out, and every rotation claim brings its own candidates, so one
    line's high values cannot push another line out before validation.

    The NO_CARDMARKET claim (lines with no guide) takes its held stock first,
    never rested, then its rotation rows in the order given. Its stock is not
    in ``held``: it spends the claim's share, never the stock claim's calls.
    """
    busy = {_key(row) for row in busy_rows}
    # Dead ends rest only in the rotation claims: stock and asked-for are never held back.
    resting = {_key(row) for row in dead_end_rows}
    held = {_key(row) for row in stock_rows} - busy
    ordered = sorted(held)
    seen = set(ordered)
    for row in asked_rows:
        key = _key(row)
        if key not in busy and key not in seen:
            seen.add(key)
            ordered.append(key)
    per_claim = max(0, limit - len(ordered))
    taken = {claim.name: [] for claim in CLAIMS}
    for row in sorted(guide_rows, key=lambda row: (-row["guide_minor"], _key(row))):
        key, claim = _key(row), claim_of(row["system_code"])
        if key in busy or key in resting or key in seen or claim is None or len(taken[claim]) >= per_claim:
            continue
        seen.add(key)
        taken[claim].append(key)
    for rows, rest in ((no_cardmarket_stock, False), (no_cardmarket_rows, True)):
        for row in rows:
            key = _key(row)
            if (key in busy or (rest and key in resting) or key in seen
                    or claim_of(key[1]) != NO_CARDMARKET or len(taken[NO_CARDMARKET]) >= per_claim):
                continue
            seen.add(key)
            taken[NO_CARDMARKET].append(key)
    for claim in CLAIMS:
        ordered.extend(taken[claim.name])
    return ordered, held


def claim_queues(valid_rows, held, asked=(), no_cardmarket_order=()):
    """Validated cards waiting in each claim: ``{claim name: [key, ...]}``.

    Stock and the rotation claims are ordered by guide value, highest first;
    asked-for keeps the order its list gave, and so does the NO_CARDMARKET
    claim when ``no_cardmarket_order`` is given (its held stock first). A card
    is in one queue only.
    """
    asked_order = {tuple(key): position for position, key in enumerate(asked)}
    queues = {claim.name: [] for claim in CLAIMS}
    for row in sorted(valid_rows, key=lambda row: (-row["guide_minor"], _key(row))):
        key = _key(row)
        claim = STOCK if key in held else ASKED_FOR if key in asked_order else claim_of(key[1])
        if claim is not None:
            queues[claim].append(list(key))
    queues[ASKED_FOR].sort(key=lambda key: asked_order[tuple(key)])
    if no_cardmarket_order:
        order = {tuple(key): position for position, key in enumerate(no_cardmarket_order)}
        queues[NO_CARDMARKET].sort(key=lambda key: (order.get(tuple(key), len(order)), key))
    return queues


def target_keys(queues, slots):
    """Exact reference keys for the collector, bounded by its own limits.

    Each claim contributes the slots it was given, in the owner's order, so
    if the size limit drops anything it drops the lowest claim's last card.
    """
    keys = [key for claim in CLAIMS for key in queues[claim.name][:slots.get(claim.name, 0)]]
    keys = keys[:TARGETS_PER_RUN]
    while keys and len(json.dumps(keys, ensure_ascii=False).encode()) > 4000:
        keys.pop()
    return keys


def calls_per_slot(paced_requests, paced_targets):
    """Today's own calls per chosen card, for turning calls into card slots."""
    if not paced_targets or not paced_requests:
        return DEFAULT_CALLS_PER_SLOT
    return paced_requests / paced_targets


def run_call_limit(slots, used_today, now, asked_used_today=0, *, cap=MAX_DAILY):
    """The most Browse calls this run may reserve.

    Stock and rotation cards may not spend the calls held back for asked-for
    cards; a run that carries asked-for cards may use all that is left.
    """
    remaining = max(0, cap - DAILY_HEADROOM - used_today)
    if not slots.get(ASKED_FOR):
        remaining -= held_back(remaining, now, asked_used_today, reserve=reserve_for(cap))
    return max(1, min(MAX_QUERIES_PER_RUN, remaining))


async def no_asked_for(connection, now):
    """Asked-for list: products a seller scanned or opened today.

    The interface a later package fills. It returns ``(rows, used_today)``:
    reference rows with the ``KEYS`` columns in the order they should be
    asked about, and how many of today's calls asked-for cards have already
    used (that much of the hold-back is spent). Today the list is empty.
    """
    return [], 0


def run_summary(report, targets, held, slots=None):
    stats = report.get("stats") or {}
    return {"status": report.get("status"), "stop_reason": report.get("stop_reason"),
            "run_id": report.get("run_id"), "targets": targets, "stock_targets": held,
            "slots": {name: count for name, count in (slots or {}).items() if count},
            "requests": report.get("session_requests"),
            "searched": stats.get("collected"), "priced": stats.get("matched"),
            "written": stats.get("written"), "by_line": report.get("by_line") or {},
            "rejections": report.get("rejections")}


LOGGED_ASPECTS = ("set", "language", "card number", "finish", "card condition", "features", "rarity")


def log_listing_outcomes(reference, details, estimate, observed):
    """One log line per listing read, and one per card: what was decided.

    This is how the matching rules are tuned from real listings. It logs the
    public title, price and a few item specifics; never the seller.
    """
    card = "/".join(str(reference.get(name)) for name in ("system_code", "language", "provider_id"))
    for row in details:
        single = estimate_reference_asking_price(reference, [row], observed_at=observed, now=observed)
        aspects = _aspects(row)
        price = row.get("price") if isinstance(row.get("price"), dict) else {}
        log.warning("EBAY_ASKING_LISTING %s", json.dumps({
            "card": card, "decision": next(iter(single["rejection_counts"]), "ACCEPTED"),
            "title": str(row.get("title", ""))[:110], "price": price.get("value"),
            "condition": str(row.get("condition") or "")[:40], "condition_id": row.get("conditionId"),
            "specifics": {name: aspects[name][:60] for name in LOGGED_ASPECTS if name in aspects},
            "grading": {name: aspects[name][:40] for name in _GRADE_ASPECTS if name in aspects},
            "other_specifics": sorted(name for name in aspects if name not in LOGGED_ASPECTS)[:20],
        }, ensure_ascii=False, sort_keys=True))
    log.warning("EBAY_ASKING_CARD %s", json.dumps({
        "card": card, "name": reference.get("name"), "number": reference.get("card_number"),
        "set": reference.get("set_name"), "status": estimate.get("status"),
        "listings_read": len(details), "sellers": estimate.get("seller_count"),
        "estimate_minor": estimate.get("estimate_minor"),
    }, ensure_ascii=False, sort_keys=True))


async def catalogue_pool(connection, now):
    """The £3+ guide pool, read at most once per POOL_REFRESH and kept in memory."""
    read_at, rows = _pool_cache["read_at"], _pool_cache["rows"]
    if rows is not None and read_at is not None and timedelta(0) <= now - read_at < POOL_REFRESH:
        return rows
    fetched = await connection.fetch(TOP_GUIDE_SQL, SYSTEMS, LANGUAGES, CATALOGUE_POOL, MIN_GUIDE_MINOR,
                                     timeout=SELECTION_TIMEOUT_SECONDS)
    rows = [{**{name: row[name] for name in KEYS}, "guide_minor": row["guide_minor"]} for row in fetched]
    _pool_cache.update(read_at=now, rows=rows)
    return rows


def dead_end_backoff(settings) -> bool:
    return bool(getattr(settings, "asking_dead_end_backoff_enabled", False))


def no_cardmarket_feed(settings) -> bool:
    return no_cardmarket_asking.feed_enabled(settings)


def batch_details(settings) -> bool:
    return bool(getattr(settings, "asking_batch_details_enabled", False))


async def choose_targets(connection, now, *, used_today=0, per_slot=DEFAULT_CALLS_PER_SLOT,
                         asked_for=no_asked_for, wide=False, backoff=False, cap=None, no_cardmarket=False,
                         sports=False):
    """This run's cards: ``(targets, stock target count, plan)``.

    ``plan`` holds the slots each claim was given and the run's call limit. With ``sports`` (and
    ``no_cardmarket``) held football cards take the NO_CARDMARKET claim's first slots, ahead of the
    Naruto rotation; they are returned in ``plan["catalogue_targets"]`` for catalogue_asking.
    """
    if cap is None:
        cap = min(MAX_DAILY, WIDE_DAILY_CAP) if wide else MAX_DAILY
    budget = cap - DAILY_HEADROOM
    reserve = reserve_for(cap)
    asked_rows, asked_used = await asked_for(connection, now)
    # With every claim full, would this run get any slot at all? If not (the
    # calls outside the hold-back are spent), skip the selection reads.
    everything = {claim.name: SLOTS_PER_RUN for claim in CLAIMS if asked_rows or claim.name != ASKED_FOR}
    if not any(slots_for_run(everything, used_today, now, budget, asked_used_today=asked_used,
                             calls_per_slot=per_slot, reserve=reserve).values()):
        return [], 0, {"skip": "NO_CALLS_OUTSIDE_HOLD_BACK", "reserve": reserve}
    # Background selection only: its reads may take longer than a request.
    await connection.execute(SELECTION_TIMEOUT_SQL)
    stock = await connection.fetch(WIDE_STOCK_SQL if wide else STOCK_SQL, timeout=SELECTION_TIMEOUT_SECONDS)
    if stock and not wide:
        stock_keys = [dict(zip(KEYS, _key(row))) for row in stock]
        guides = await connection.fetch(STOCK_GUIDE_SQL, json.dumps(stock_keys), sorted(CARDMARKET_SOURCES),
                                        timeout=SELECTION_TIMEOUT_SECONDS)
        cheap = cheap_stock(guides)
        stock = [row for row in stock if _key(row) not in cheap]
    guide = await catalogue_pool(connection, now)
    busy = await connection.fetch(BUSY_SQL, now - ATTEMPT_MEMORY, timeout=SELECTION_TIMEOUT_SECONDS)
    resting = (await connection.fetch(DEAD_END_SQL, now - DEAD_END_LOOKBACK, now - DEAD_END_AFTER_TWO,
                                      now - DEAD_END_AFTER_THREE, timeout=SELECTION_TIMEOUT_SECONDS)
               if backoff else [])
    nocm_stock, nocm_pool, nocm_catalogue = [], [], None
    if no_cardmarket:
        nocm_stock = await no_cardmarket_asking.naruto_stock(connection, timeout=SELECTION_TIMEOUT_SECONDS)
        nocm_pool = await no_cardmarket_asking.naruto_pool(connection, now, timeout=SELECTION_TIMEOUT_SECONDS)
        nocm_catalogue = await no_cardmarket_asking.catalogue_stock(connection, timeout=SELECTION_TIMEOUT_SECONDS)
    sports_ready, sports_refused = [], {}
    if no_cardmarket and sports:
        sports_ready, sports_refused = await catalogue_asking.held_targets(
            connection, now, timeout=SELECTION_TIMEOUT_SECONDS)
    candidates, held = candidate_keys(stock, guide, busy, asked_rows=asked_rows, dead_end_rows=resting,
                                      no_cardmarket_stock=nocm_stock, no_cardmarket_rows=nocm_pool)
    if not candidates and not sports_ready:
        return [], 0, {"skip": "NO_CANDIDATES", "reserve": reserve}
    wanted = [dict(zip(KEYS, key)) for key in candidates]
    unknown_ok = no_cardmarket_asking.UNKNOWN_LANGUAGE_SYSTEMS if no_cardmarket else []
    valid = (await connection.fetch(VALID_SQL, json.dumps(wanted), LANGUAGES, unknown_ok,
                                    timeout=SELECTION_TIMEOUT_SECONDS) if candidates else [])
    queues = claim_queues(valid, held, [_key(row) for row in asked_rows],
                          [key for key in candidates if claim_of(key[1]) == NO_CARDMARKET] if no_cardmarket else ())
    due = {name: len(queue) for name, queue in queues.items()}
    # Held football cards wait at the front of the NO_CARDMARKET claim: the claim's share is the
    # same, they only come before the Naruto rotation inside it.
    due[NO_CARDMARKET] += len(sports_ready)
    slots = slots_for_run(due, used_today, now, budget,
                          asked_used_today=asked_used, calls_per_slot=per_slot, reserve=reserve)
    sports_slots = min(len(sports_ready), slots.get(NO_CARDMARKET, 0), catalogue_asking.MAX_TARGETS)
    targets = target_keys(queues, {**slots, NO_CARDMARKET: slots.get(NO_CARDMARKET, 0) - sports_slots})
    if not targets and not sports_slots:
        return [], 0, {"skip": "NO_CANDIDATES", "reserve": reserve}
    plan = {"slots": slots, "max_queries": run_call_limit(slots, used_today, now, asked_used, cap=cap)}
    if sports:
        plan["catalogue_targets"] = sports_ready[:sports_slots]
        plan["sports_cards"] = {"held_ready": len(sports_ready), "asking": sports_slots, "refused": sports_refused}
    if backoff:
        plan["dead_ends_resting"] = len(resting)
    if no_cardmarket:
        stock_keys = {_key(row) for row in nocm_stock}
        plan["no_cardmarket"] = {
            "stock_held": len(stock_keys), "pool": len(nocm_pool),
            "queued": len(queues[NO_CARDMARKET]),
            "stock_targets": sum(1 for key in targets if tuple(key) in stock_keys),
            "targets": sum(1 for key in targets if claim_of(key[1]) == NO_CARDMARKET)}
        plan["no_cardmarket_catalogue"] = {"held_ready": len(nocm_catalogue["ready"]),
                                           "refused": nocm_catalogue["refused"]}
    return targets, sum(1 for key in targets if tuple(key) in held), plan


def browse_client(settings):
    """The UK Browse client the scheduled asking passes use (one place builds it)."""
    return EbayOfficialClient(
        client_id=settings.ebay_client_id, client_secret=settings.ebay_client_secret,
        marketplace_id="EBAY_GB", timeout_seconds=20,
        buyer_country="GB", buyer_postal_code=settings.ebay_origin_postcode)


async def scheduled_asking_pass(pool, actor, settings, *, now=None, client=None,
                                collect=backfill_reference_asking, asked_for=no_asked_for):
    """Ask eBay about the next priority cards. Returns a summary or None."""
    if not schedule_enabled(settings):
        return None
    now = now or datetime.now(timezone.utc)
    async with user_connection(pool, actor, "asking-schedule-" + str(uuid4())) as connection:
        await require_platform_admin(connection)
        state = await connection.fetchrow(STATE_SQL, actor)
        throttled = int(state.get("throttled_today") or 0) > 0
        cap = daily_cap(settings, throttled=throttled, others_used=int(state.get("others_used_today") or 0),
                        now=now)
        if throttled and wide_cap_setting(settings) > WIDE_DAILY_CAP and wide_stock(settings):
            log_step_down(now, used_today=state["used_today"], cap=cap,
                          throttled_runs=int(state.get("throttled_today") or 0))
        if not schedule_due(state["last_started"], now, state["used_today"], cap=cap):
            if state["used_today"] >= cap - DAILY_HEADROOM:
                log_skip(now, "DAILY_CAP_REACHED", used_today=state["used_today"], cap=cap)
            return None
        used_today = state["used_today"]
        targets, held, plan = await choose_targets(
            connection, now, used_today=used_today, asked_for=asked_for, wide=wide_stock(settings), cap=cap,
            per_slot=calls_per_slot(state.get("paced_requests"), state.get("paced_targets")),
            backoff=dead_end_backoff(settings), no_cardmarket=no_cardmarket_feed(settings),
            sports=catalogue_asking.enabled(settings))
    sports_targets = (plan or {}).get("catalogue_targets") or []
    if not targets and not sports_targets:
        log_skip(now, (plan or {}).get("skip") or "NO_TARGETS", used_today=used_today, cap=cap,
                 reserve=(plan or {}).get("reserve"), wide=wide_stock(settings))
        return None
    if client is None:
        client = browse_client(settings)
    report = {"status": "COMPLETE", "session_requests": 0, "stats": {}}
    if targets:
        try:
            report = await asyncio.wait_for(collect(
                pool, actor, client, run=True, apply=True, max_queries=plan["max_queries"],
                include_priced=True, reference_keys=targets,
                postcode=settings.ebay_origin_postcode, observe=log_listing_outcomes,
                **({"batch_details": True} if batch_details(settings) else {})),
                timeout=RUN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            log.error("EBAY_ASKING_SCHEDULE_TIMEOUT targets=%s", len(targets))
            return {"status": "TIMEOUT", "targets": len(targets), "stock_targets": held}
        except (BackfillStop, ValueError) as exc:
            log.error("EBAY_ASKING_SCHEDULE_STOPPED %s", getattr(exc, "code", type(exc).__name__))
            return {"status": "STOPPED", "stop_reason": getattr(exc, "code", type(exc).__name__),
                    "targets": len(targets), "stock_targets": held}
    summary = run_summary(report, len(targets), held, plan["slots"])
    if "dead_ends_resting" in plan:
        summary["dead_ends_resting"] = plan["dead_ends_resting"]
    for name in ("no_cardmarket", "no_cardmarket_catalogue", "sports_cards"):
        if name in plan:
            summary[name] = plan[name]
    if report.get("detail_strategy"):
        summary["detail_strategy"] = report["detail_strategy"]
    if sports_targets and report.get("status") in ("COMPLETE", "INCOMPLETE"):
        # Inside this run's own call limit: what the reference cards left, at most a card's worth each.
        left = plan["max_queries"] - int(report.get("session_requests") or 0)
        calls = min(left, len(sports_targets) * catalogue_asking.CALLS_PER_CARD)
        if calls >= 1:
            try:
                sports_report = await asyncio.wait_for(catalogue_asking.catalogue_asking_pass(
                    pool, actor, client, sports_targets, max_calls=calls,
                    postcode=settings.ebay_origin_postcode), timeout=RUN_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                sports_report = {"status": "TIMEOUT"}
            summary["sports_cards_run"] = {key: sports_report.get(key) for key in
                                           ("status", "stop_reason", "cards", "requests", "priced", "outcomes",
                                            "run_id")}
    if figure_market.enabled(settings) and report.get("status") in ("COMPLETE", "INCOMPLETE"):
        # Funko Pop! sweep (19 Dec 2026, default off): only calls this run's own limit has left after
        # the cards above, at most figure_market.MAX_CALLS_PER_RUN, each reserved on the same ledger.
        left = (plan["max_queries"] - int(report.get("session_requests") or 0)
                - int((summary.get("sports_cards_run") or {}).get("requests") or 0))
        if left >= 1:
            try:
                figure_report = await asyncio.wait_for(figure_market.figure_market_pass(
                    pool, actor, client, max_calls=left, postcode=settings.ebay_origin_postcode),
                    timeout=RUN_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                figure_report = {"status": "TIMEOUT"}
            except Exception as exc:  # the card run above is already done; never lose its summary
                figure_report = {"status": "FAILED", "error_class": type(exc).__name__}
        else:
            figure_report = {"status": "SKIPPED", "stop_reason": "NO_CALLS_LEFT_IN_RUN"}
        summary["figure_market_run"] = {key: figure_report.get(key) for key in
                                        ("status", "stop_reason", "box_numbers", "requests", "admitted",
                                         "priced", "observations", "run_id", "error_class")}
    log.warning("EBAY_ASKING_SCHEDULE %s", json.dumps(summary, sort_keys=True, default=str))
    return summary
