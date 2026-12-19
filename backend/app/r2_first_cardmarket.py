"""Cardmarket daily guide prices for R2-first catalogue cards.

Owner decision (28 Nov 2026): use Cardmarket much more, through exact links
only. Cardmarket publishes official daily files per game: a product list and a
price guide. This module links them to the R2-first catalogues and stores the
guide in tcg.r2_first_cardmarket_guides for catalogue display.

Two link rules, both fail closed:
- Magic: the MTGJSON ``mcmId`` already stored on each printing is the
  Cardmarket product ID. The product must be a Magic single with the same name,
  and an ID claimed by two different cards is dropped.
- Lorcana and Yu-Gi-Oh!: Cardmarket's files have no collector number or
  rarity. A catalogue set is tied to one Cardmarket expansion only when at
  least ``MIN_ANCHORS`` card names are unique on both sides and agree, and no
  other expansion competes. A card is then linked only when its name is unique
  in both the set and the expansion. Rarity variants, enchanted and alternate
  printings share a name and are therefore never linked by this rule.
- Lorcana and Yu-Gi-Oh!, behind TCG_R2_CARDTRADER_LINKS_ENABLED (19 Dec 2026):
  ``r2_first_cardtrader_links`` adds the printings CardTrader's export ties to
  one Cardmarket product by number, name and rarity. Where the two rules name
  different products, the card is not priced.
- Yu-Gi-Oh!, behind two further switches (19 Dec 2026, see that module):
  TCG_R2_CARDTRADER_EDITION_LINKS_ENABLED reads the set code's edition and region, so a set
  with a same-code reprint is tied without the reprint and the original ever sharing a price;
  TCG_R2_CARDTRADER_SHARED_PRINT_LINKS_ENABLED lets the English and Portuguese print of one
  card show the one Cardmarket product that covers both, under its own basis.

Catalogue display only: never physical Market Value, Store Price, Shopify,
portfolio totals or settlements.
"""
from __future__ import annotations

import asyncio
import json
import os
import logging
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

import httpx

from .market_guide_fields import choose_bulk_price_field
from .sealed_market import download

log = logging.getLogger(__name__)

JOB = "R2_FIRST_CARDMARKET_GUIDES"
SOURCE = "CARDMARKET_BULK_SINGLES"
GAMES = {"MAGIC_THE_GATHERING": (1, "Magic Single"), "YUGIOH": (3, "Yugioh Single"),
         "DISNEY_LORCANA": (19, "Lorcana Single")}
MIN_ANCHORS = 8
MIN_COVERAGE = 0.6
MIN_SIZE_RATIO, MAX_SIZE_RATIO = 0.6, 1.6
# Plan 24-F F2 (4 Dec 2026): a later reprint pack often repeats part of a
# Yu-Gi-Oh! set's list, so the original no longer wins by 2 to 1. It is still
# the same release when it holds almost all of the set's unique names, has
# almost exactly its size, and no other expansion does both.
EXACT_COVERAGE = 0.9
EXACT_SIZE_TOLERANCE = 0.1
# Cardmarket sometimes skips days: on 4 Dec 2026 the newest price-guide file
# was still the one of 2 Dec, so a two-day life hid every Magic, Yu-Gi-Oh! and
# Lorcana guide. Seven days matches READ_SQL's age limit; the page shows the
# guide's date, so a late file is visible as such rather than silently gone.
GUIDE_TTL = timedelta(days=7)
# Accept a Cardmarket file as old as a guide may be shown. On 4 Dec 2026 the
# newest price file was 2 Dec's; with the shared 3-day limit the pass would
# have refused it from 5 Dec 01:41 UTC and every guide would have gone.
MAX_FILE_AGE = GUIDE_TTL
MTG_FINISH_FIELDS = {"nonfoil": "trend", "foil": "trend-foil"}

UPSERT_SQL = """insert into tcg.r2_first_cardmarket_guides
 (reference_key,system_code,source_manifest_sha256,cardmarket_product_id,match_basis,
  market_value_minor,market_value_high_minor,quotes,observed_at,checked_at,expires_at)
 select x.reference_key,x.system_code,x.source_manifest_sha256,x.cardmarket_product_id,x.match_basis,
  x.market_value_minor,null,x.quotes,x.observed_at,clock_timestamp(),x.expires_at
 from jsonb_to_recordset($1::jsonb) as x(reference_key text,system_code text,source_manifest_sha256 text,
  cardmarket_product_id bigint,match_basis text,market_value_minor bigint,quotes jsonb,
  observed_at timestamptz,expires_at timestamptz)
 on conflict(reference_key) do update set system_code=excluded.system_code,
  source_manifest_sha256=excluded.source_manifest_sha256,cardmarket_product_id=excluded.cardmarket_product_id,
  match_basis=excluded.match_basis,market_value_minor=excluded.market_value_minor,
  market_value_high_minor=null,quotes=excluded.quotes,observed_at=excluded.observed_at,
  checked_at=excluded.checked_at,expires_at=excluded.expires_at
 where tcg.r2_first_cardmarket_guides.observed_at<=excluded.observed_at"""

# Links that no longer hold (renamed card, new catalogue generation, ID now
# shared) must not keep a price: drop this game's rows the run did not confirm.
# Every confirmed row was rewritten with a newer checked_at during this run,
# so "not rewritten since the run started" is exactly "not confirmed". This
# uses the (system_code, checked_at) index instead of a 150k-element array
# comparison, which ran past the 15-second statement limit for Magic.
PRUNE_SQL = """delete from tcg.r2_first_cardmarket_guides
 where system_code=$1 and checked_at<$2"""
# Small batches, each its own short transaction: rewriting 2,000 existing
# Magic rows in one statement exceeded the statement limit on 28 Nov 2026.
BATCH = 500

# When a stored guide may be shown. The value order (r2_first_value_sort) ranks
# by this same rule, so a row is ordered as priced exactly when it shows a price.
SHOWN_GUIDE_RULE = "expires_at>now() and observed_at>now()-interval '7 days'"
READ_SQL = """select reference_key,system_code,source_manifest_sha256,cardmarket_product_id,match_basis,
 market_value_minor,quotes,observed_at,expires_at
 from tcg.r2_first_cardmarket_guides
 where reference_key=any($1::text[]) and """ + SHOWN_GUIDE_RULE


def normalized(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def _product_id(value):
    text = str(value if value is not None else "").strip()
    return int(text) if text.isdigit() and int(text) > 0 else None


def mtg_links(rows, products):
    """Magic printings linked by their stored Cardmarket product ID.

    Returns {reference_key: (product_id, price_field)}. A product ID used by
    two cards with different names or sets is dropped for all of them, and so
    is a product field held by two printings (exact version or no price).
    """
    candidates, claims, holders = {}, defaultdict(set), defaultdict(set)
    for row in rows:
        details = row.get("details") or {}
        product_id = _product_id(details.get("cardmarket_product_id"))
        field = MTG_FINISH_FIELDS.get(str(row.get("finish") or "").casefold())
        product = products.get(str(product_id)) if product_id else None
        if not product_id or not field or not product or product.get("categoryName") != "Magic Single":
            continue
        name = normalized(row.get("name"))
        # Double-faced cards: Cardmarket names both faces, MTGJSON may name
        # only the front. Same full name, or the same front face.
        row_front = normalized(str(row.get("name") or "").split("//")[0])
        product_front = normalized(str(product.get("name") or "").split("//")[0])
        if not name or not row_front or (normalized(product.get("name")) != name and row_front != product_front):
            continue
        candidates[row["key"]] = (product_id, field)
        claims[product_id].add((name, row.get("set_id")))
        holders[(product_id, field)].add(row["key"])
    # 24-F F1 step 2: two printings with the same name in one set (alternate
    # art, showcase, extended art) can carry the same mcmId; nothing stored
    # tells them apart, so a product field held by two printings prices none.
    return {key: value for key, value in candidates.items()
            if len(claims[value[0]]) == 1 and len(holders[value]) == 1}


def unique_name_links(rows, products, *, min_anchors=MIN_ANCHORS):
    """Lorcana and Yu-Gi-Oh!: unique names inside one confirmed expansion.

    Returns ({reference_key: (product_id, "trend")}, {set_id: expansion_id}).
    """
    set_names = defaultdict(Counter)
    set_rows = defaultdict(dict)
    for row in rows:
        name = normalized(row.get("name"))
        if name and row.get("product_type", "CARD") == "CARD":
            set_names[row["set_id"]][name] += 1
            set_rows[row["set_id"]][name] = row
    expansion_names = defaultdict(Counter)
    expansion_products = defaultdict(dict)
    for product in products.values():
        name = normalized(product.get("name"))
        expansion = product.get("idExpansion")
        if name and isinstance(expansion, int):
            expansion_names[expansion][name] += 1
            expansion_products[expansion][name] = product
    unique_expansion_names = {expansion: {n for n, c in names.items() if c == 1}
                              for expansion, names in expansion_names.items()}
    by_name = defaultdict(set)
    for expansion, names in unique_expansion_names.items():
        for name in names:
            by_name[name].add(expansion)
    # Score each set against every expansion sharing one of its unique names.
    best = {}
    for set_id, names in set_names.items():
        unique = {n for n, c in names.items() if c == 1}
        scores = Counter(expansion for name in unique for expansion in by_name.get(name, ()))
        if not scores:
            continue
        ranked = scores.most_common()
        top, count = ranked[0]
        runner_up = ranked[1][1] if len(ranked) > 1 else 0
        set_size, expansion_size = sum(names.values()), sum(expansion_names[top].values())

        def same_release(expansion, anchors):
            size = sum(expansion_names[expansion].values())
            return (anchors >= EXACT_COVERAGE * len(unique)
                    and abs(size - set_size) <= EXACT_SIZE_TOLERANCE * set_size)
        # A clear winner that is the same release, not a reprint of part of
        # it: most of the set's unique names are in it, and it is not much
        # larger or smaller (a promo set must not borrow its main set's prices).
        clear = count >= 2 * runner_up
        # Or the one expansion that matches the set's list almost exactly,
        # while every other candidate is a different-sized reprint (24-F F2).
        exact = (count > runner_up and same_release(top, count)
                 and not any(same_release(other, anchors) for other, anchors in ranked[1:]))
        if (count >= min_anchors and (clear or exact)
                and count >= MIN_COVERAGE * len(unique)
                and MIN_SIZE_RATIO * set_size <= expansion_size <= MAX_SIZE_RATIO * set_size):
            best[set_id] = (top, count)
    claimed = Counter(expansion for expansion, _ in best.values())
    mapping = {set_id: expansion for set_id, (expansion, _) in best.items() if claimed[expansion] == 1}
    links = {}
    for set_id, expansion in mapping.items():
        for name, count in set_names[set_id].items():
            if count == 1 and expansion_names[expansion].get(name) == 1:
                product_id = _product_id(expansion_products[expansion][name].get("idProduct"))
                if product_id:
                    links[set_rows[set_id][name]["key"]] = (product_id, "trend")
    return links, mapping


def guide_quote(product_id, field, guide, fx, observed):
    """GBP guide for one linked product, or None."""
    chosen = choose_bulk_price_field(guide, field)
    if chosen is None:
        return None
    original, used = chosen
    if original <= 0:
        return None
    gbp = int((Decimal(original) * fx.rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if gbp <= 0:
        return None
    return {"source": SOURCE, "product_id": str(product_id), "source_field": used,
            "original_minor": original, "original_currency": "EUR", "price_gbp_minor": gbp,
            "fx_rate_to_gbp": str(fx.rate), "fx_source": fx.source,
            "fx_effective_at": fx.effective_at.isoformat(), "observed_at": observed.isoformat(),
            "finish": "Foil" if used.endswith("foil") else "Non-foil",
            "valuation_role": "MIXED_LANGUAGE_REFERENCE", "condition_specific": False,
            "physical_valuation_eligible": False}


def guide_rows(system_code, manifest_digest, links, basis, guides, fx, observed, *, bases=None):
    """``bases``: {reference_key: match basis} for links found by another rule than ``basis``."""
    from .r2_first_cardtrader_links import SHARED_BASIS
    output = []
    for key, (product_id, field) in links.items():
        quote = guide_quote(product_id, field, guides.get(str(product_id)), fx, observed)
        if not quote and field == "trend" and key in (bases or {}):
            # A printing that exists only in foil (Lorcana enchanted, epic, promos) has no
            # non-foil figure. It is the same exact product; the quote says "Foil".
            quote = guide_quote(product_id, "trend-foil", guides.get(str(product_id)), fx, observed)
        if quote and (bases or {}).get(key) == SHARED_BASIS:
            # One Cardmarket product for this card's regional prints; the figure is the product's.
            quote["print_scope"] = "ALL_REGIONAL_PRINTS"
        if quote:
            output.append({"reference_key": key, "system_code": system_code,
                           "source_manifest_sha256": manifest_digest, "cardmarket_product_id": product_id,
                           "match_basis": (bases or {}).get(key, basis),
                           "market_value_minor": quote["price_gbp_minor"],
                           "quotes": [quote], "observed_at": observed.isoformat(),
                           "expires_at": (observed + GUIDE_TTL).isoformat()})
    return output


def _link(system_code, snapshot, products, blueprints=None, shared_prints=False):
    """(links, basis, report, bases). ``blueprints``: reduced CardTrader printings, or None.

    ``shared_prints``: the table accepts the shared-print basis and its switch is on.
    """
    if system_code == "MAGIC_THE_GATHERING":
        # 150k printings: stream, never hold every row in memory.
        return mtg_links(snapshot.iter_rows(), products), "MTGJSON_MCM_ID", {"sets_linked": None}, {}
    rows = list(snapshot.iter_rows())
    links, mapping = unique_name_links(rows, products)
    report = {"sets_linked": len(mapping), "sets_total": len({row["set_id"] for row in rows})}
    bases = {}
    if blueprints:
        # Exact printing links through CardTrader's Cardmarket IDs (number, name, rarity).
        from . import r2_first_cardtrader_links as exact
        by_name = len(links)
        exact_links, exact_report, shared = exact.linked(
            system_code, rows, blueprints, products, editions=exact.editions_enabled(),
            shared_prints=shared_prints)
        links, bases, conflicts = exact.merge(links, exact_links, shared)
        report["cardtrader"] = {**exact_report, "linked_by_name_only_before": by_name,
                                "linked_after": len(links), "rules_disagree": conflicts}
    return links, "UNIQUE_NAME_IN_ANCHORED_EXPANSION", report, bases


async def refresh_r2_first_guides(pool, actor, fx, *, snapshots=None, http_client=None, now=None,
                                  cardtrader_blueprints=None):
    """Download, link and store guides for every active R2-first card game."""
    from uuid import uuid4

    from . import r2_first_cardtrader_links as exact
    from . import r2_first_service
    from .access_control import require_platform_admin
    from .db import user_connection

    now = now or datetime.now(timezone.utc)
    report = {"games": {}, "rows_written": 0, "provider_calls": 0}
    if snapshots is None:
        async with user_connection(pool, actor, "r2-first-cardmarket-" + str(uuid4()),
                                   readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            if not await _ready(connection):
                report["status"] = "SKIPPED_TABLE_NOT_READY"
                log.warning("R2_FIRST_CARDMARKET_GUIDES %s", json.dumps(report, sort_keys=True))
                return report
            publications = [p for p in await r2_first_service.sources(connection) if p["system_code"] in GAMES]
        snapshots = {}
        for publication in publications:
            if publication["manifest_sha256"] not in r2_first_service._cache:
                await r2_first_service._load(publication)
            snapshot = r2_first_service._cache.get(publication["manifest_sha256"])
            if snapshot is not None:
                snapshots[publication["system_code"]] = snapshot
    owned_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=60, follow_redirects=False)
    try:
        for system_code, snapshot in snapshots.items():
            game_id, _ = GAMES[system_code]
            entry = report["games"].setdefault(system_code, {})
            try:
                report["provider_calls"] += 2
                products, created = await download(client, f"productList/products_singles_{game_id}.json",
                                                   rows_key="products", now=now, max_age=MAX_FILE_AGE)
                guides, observed = await download(client, f"priceGuide/price_guide_{game_id}.json",
                                                  rows_key="priceGuides", now=now, max_age=MAX_FILE_AGE)
                rate = await fx.quote(base_currency="EUR", quote_currency="GBP", at=observed)
                # CPU-bound linking runs off the event loop; the snapshot is
                # leased so a catalogue reload cannot close it mid-run.
                blueprints, shared_prints = None, False
                if cardtrader_blueprints is not None:
                    # Tests and replays pass the printings in; never a network call.
                    blueprints = cardtrader_blueprints.get(system_code)
                    shared_prints = exact.shared_prints_enabled()
                elif system_code in exact.GAMES and exact.enabled():
                    # Any failure here leaves the name-only links exactly as before.
                    try:
                        async with user_connection(pool, actor, "r2-first-cardmarket-" + str(uuid4()),
                                                   readonly_snapshot=True) as connection:
                            accepted = await connection.fetchval(exact.BASIS_ACCEPTED_SQL)
                            # Without migration 20261219160000 the table would refuse the
                            # shared-print basis: that rule stays off, the others run.
                            shared_prints = bool(accepted and exact.shared_prints_enabled()
                                                 and await connection.fetchval(exact.SHARED_BASIS_ACCEPTED_SQL))
                        if not accepted:
                            # The table would refuse the new basis and the game's whole write.
                            entry["cardtrader_source"] = "MIGRATION_MISSING"
                        else:
                            storage, cardtrader = exact.configured()
                            blueprints, source = await exact.blueprints_for(
                                system_code, storage=storage, client=cardtrader, now=now)
                            entry["cardtrader_source"] = source
                    except Exception as exc:
                        entry["cardtrader_source"] = "FAILED_" + type(exc).__name__
                with r2_first_service._borrow([snapshot]):
                    links, basis, sets, bases = await asyncio.to_thread(
                        _link, system_code, snapshot, products, blueprints, shared_prints)
                entry.update(sets)
                written = guide_rows(system_code, snapshot.manifest_digest, links, basis, guides, rate, observed,
                                     bases=bases)
                async with user_connection(pool, actor, "r2-first-cardmarket-" + str(uuid4())) as connection:
                    await require_platform_admin(connection)
                    started = await connection.fetchval("select clock_timestamp()")
                for start in range(0, len(written), BATCH):
                    async with user_connection(pool, actor, "r2-first-cardmarket-" + str(uuid4())) as connection:
                        await require_platform_admin(connection)
                        await connection.execute(UPSERT_SQL, json.dumps(written[start:start + BATCH]))
                # Prune only after every batch landed; a failure above keeps
                # the previous rows (hidden if their generation is gone).
                async with user_connection(pool, actor, "r2-first-cardmarket-" + str(uuid4())) as connection:
                    await require_platform_admin(connection)
                    await connection.execute(PRUNE_SQL, system_code, started)
                entry.update(status="COMPLETE", cards=snapshot.record_count, linked=len(links),
                             priced=len(written), observed_at=observed.isoformat())
                report["rows_written"] += len(written)
            except Exception as exc:  # one game failing must not stop the others
                entry.update(status="FAILED", reason=type(exc).__name__)
    finally:
        if owned_client:
            await client.aclose()
    log.warning("R2_FIRST_CARDMARKET_GUIDES %s", json.dumps(report, sort_keys=True, default=str))
    return report


RETRY_AFTER = timedelta(hours=6)
REPUBLISH_RETRY = timedelta(minutes=30)
FRESH_FOR = timedelta(hours=20)
# 11 Dec 2026: a pass just after midnight UTC re-stored the previous day's file (Cardmarket had
# not yet published, about 01:40 UTC), and FRESH_FOR, measured on our own checked_at, then held
# the next try for 20 hours; the day's prices arrived at 20:22. Behind
# TCG_R2_GUIDE_FILE_DATE_RETRY_ENABLED (default off), the pass also asks whether the stored FILE
# date is fresh, and while any game's file is older than FRESH_FOR it tries again every
# FILE_RETRY instead.
FILE_RETRY = timedelta(hours=2)
FILE_DATE_SQL = ("select observed_at from tcg.r2_first_cardmarket_guides where system_code=$1 "
                 "order by checked_at desc limit 1")
_last_attempt: datetime | None = None


def file_date_retry_enabled() -> bool:
    return os.getenv("TCG_R2_GUIDE_FILE_DATE_RETRY_ENABLED", "false").lower() in {"true", "1"}


def stale_file(file_dates, now: datetime) -> bool:
    """True when any stored game's newest file date is older than FRESH_FOR (None = not stored)."""
    return any(date is not None and date < now - FRESH_FOR for date in file_dates)


async def scheduled_pass(pool, actor, *, now=None, fx=None):
    """At most one attempt per six hours, and none while today's guide is stored.

    Cardmarket publishes once a day. Called from the five-minute worker loop.
    """
    global _last_attempt
    from uuid import uuid4

    from . import r2_first_service
    from .access_control import require_platform_admin
    from .db import user_connection

    now = now or datetime.now(timezone.utc)
    if not r2_first_service.enabled() or (_last_attempt and now - _last_attempt < REPUBLISH_RETRY):
        return None
    async with user_connection(pool, actor, "r2-first-cardmarket-" + str(uuid4()),
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        if not await _ready(connection):
            return None
        latest = await connection.fetchval("select max(checked_at) from tcg.r2_first_cardmarket_guides")
        # The oldest row per game (index on system_code, checked_at): a partial
        # relink leaves old-generation rows, so this still says republished. Never a
        # scan of the whole 150k-row table inside the 15-second limit.
        stored = set()
        file_dates = []
        check_files = file_date_retry_enabled()
        for system_code in GAMES:
            manifest = await connection.fetchval(
                "select source_manifest_sha256 from tcg.r2_first_cardmarket_guides where system_code=$1 "
                "order by checked_at asc limit 1", system_code)
            if manifest:
                stored.add((system_code, manifest))
                if check_files:
                    # Same index (system_code, checked_at): the newest write's file date.
                    file_dates.append(await connection.fetchval(FILE_DATE_SQL, system_code))
        active = {(p["system_code"], p["manifest_sha256"]) for p in await r2_first_service.sources(connection)
                  if p["system_code"] in GAMES}
    # A republished catalogue has new keys/generation: its guides are hidden
    # until relinked, so relink soon instead of waiting for tomorrow's file.
    priced_systems = {system for system, _ in stored}
    republished = not {pair for pair in active if pair[0] in priced_systems} <= stored
    if not republished:
        if check_files and stale_file(file_dates, now):
            # Today's file has not been stored yet: try again soon, whatever checked_at says.
            if _last_attempt and now - _last_attempt < FILE_RETRY:
                return None
        elif (_last_attempt and now - _last_attempt < RETRY_AFTER) or (
                latest is not None and latest > now - FRESH_FOR):
            return None
    _last_attempt = now
    if fx is None:
        from .fx import EcbHistoricalFxProvider
        fx = EcbHistoricalFxProvider(timeout_seconds=6)
    return await refresh_r2_first_guides(pool, actor, fx, now=now)


_table_ready = False


async def _ready(connection) -> bool:
    # Until the migration is applied, catalogue pages stay exactly as before.
    global _table_ready
    if not _table_ready:
        _table_ready = bool(await connection.fetchval(
            "select to_regclass('tcg.r2_first_cardmarket_guides') is not null"))
    return _table_ready


async def attach_guides(connection, items):
    """Fill a Cardmarket guide on R2-first rows of one page (read-only)."""
    keys = [item["key"] for item in items if str(item.get("key", "")).startswith("x:")]
    if not keys or not await _ready(connection):
        return items
    found = {row["reference_key"]: dict(row) for row in await connection.fetch(READ_SQL, keys)}
    for item in items:
        guide = found.get(item.get("key"))
        if not guide or guide.get("source_manifest_sha256") != item.get("source_manifest_sha256"):
            continue
        quotes = guide["quotes"]
        if isinstance(quotes, str):
            quotes = json.loads(quotes)
        item.update(market_value_minor=guide["market_value_minor"], market_value_high_minor=None,
                    market_value_source=SOURCE, pricing_updated_at=guide["observed_at"],
                    basis_condition="Raw · Cardmarket EU guide, all languages", market_quotes=quotes,
                    cardmarket_match_basis=guide["match_basis"])
        if guide["match_basis"] == "CARDTRADER_CARDMARKET_ID_SHARED_PRINTS":
            item["basis_condition"] = "Raw · Cardmarket EU guide, all languages and regional prints"
    return items


# ------------------------------------------------------------ founder route
# Run the pass now (4 Dec 2026: the scheduled pass waits 20 hours after a
# run, and the last run before #1265 wrote two-day expiries). One run at a
# time, in the background, as the catalogue maintenance actor.
from typing import Annotated  # noqa: E402

from fastapi import APIRouter, Depends, HTTPException, Request  # noqa: E402

from .auth import AuthenticatedUser, require_user  # noqa: E402

router = APIRouter(prefix="/api/v1/founder/catalogue", tags=["r2-cardmarket-guides"])
_manual = {"task": None, "started_at": None, "finished_at": None, "report": None, "error": None}


async def _founder(request, user):
    from .access_control import require_business_founder
    from .db import user_connection
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_business_founder(connection)


@router.post("/r2-cardmarket-guides/refresh", status_code=202)
async def refresh_now(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]):
    """Founder only. Starts one Magic, Yu-Gi-Oh! and Lorcana guide pass now."""
    from uuid import UUID

    from .settings import get_settings
    await _founder(request, user)
    task = _manual["task"]
    if task is not None and not task.done():
        raise HTTPException(409, "A guide pass is already running")
    actor = get_settings().catalogue_maintenance_actor_user_id
    if not actor:
        raise HTTPException(503, "Catalogue maintenance actor is not configured")
    pool = request.app.state.db_pool

    async def run():
        global _last_attempt
        try:
            from .fx import EcbHistoricalFxProvider
            _last_attempt = datetime.now(timezone.utc)
            _manual["report"] = await refresh_r2_first_guides(
                pool, UUID(str(actor)), EcbHistoricalFxProvider(timeout_seconds=6))
        except Exception as exc:  # reported on the status route
            _manual["error"] = type(exc).__name__
            log.error("R2_FIRST_CARDMARKET_GUIDES_MANUAL_FAILED %s", type(exc).__name__)
        finally:
            _manual["finished_at"] = datetime.now(timezone.utc).isoformat()

    _manual.update(started_at=datetime.now(timezone.utc).isoformat(), finished_at=None,
                   report=None, error=None)
    _manual["task"] = asyncio.create_task(run())
    return {"status": "STARTED", "started_at": _manual["started_at"]}


@router.get("/r2-cardmarket-guides/refresh")
async def refresh_status(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]):
    """Founder only. The last manual pass on this instance."""
    await _founder(request, user)
    task = _manual["task"]
    return {"running": bool(task is not None and not task.done()),
            **{key: _manual[key] for key in ("started_at", "finished_at", "report", "error")}}
