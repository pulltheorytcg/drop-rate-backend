"""Whole-catalogue coverage for the founders page (Plan 28 stage 0, 11 Dec 2026).

The owner decided on 11 Dec 2026 that pictures, products and prices must cover the whole
catalogue, not only what sellers hold. The founders page already shows the catalogue-level gaps
(``coverage.py``). This adds the library-wide table every later stage is measured against:

* one row per card line and language in the card library (``tcg.reference_cards``):
  printings, with a picture, priced by eBay asking with 3 or more sellers (live, under 3 days),
  priced by an eligible Cardmarket quote (under 7 days, no eBay price), a Cardmarket guide on file
  that the price rule does not accept (mixed or non-English reference, bridged), no price at all,
  and the median Cardmarket age;
* the sealed library (``tcg.reference_sealed_products``), the same way, Cardmarket only;
* the guide-only lines held as storage files (Magic, Yu-Gi-Oh!, Lorcana:
  ``tcg.r2_first_cardmarket_guides``), whose cards are not searchable, scannable or sellable;
* catalogue-only lines (comics, manga, figures, sports cards, sealed, collections): product and
  held counts (their picture and price gaps are in the existing coverage panel).

These are library-level counts. The one price a seller sees (``market_price.py``) also needs a
VERIFIED printing link and a known finish, so a held card can be unpriced while its printing is
counted here as priced.

Measuring is read only. The result is stored as one ``tcg.catalogue_job_runs`` receipt (job
``LIBRARY_COVERAGE``), once a day from the catalogue pass, or on a founder's request. Every
statement is a SELECT, split per line so none comes near the 15 s statement limit. Behind
``TCG_LIBRARY_COVERAGE_ENABLED`` (default off): off, nothing is measured or stored and the read
route says so.

Founder only:
* GET  /api/v1/founder/library/coverage/whole-catalogue          the latest receipt
* POST /api/v1/founder/library/coverage/whole-catalogue/measure  measure now
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request

from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from . import market_price
from .db import user_connection

log = logging.getLogger(__name__)

JOB = "LIBRARY_COVERAGE"
VERSION = 1
RETRY_AFTER = timedelta(hours=1)

# What a seller can do with each line today (Plan 28 section A, 11 Dec 2026). Kept by hand:
# change it in the same PR that changes the line.
LINE_ABILITIES: dict[str, dict[str, bool]] = {
    "POKEMON_TCG": {"searchable": True, "scannable": True, "sellable": True},
    "ONE_PIECE_CARD_GAME": {"searchable": True, "scannable": True, "sellable": True},
    "DRAGON_BALL_SUPER_MASTERS": {"searchable": True, "scannable": True, "sellable": True},
    "DRAGON_BALL_SUPER_FUSION_WORLD": {"searchable": True, "scannable": True, "sellable": True},
    "NARUTO_BANDAI_LEGACY": {"searchable": True, "scannable": True, "sellable": False},
    "NARUTO_KAYOU": {"searchable": True, "scannable": True, "sellable": False},
    "MAGIC_THE_GATHERING": {"searchable": False, "scannable": False, "sellable": False},
    "YUGIOH": {"searchable": False, "scannable": False, "sellable": False},
    "DISNEY_LORCANA": {"searchable": False, "scannable": False, "sellable": False},
}

LIBRARY_SYSTEMS_SQL = "select distinct system_code from tcg.reference_cards order by 1"

# One line at a time ($1 = system code). eBay: the stored asking price the one price rule reads
# (GBP, 3+ distinct sellers and listings, current). Cardmarket: a quote the rule may use for stock
# (not marked physical_valuation_eligible=false, a positive pound price), under 7 days old.
CARDS_SQL = """
with r as (
  select provider, system_code, language, provider_id, image_url
  from tcg.reference_cards where system_code = $1
), m as (
  select provider, system_code, language, provider_id, pricing_updated_at,
         exists (select 1 from jsonb_array_elements(quotes) q
                 where (coalesce(q->>'physical_valuation_eligible', 'true') <> 'false'
                        -- $2: the exact-printing basis the price rule accepts (market_price.py,
                        -- TCG_EXACT_PRINTING_PRICE_ENABLED), or '' while that switch is off.
                        or ($2 <> '' and q->>'exact_printing_basis' = $2
                            and q->>'source_field' in ('trend', 'trend-foil')
                            and q->>'guide_window_days' is null))
                   and coalesce((q->>'price_gbp_minor')::int, 0) > 0) as eligible
  from tcg.reference_market_prices
  where system_code = $1 and market_value_minor is not null
    and pricing_updated_at > now() - interval '7 days'
), e as (
  select provider, system_code, language, provider_id, max(observed_at) as observed_at
  from tcg.reference_asking_prices
  where system_code = $1 and currency = 'GBP' and seller_count >= 3 and listing_count >= 3
    and expires_at > now() and observed_at > now() - interval '3 days'
  group by 1, 2, 3, 4
)
select coalesce(nullif(btrim(r.language), ''), 'Unknown') as language,
       count(*)::int as printings,
       (count(*) filter (where nullif(btrim(r.image_url), '') is not null))::int as with_picture,
       (count(*) filter (where e.provider_id is not null))::int as ebay_3_sellers,
       (count(*) filter (where e.provider_id is null and m.eligible))::int as cardmarket,
       (count(*) filter (where e.provider_id is null and m.provider_id is not null
                         and not m.eligible))::int as guide_not_accepted,
       (count(*) filter (where e.provider_id is null and m.provider_id is null))::int as no_price,
       round((extract(epoch from percentile_cont(0.5) within group
             (order by now() - m.pricing_updated_at)) / 3600)::numeric, 1)::float as cardmarket_median_age_hours,
       max(e.observed_at) as ebay_newest_at
from r
left join m using (provider, system_code, language, provider_id)
left join e using (provider, system_code, language, provider_id)
group by 1
order by 1
"""

# 19 Dec 2026. Printings the exact-ID switches of market_price.py add to the Cardmarket
# count ($1 line, $2 TCG_EXACT_ID_QUOTES_MASTERS, $3 TCG_EXACT_ID_QUOTES_POKEMON for English,
# $4 TCG_EXACT_ID_QUOTES_POKEMON_JP for Japanese, its own basis and Japanese quotes), split by the
# column they are counted in above. Run only while a switch is on; the same tests as
# market_price.quote_usable (Masters) and market_price.pokemon_exact_guide (Pokemon, a Normal
# row), so the receipt moves when, and only when, the price rule does.
EXACT_ID_SQL = """
with r as (
  select c.provider, c.system_code, c.language, c.provider_id, c.name, c.set_id, c.card_number, s.name as set_name
  from tcg.reference_cards c join tcg.reference_sets s using (provider, system_code, language, set_id)
  where c.system_code = $1
    and (c.language = 'English' or ($4::boolean and $1 = 'POKEMON_TCG' and c.language = 'Japanese'))
), m as (
  select provider, system_code, language, provider_id, quotes,
         (market_value_minor is not null and pricing_updated_at > now() - interval '7 days') as fresh,
         exists (select 1 from jsonb_array_elements(quotes) q
                 where coalesce(q->>'physical_valuation_eligible', 'true') <> 'false'
                   and coalesce((q->>'price_gbp_minor')::int, 0) > 0) as eligible
  from tcg.reference_market_prices where system_code = $1
), e as (
  select distinct provider, system_code, language, provider_id
  from tcg.reference_asking_prices
  where system_code = $1 and currency = 'GBP' and seller_count >= 3 and listing_count >= 3
    and expires_at > now() and observed_at > now() - interval '3 days'
), x as (
  select r.language, coalesce(m.fresh, false) as fresh,
    ($2::boolean and $1 = 'DRAGON_BALL_SUPER_MASTERS' and coalesce(m.fresh, false) and exists (
       select 1 from jsonb_array_elements(m.quotes) q
       where q->>'match_basis' = 'CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID'
         and q->>'source' = 'CARDMARKET_BULK_SINGLES' and q->>'source_field' in ('trend', 'trend-foil')
         and not (q ? 'guide_window_days') and (q->>'product_id') ~ '^[0-9]+$'
         and q->>'reference_printing_id' is not null and q->>'reference_printing_id' !~ '_p[0-9]+$'
         and jsonb_typeof(q->'price_gbp_minor') = 'number' and (q->>'price_gbp_minor')::numeric > 0)) as masters,
    (case r.language when 'English' then $3::boolean when 'Japanese' then $4::boolean else false end
     and $1 = 'POKEMON_TCG' and r.provider = 'TCGdex' and b.quotes is not null
     and b.expires_at > now() and b.pricing_updated_at > now() - interval '7 days' and b.pricing_updated_at <= now()
     and b.quotes->0->'reference_identity' = jsonb_build_object(
           'name', r.name, 'set_id', r.set_id, 'card_number', r.card_number, 'set_name', r.set_name)
     and jsonb_array_length(b.quotes) between 1 and 4
     and not exists (select 1 from jsonb_array_elements(b.quotes) q
           where q->>'source' is distinct from 'CARDMARKET_CATALOGUE'
              or q->>'match_basis' is distinct from (case r.language when 'Japanese'
                   then 'CARDTRADER_JAPANESE_NUMBER_TOTAL_SINGLETON_CARDMARKET_ID'
                   else 'CARDTRADER_EXPLICIT_NUMBER_AND_SINGLETON_CARDMARKET_ID' end)
              or q->>'reference_language' is distinct from (case r.language when 'Japanese' then 'Japanese' end)
              or q ? 'guide_window_days' or coalesce(q->>'product_id', '') !~ '^[0-9]+$'
              or not coalesce((q->>'source_field' = 'trend' and q->>'finish' = 'Printing guide')
                              or q->>'source_field' = 'trend-holo', false))
     and (select count(distinct q->>'product_id') from jsonb_array_elements(b.quotes) q) = 1
     and (select count(*) from jsonb_array_elements(b.quotes) q where q->>'source_field' = 'trend') = 1
     and (select count(*) from jsonb_array_elements(b.quotes) q where q->>'source_field' = 'trend'
            and jsonb_typeof(q->'price_gbp_minor') = 'number' and (q->>'price_gbp_minor')::numeric > 0) = 1
     and not (exists (select 1 from jsonb_array_elements(coalesce(m.quotes, '[]'::jsonb)) t
                      where t->>'source' in ('TCGDEX_CARDMARKET', 'TCGDEX_CARDMARKET_VARIANT')
                        and t->>'product_id' is not null)
              and not exists (select 1 from jsonb_array_elements(coalesce(m.quotes, '[]'::jsonb)) t
                      where t->>'source' in ('TCGDEX_CARDMARKET', 'TCGDEX_CARDMARKET_VARIANT')
                        and t->>'product_id' = b.quotes->0->>'product_id'))) as pokemon
  from r
  left join m using (provider, system_code, language, provider_id)
  left join e using (provider, system_code, language, provider_id)
  left join tcg.reference_catalogue_prices b using (provider, system_code, language, provider_id)
  where e.provider_id is null and not (coalesce(m.fresh, false) and coalesce(m.eligible, false))
)
select language,
       (count(*) filter (where (masters or pokemon) and fresh))::int as from_guide_not_accepted,
       (count(*) filter (where (masters or pokemon) and not fresh))::int as from_no_price
from x group by 1
"""
EXACT_ID_LINES = {"DRAGON_BALL_SUPER_MASTERS", "POKEMON_TCG"}

SEALED_SQL = """
select s.system_code, coalesce(nullif(btrim(s.language), ''), 'Unknown') as language,
       count(*)::int as products,
       (count(*) filter (where nullif(btrim(s.image_url), '') is not null))::int as with_picture,
       (count(*) filter (where p.market_value_minor is not null
                         and p.pricing_updated_at > now() - interval '7 days'))::int as priced,
       round((extract(epoch from percentile_cont(0.5) within group
             (order by now() - p.pricing_updated_at)) / 3600)::numeric, 1)::float as median_age_hours
from tcg.reference_sealed_products s
left join tcg.reference_sealed_market_prices p
  using (provider, system_code, language, provider_id)
group by 1, 2
order by 1, 2
"""

GUIDES_SQL = """
select system_code,
       count(*)::int as guides,
       (count(*) filter (where expires_at > now()))::int as in_date,
       (count(*) filter (where market_value_minor >= 300))::int as worth_3_pounds,
       max(observed_at) as newest_file_at,
       max(checked_at) as last_checked_at
from tcg.r2_first_cardmarket_guides
group by 1
order by 1
"""

CATALOGUE_SQL = """
select p.product_type, coalesce(nullif(btrim(p.game), ''), 'Unknown') as game,
       count(*)::int as products,
       (count(*) filter (where exists (select 1 from tcg.inventory_items i where i.catalogue_id = p.id
                                       and i.status not in ('WITHDRAWN', 'SOLD'))))::int as held
from tcg.catalogue_products p
where p.product_type <> 'CARD'
group by 1, 2
order by 3 desc, 1, 2
"""

LATEST_SQL = """
select id, started_at, finished_at, status, report from tcg.catalogue_job_runs
where job = $1 order by started_at desc limit 1
"""

INSERT_SQL = """
insert into tcg.catalogue_job_runs(job, actor_user_id, status, report, finished_at)
values ($1, $2, $3, $4::jsonb, now()) returning id
"""


def enabled(settings) -> bool:
    return bool(getattr(settings, "library_coverage_enabled", False))


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


def _row(record) -> dict[str, Any]:
    return {key: _iso(value) for key, value in dict(record).items()}


def card_row(system_code: str, record) -> dict[str, Any]:
    row = _row(record)
    row.update(kind="CARD", line=system_code, **LINE_ABILITIES.get(
        system_code, {"searchable": True, "scannable": False, "sellable": False}))
    return row


def apply_exact_id(row: dict[str, Any], added) -> dict[str, Any]:
    """Move the exact-ID printings into the Cardmarket count; never below zero, never invented."""
    if not added:
        return row
    moved = 0
    for source, column in (("from_guide_not_accepted", "guide_not_accepted"), ("from_no_price", "no_price")):
        count = added[source]
        count = min(count, int(row.get(column) or 0)) if type(count) is int and count > 0 else 0
        row[column] = int(row.get(column) or 0) - count
        moved += count
    row["cardmarket"] = int(row.get("cardmarket") or 0) + moved
    row["cardmarket_exact_id"] = moved
    return row


def totals(cards: list[dict[str, Any]]) -> dict[str, int]:
    keys = ("printings", "with_picture", "ebay_3_sellers", "cardmarket", "guide_not_accepted", "no_price")
    return {key: sum(int(row.get(key) or 0) for row in cards) for key in keys}


async def measure(connection) -> dict[str, Any]:
    """Read only: every count above. One short SELECT per card line."""
    from . import market_price
    masters_on, pokemon_on = market_price.masters_exact_enabled(), market_price.pokemon_exact_enabled()
    pokemon_jp_on = market_price.pokemon_jp_exact_enabled()
    cards: list[dict[str, Any]] = []
    for system in [r["system_code"] for r in await connection.fetch(LIBRARY_SYSTEMS_SQL)]:
        rows = [card_row(system, r) for r in await connection.fetch(
            CARDS_SQL, system,
            market_price.EXACT_PRINTING_BASIS if market_price.exact_printing_enabled() else "")]
        if system in EXACT_ID_LINES and (masters_on or pokemon_on or pokemon_jp_on):
            added = {r["language"]: r for r in await connection.fetch(
                EXACT_ID_SQL, system, masters_on, pokemon_on, pokemon_jp_on)}
            for row in rows:
                apply_exact_id(row, added.get(row["language"]))
        cards.extend(rows)
    guides = [dict(_row(r), kind="GUIDE_ONLY", **LINE_ABILITIES.get(
        r["system_code"], {"searchable": False, "scannable": False, "sellable": False}))
        for r in await connection.fetch(GUIDES_SQL)]
    return {"version": VERSION, "cards": cards, "card_totals": totals(cards),
            "sealed": [_row(r) for r in await connection.fetch(SEALED_SQL)],
            "guide_only": guides,
            "catalogue_only": [_row(r) for r in await connection.fetch(CATALOGUE_SQL)],
            "rules": {"ebay": "GBP asking, 3+ distinct sellers and listings, observed under 3 days, not expired",
                      "cardmarket": "a quote the price rule accepts for stock, under 7 days old, no eBay price",
                      "guide_not_accepted": "a Cardmarket guide under 7 days old that the price rule does not "
                                            "accept for stock (mixed or non-English reference, bridged)",
                      "level": "library printings; a held card also needs a VERIFIED link and a known finish",
                      "exact_id": {"masters": masters_on, "pokemon": pokemon_on, "pokemon_japanese": pokemon_jp_on,
                                   "meaning": "cardmarket_exact_id: printings counted under cardmarket only "
                                              "because an exact-ID switch is on (Pokemon: a Normal row; a "
                                              "Holofoil row only when Cardmarket prices one version)"}}}


async def record(pool, actor: UUID, *, now: datetime | None = None) -> dict[str, Any]:
    """Measure and store one receipt. A failure is stored as FAILED with its type, never raised."""
    now = now or datetime.now(timezone.utc)
    started = datetime.now(timezone.utc)
    try:
        async with user_connection(pool, actor, f"library-coverage:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            report = await measure(connection)
        report["measured_at"] = now.isoformat()
        report["seconds"] = round((datetime.now(timezone.utc) - started).total_seconds(), 2)
        status = "COMPLETE"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("LIBRARY_COVERAGE_FAILED type=%s", type(exc).__name__)
        report, status = {"version": VERSION, "reason": type(exc).__name__, "measured_at": now.isoformat()}, "FAILED"
    async with user_connection(pool, actor, f"library-coverage-receipt:{uuid4()}") as connection:
        await require_platform_admin(connection)
        run_id = await connection.fetchval(INSERT_SQL, JOB, actor, status, json.dumps(report, default=str))
    log.warning("LIBRARY_COVERAGE status=%s seconds=%s", status, report.get("seconds"))
    return {"id": str(run_id), "status": status, "report": report}


def due(latest, now: datetime) -> bool:
    """Once a UTC day; a failed run is retried after an hour."""
    if latest is None:
        return True
    started = latest["started_at"]
    if latest["status"] == "COMPLETE":
        return started < now.replace(hour=0, minute=0, second=0, microsecond=0)
    return started < now - RETRY_AFTER


async def scheduled_pass(pool, actor: UUID, settings, *, now: datetime | None = None):
    """From the daily catalogue pass. Off unless enabled; never raises into the pass."""
    if not enabled(settings):
        return None
    now = now or datetime.now(timezone.utc)
    try:
        async with user_connection(pool, actor, f"library-coverage-due:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            latest = await connection.fetchrow(LATEST_SQL, JOB)
        if not due(latest, now):
            return None
        return await record(pool, actor, now=now)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("LIBRARY_COVERAGE_PASS_FAILED type=%s", type(exc).__name__)
        return None


router = APIRouter(prefix="/api/v1/founder/library/coverage", tags=["reference-library"],
                   dependencies=[Depends(require_platform_admin_request)])


def _settings(request: Request):
    return getattr(request.app.state, "settings", None)


@router.get("/whole-catalogue")
async def whole_catalogue(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Read only: the latest stored measurement, or why there is none."""
    async with user_connection(request.app.state.db_pool, user.user_id, f"library-coverage-read:{uuid4()}",
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        latest = await connection.fetchrow(LATEST_SQL, JOB)
    if latest is None:
        return {"mode": "READ_ONLY", "status": "NOT_MEASURED", "enabled": enabled(_settings(request)),
                "report": None}
    report = latest["report"]
    if isinstance(report, str):
        report = json.loads(report)
    return {"mode": "READ_ONLY", "status": latest["status"], "enabled": enabled(_settings(request)),
            "started_at": _iso(latest["started_at"]), "report": report}


@router.post("/whole-catalogue/measure")
async def measure_now(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Measure now (read-only queries) and store the receipt. Only while the switch is on."""
    if not enabled(_settings(request)):
        raise HTTPException(status_code=409, detail="Whole-catalogue coverage is switched off "
                                                    "(TCG_LIBRARY_COVERAGE_ENABLED).")
    return await record(request.app.state.db_pool, user.user_id)
