"""Funko Pop! product list and UK asking prices, built from UK eBay listings (19 Dec 2026).

Owner direction 19 Dec 2026: no licensed Funko feed; build the list and the prices ourselves from
marketplace data read through the official eBay Browse API the asking collector already uses.

Three switches, all default off:

* ``TCG_FIGURE_MARKET_ENABLED``: the sweep below runs (also needs
  ``TCG_ASKING_NO_CARDMARKET_FEED_ENABLED``, whose claim of the daily eBay allowance it spends).
* ``TCG_FIGURE_MARKET_DISPLAY_ENABLED``: the admitted products are published as the file-stored
  catalogue partition ``ebay_observed_figures`` and their asking price is shown on those rows.
* ``TCG_FIGURE_MARKET_PICTURES_ENABLED``: the row also shows the picture of one of the live eBay
  listings the price was made from, named and linked as an eBay listing.

The sweep, one box number at a time, oldest-swept first:

1. one Browse search ``figure_identity.search_query`` ("Funko Pop #<number>"; UK, fixed price, up to 200
   listings), reserved on the shared daily ledger tcg.reference_asking_runs BEFORE it is made;
2. every listing is read by ``figure_identity.listing_facts``; lots, other product lines, signed,
   loose and damaged-box items and unclear listings are refused;
3. a variant nobody has admitted yet, offered by 3 or more sellers, costs up to 3 item-detail
   calls (3 different sellers). A product is ADMITTED only when 3 different sellers' item
   specifics agree on character and franchise for the same box number, variant marks and
   exclusive sticker (``admit``). Disagreement holds it; nothing is guessed;
4. every listing that is exactly an admitted product, new in its box, is an observation. The
   asking price is the shared outlier-proof estimate (``aggregate_comparables``): 3 distinct
   sellers or no price. A chase, exclusive, flocked, glow or sized variant is its own product
   with its own observations, price and picture.

Stored by migration ``20261219130000_figure_market.sql`` (NOT applied by this change):
tcg.figure_market_products, tcg.figure_market_observations (append-only; the raw material for
the Drop Rate price model), tcg.figure_market_price_history and tcg.figure_market_prices.
Until it is applied the pass reports MIGRATION_MISSING and makes no eBay call.

Never writes inventory, Store Prices, Shopify, ownership or sold observations. Asking prices are
not sale prices and are labelled as asking.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from . import figure_identity as identity
from .access_control import require_platform_admin
from .database_capacity import check_database_capacity
from .ebay_official_client import EbayApiError
from .no_cardmarket_asking import feed_enabled
from .reference_asking_estimator import SOURCE, TTL, _text, aggregate_comparables, listing_terms

log = logging.getLogger(__name__)

SETTING = "figure_market_enabled"
DISPLAY_SETTING = "figure_market_display_enabled"
PICTURE_SETTING = "figure_market_pictures_enabled"
JOB = "FIGURE_MARKET_V1"
PROVIDER = "ebay_observed_figures"
SYSTEM = "FIGURES"
LANGUAGE = "Not applicable"
METHOD_VERSION = "EBAY_UK_NEW_BOXED_ASK_V1"
SOURCE_URL = "https://www.ebay.co.uk/b/Funko-Pop-Vinyl/bn_7024741468"
PERMISSION_REF = "https://developer.ebay.com/join/api-license-agreement"
REFERENCE_SCOPE = "MARKET_OBSERVED_PRODUCT_REFERENCE"
CONTEXT = "CONFIGURED_SHOP_POSTCODE_BENCHMARK"
SEARCH_LIMIT = 200
MIN_SELLERS = 3
DETAILS_PER_VARIANT = 3
MAX_BOX_NUMBER = 2600
SWEEP_EVERY = timedelta(days=3)
MAX_CALLS_PER_RUN = 8
MAX_NUMBERS_PER_RUN = 8
TITLE_LIMIT = 120
# Reader v2 (19 Dec 2026). The first real run (three runs before this time) stored 81 observations under
# box numbers read from counts, sizes, ages and film titles. They stay as append-only history, but
# nothing recorded before this instant may count towards admission, a price or a shown price: products
# admitted before it are not read, prices observed before it are not shown, and an observation or
# estimate timed before it is refused. The observations table has no reader-version column, so the
# cut-off is a time; ``READER_VERSION`` is written on every run receipt from now on.
READER_CUTOFF = datetime(2026, 12, 19, 20, 30, tzinfo=timezone.utc)


def after_cutoff(value) -> bool:
    """An aware time at or after the reader v2 cut-off; anything else (naive, missing, earlier) is not."""
    return isinstance(value, datetime) and value.tzinfo is not None and value >= READER_CUTOFF


def enabled(settings) -> bool:
    """The sweep runs: the claim's feed and this collector are both on (each a real True)."""
    return feed_enabled(settings) and getattr(settings, SETTING, False) is True


def _on(settings, name: str) -> bool:
    """A real True on the settings object; with no settings object, the exact text "true" in the environment."""
    if settings is None:
        return os.getenv("TCG_" + name.upper(), "").strip().lower() == "true"
    return getattr(settings, name, False) is True


def display_enabled(settings=None) -> bool:
    return _on(settings, DISPLAY_SETTING)


def pictures_enabled(settings=None) -> bool:
    return display_enabled(settings) and _on(settings, PICTURE_SETTING)


# --- one listing -------------------------------------------------------------------------------------

def image_url(value: object) -> str | None:
    """An eBay listing picture address in eBay's own fixed shape, or None."""
    if not isinstance(value, Mapping):
        return None
    value = value.get("imageUrl")
    if not isinstance(value, str) or len(value) > 1000:
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if (url.scheme == "https" and url.netloc == "i.ebayimg.com" and not url.query and not url.fragment
            and re.fullmatch(r"/images/g/[A-Za-z0-9_~=-]+/s-l[0-9]{2,4}\.(?:jpg|jpeg|png|webp)", url.path, re.I)):
        return value
    return None


DETAIL_FIELDS = ("itemId", "title", "condition", "conditionId", "localizedAspects", "price", "buyingOptions",
                 "shippingOptions", "itemLocation", "currentBidPrice", "bidCount", "itemEndDate",
                 "estimatedAvailabilities", "gtin", "epid", "image")


def bounded_detail(payload, item_id):
    """Only the fields the matcher reads, bound to the item asked for. Never merged with a summary."""
    if not isinstance(payload, dict) or payload.get("itemId") != item_id:
        return None
    row = {key: payload[key] for key in DETAIL_FIELDS if key in payload}
    row["_evidence_acquisition"] = "GET_ITEM"
    seller = payload.get("seller")
    if isinstance(seller, dict) and isinstance(seller.get("username"), str):
        row["seller"] = {"username": seller["username"]}
    return row


def observe(row, wanted_number: str, now: datetime) -> tuple[dict | None, str | None]:
    """One live UK fixed-price listing of one Pop!: what it is and what it asks, or a refusal."""
    if not isinstance(row, Mapping):
        return None, "INVALID_ROW"
    facts, reason = identity.listing_facts(row, wanted_number=wanted_number)
    if reason:
        return None, reason
    terms, reason = listing_terms(row, now)
    if reason:
        return None, reason
    return {**facts, **terms, "is_new": identity.new_in_box(row), "image_url": image_url(row.get("image")),
            "observed_at": now, "row": row}, None


# --- admission ---------------------------------------------------------------------------------------

def _most(counter: Counter, *, longest: bool) -> str:
    return sorted(counter, key=lambda value: (-counter[value], -len(value) if longest else len(value), value))[0]


def _compatible_names(left: str, right: str) -> bool:
    a, b = identity.name_words(left), identity.name_words(right)
    return bool(a and b) and (a <= b or b <= a)


def admit(observations) -> tuple[list[dict], dict]:
    """``(products, held)`` from item-detail observations.

    Only observations recorded after ``READER_CUTOFF`` whose own item specifics state a character and
    a franchise, and whose title names that character, count. They are
    grouped by box number, variant marks and exclusive sticker; inside a group, sellers who name
    the same character and franchise form one candidate. A candidate becomes a product with 3
    distinct sellers. Two candidates of one group whose franchises agree but whose characters do
    not are both held: the sellers contradict each other. ``held`` counts why, by reason.
    """
    held: Counter[str] = Counter()
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for observation in observations:
        if not after_cutoff(observation.get("observed_at")):
            held["BEFORE_READER_CUTOFF"] += 1
            continue
        if not observation.get("character") or not observation.get("franchise"):
            held["NO_CHARACTER_OR_FRANCHISE_SPECIFIC"] += 1
            continue
        if not identity.name_words(observation["character"]) or not identity.name_words(observation["franchise"]):
            held["NO_CHARACTER_OR_FRANCHISE_SPECIFIC"] += 1
            continue
        if not identity.name_words(observation["character"]) & set(_text(observation.get("title")).split()):
            # The seller's own title must name the character their item specific states (reader v2):
            # a copied or stale specific on another figure's listing never counts towards agreement.
            held["CHARACTER_SPECIFIC_NOT_IN_TITLE"] += 1
            continue
        facets = identity.effective_facets(observation["facets"], observation["character"])
        groups[(observation["box_number"], tuple(sorted(facets)), observation["exclusive"])].append(observation)
    products = []
    for (number, facets, exclusive), rows in sorted(groups.items(), key=lambda item: repr(item[0])):
        rows.sort(key=lambda r: (_text(r["character"]), _text(r["franchise"]), r["seller_hash"], r["item_id"]))
        candidates: list[dict] = []
        for row in rows:
            fits = [c for c in candidates
                    if all(_compatible_names(row["character"], other["character"])
                           and identity.same_franchise(row["franchise"], other["franchise"]) for other in c["rows"])]
            if len(fits) > 1:
                for candidate in fits:
                    candidate["ambiguous"] = True
                continue
            if fits:
                fits[0]["rows"].append(row)
            else:
                candidates.append({"rows": [row], "ambiguous": False})
        ready = []
        for candidate in candidates:
            sellers = {row["seller_hash"] for row in candidate["rows"]}
            if candidate["ambiguous"]:
                held["AMBIGUOUS_CHARACTER_OR_FRANCHISE"] += 1
            elif len(sellers) < MIN_SELLERS:
                held["FEWER_THAN_3_SELLERS_AGREE"] += 1
            else:
                ready.append(candidate)
        for candidate in ready:
            others = [other for other in ready if other is not candidate]
            if any(identity.same_franchise(candidate["rows"][0]["franchise"], other["rows"][0]["franchise"])
                   for other in others):
                held["CHARACTER_CONFLICT"] += 1
                continue
            products.append(_product(number, facets, exclusive, candidate["rows"]))
    return mark_shared_barcodes(products), dict(sorted(held.items()))


def _product(number, facets, exclusive, rows) -> dict:
    character = _most(Counter(row["character"] for row in rows), longest=True)
    franchise = _most(Counter(row["franchise"] for row in rows), longest=False)
    by_seller: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if row.get("gtin"):
            by_seller[row["seller_hash"]].add(row["gtin"])
    stated = {gtin for values in by_seller.values() for gtin in values}
    gtin = next(iter(stated)) if len(stated) == 1 and len(by_seller) >= 2 else None
    epids = {row.get("epid") for row in rows if row.get("epid")}
    label = identity.variant_label(facets, exclusive)
    return {"product_id": identity.product_id(number, franchise, character, facets, exclusive),
            "manufacturer": identity.MANUFACTURER, "product_line": identity.PRODUCT_LINE,
            "box_number": number, "franchise": franchise, "character": character,
            "facets": list(facets), "exclusive": exclusive, "variant_label": label,
            "name": character if label == "Common" else f"{character} ({label})",
            "gtin": gtin, "gtin_shared": False, "epid": epids.pop() if len(epids) == 1 else None,
            "seller_count": len({row["seller_hash"] for row in rows}), "status": "ADMITTED"}


def mark_shared_barcodes(products: list[dict]) -> list[dict]:
    """A barcode two products state (a chase carries its common figure's barcode) identifies neither alone."""
    count = Counter(product["gtin"] for product in products if product.get("gtin"))
    for product in products:
        product["gtin_shared"] = bool(product.get("gtin")) and count[product["gtin"]] > 1
    return products


def matching_products(observation, products) -> list[dict]:
    """Admitted products this observation is exactly (0, 1, or more: more than 1 is unusable)."""
    return [product for product in products
            if identity.match_listing(observation["row"], product) in (None, "CONDITION_NOT_NEW")]


# --- price -------------------------------------------------------------------------------------------

def estimate_figure_asking(product: Mapping[str, Any], rows, *, observed_at: datetime,
                           now: datetime | None = None) -> dict[str, Any]:
    """The shared three-seller, outlier-proof asking estimate for one exact variant, new in box."""
    current = now or datetime.now(timezone.utc)
    result: dict[str, Any] = {
        "source": SOURCE, "method_version": METHOD_VERSION, "basis": "ASKING_PRICE_ESTIMATE",
        "status": "INVALID_EVIDENCE_TIME", "price_gbp_minor": None, "estimate_minor": None,
        "estimate_low_minor": None, "estimate_high_minor": None, "currency": "GBP",
        "condition_basis": "NEW_IN_BOX", "includes_shipping": True, "observed_at": None, "expires_at": None,
        "sample_count": 0, "seller_count": 0, "confidence": "NONE", "evidence": {}, "comparables": [],
        "rejection_counts": {}, "selected_finish": None, "physical_valuation_eligible": False,
        "product_id": product["product_id"]}
    if (not isinstance(observed_at, datetime) or observed_at.tzinfo is None or current.tzinfo is None
            or observed_at > current):
        return result
    if not after_cutoff(observed_at):
        result["status"] = "BEFORE_READER_CUTOFF"
        return result
    result.update(observed_at=observed_at.isoformat(), expires_at=(observed_at + TTL).isoformat())
    if current >= observed_at + TTL:
        result["status"] = "STALE_EVIDENCE"
        return result
    rejected: Counter[str] = Counter()
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, Mapping):
            rejected["INVALID_ROW"] += 1
            continue
        reason = identity.match_listing(row, product)
        listing = None
        if reason is None:
            listing, reason = listing_terms(row, current)
        if reason:
            rejected[reason] += 1
            continue
        by_id[listing["item_id"]].append({
            **listing, "finish": "Normal", "condition": "New", "image_url": image_url(row.get("image")),
            "match_proof": {"system_code": SYSTEM, "product_id": product["product_id"],
                            "box_number": product["box_number"], "variant": product["variant_label"]}})
    result = aggregate_comparables(result, by_id, rejected, observed_at)
    result["condition_basis"] = "NEW_IN_BOX"
    result["evidence"] = {**result.get("evidence", {}), "condition": "New", "condition_basis": "NEW_IN_BOX"}
    return result


def listing_picture(estimate) -> dict | None:
    """The picture of one listing the price was made from (the middle-priced one), with its item id."""
    rows = sorted((row for row in estimate.get("comparables", []) if row.get("image_url")),
                  key=lambda row: (row["delivered_gbp_minor"], row["item_id"]))
    if estimate.get("status") != "READY" or not rows:
        return None
    row = rows[len(rows) // 2]
    return {"image_url": row["image_url"], "item_id": row["item_id"],
            "item_url": "https://www.ebay.co.uk/itm/" + row["item_id"]}


def compact_evidence(estimate, product, digest, query) -> dict:
    rows = [{key: row[key] for key in ("item_id", "seller_hash", "price_gbp_minor", "shipping_gbp_minor")}
            | {"title": str(row.get("title", ""))[:80]} for row in estimate["comparables"]]
    evidence = {"source": SOURCE, "shipping_basis": "ITEM_PLUS_SHIPPING", "shipping_context": CONTEXT,
                "benchmark_digest": digest, "condition": "New", "condition_basis": "NEW_IN_BOX",
                "confidence": estimate["confidence"], "physical_valuation_eligible": False,
                "observed_at": estimate["observed_at"], "method_version": METHOD_VERSION,
                "product_id": product["product_id"], "comparables": rows, "query": query,
                "estimate_low_minor": estimate["estimate_low_minor"], "estimate_minor": estimate["estimate_minor"],
                "estimate_high_minor": estimate["estimate_high_minor"], "sample_count": estimate["sample_count"],
                "seller_count": estimate["seller_count"], "picture": listing_picture(estimate),
                "basis": "UK eBay asking prices, not sold prices"}
    if len(json.dumps(evidence, ensure_ascii=False).encode()) > 32_000:
        raise ValueError("EVIDENCE_SIZE_LIMIT")
    return evidence


# --- catalogue rows ------------------------------------------------------------------------------------

def catalogue_record(product: Mapping[str, Any]) -> dict:
    """One admitted product as a file-stored catalogue row (facts only: no price, no picture)."""
    franchise_slug = "-".join(_text(product["franchise"]).split())
    details = {"manufacturer": product["manufacturer"], "product_line": product["product_line"],
               "franchise": product["franchise"], "character": product["character"],
               "box_number": product["box_number"], "edition": product["variant_label"],
               "source_record_id": product["product_id"], "source_credit": "eBay UK listings",
               "reference_scope": REFERENCE_SCOPE,
               "source_note": f"Agreed by {product['seller_count']} UK sellers' listings"}
    if product.get("gtin") and not product.get("gtin_shared"):
        details["barcode_gtin"] = product["gtin"]
    return {"provider": PROVIDER, "system_code": SYSTEM, "language": LANGUAGE,
            "provider_id": product["product_id"], "product_type": "FIGURE", "name": "Pop! " + product["name"],
            "set_id": "funko-pop-" + franchise_slug,
            "set_name": " · ".join((product["manufacturer"], product["product_line"], product["franchise"])),
            "card_number": product["box_number"], "rarity": None, "finish": None, "release_date": None,
            "source_url": SOURCE_URL, "details": details}


def catalogue_records(products) -> list[dict]:
    """Rows for every ADMITTED product; a repeated product id is an error, never a silent merge."""
    records, seen = [], set()
    for product in products:
        if product.get("status") != "ADMITTED":
            continue
        if product["product_id"] in seen:
            raise ValueError("DUPLICATE_FIGURE_PRODUCT_ID")
        seen.add(product["product_id"])
        records.append(catalogue_record(product))
    return sorted(records, key=lambda record: record["provider_id"])


# --- storage -------------------------------------------------------------------------------------------

READY_SQL = "select to_regclass('tcg.figure_market_prices') is not null"
SWEPT_SQL = """select jsonb_array_elements_text(report->'box_numbers') as box_number, max(started_at) as swept_at
 from tcg.reference_asking_runs
 where started_at>=$1 and report->>'job'=$2 and jsonb_typeof(report->'box_numbers')='array'
 group by 1"""
PRODUCTS_SQL = """select product_id,manufacturer,product_line,box_number,franchise,character,facets,exclusive,
 variant_label,name,gtin,gtin_shared,epid,seller_count,status
 from tcg.figure_market_products where status='ADMITTED' and ($1::text[] is null or box_number=any($1::text[]))
  and admitted_at>=$2
 order by product_id"""
PRODUCT_SQL = """insert into tcg.figure_market_products(product_id,manufacturer,product_line,box_number,
 franchise,character,facets,exclusive,variant_label,name,gtin,gtin_shared,epid,seller_count,status,
 admitted_run_id,last_seen_at)
 values($1,$2,$3,$4,$5,$6,$7::text[],$8,$9,$10,$11,$12,$13,$14,'ADMITTED',$15,$16)
 on conflict (product_id) do update set last_seen_at=excluded.last_seen_at,
  seller_count=greatest(tcg.figure_market_products.seller_count,excluded.seller_count),
  gtin=coalesce(tcg.figure_market_products.gtin,excluded.gtin),
  gtin_shared=tcg.figure_market_products.gtin_shared or excluded.gtin_shared"""
SEEN_SQL = "update tcg.figure_market_products set last_seen_at=$2 where product_id=any($1::text[])"
OBSERVATION_SQL = """insert into tcg.figure_market_observations(run_id,actor_user_id,product_id,box_number,
 facets,exclusive,item_id,seller_hash,price_gbp_minor,shipping_gbp_minor,delivered_gbp_minor,is_new,
 acquisition,title,image_url,observed_at)
 values($1,$2,$3,$4,$5::text[],$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16)"""
HISTORY_SQL = """insert into tcg.figure_market_price_history(run_id,actor_user_id,product_id,estimate_minor,
 estimate_low_minor,estimate_high_minor,currency,listing_count,seller_count,observed_at,checked_at,expires_at,
 method_version,evidence)
 values($1,$2,$3,$4,$5,$6,'GBP',$7,$8,$9,$10,$11,$12,$13::jsonb) returning snapshot_id"""
PRICE_COLUMNS = ("product_id", "snapshot_id", "estimate_minor", "estimate_low_minor", "estimate_high_minor",
                 "currency", "listing_count", "seller_count", "observed_at", "checked_at", "expires_at",
                 "method_version", "evidence")
PRICE_SQL = ("insert into tcg.figure_market_prices(" + ",".join(PRICE_COLUMNS) + ") select "
             + ",".join(PRICE_COLUMNS) + " from tcg.figure_market_price_history where snapshot_id=$1"
             " on conflict (product_id) do update set "
             + ",".join(f"{c}=excluded.{c}" for c in PRICE_COLUMNS if c != "product_id")
             + " returning snapshot_id")


class StopPass(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def due_numbers(swept: Mapping[str, datetime], now: datetime, *, limit: int = MAX_NUMBERS_PER_RUN,
                highest: int = MAX_BOX_NUMBER) -> list[str]:
    """Box numbers to sweep next: never-swept first (ascending), then the longest-ago swept."""
    never = [str(n) for n in range(1, highest + 1) if str(n) not in swept]
    if len(never) >= limit:
        return never[:limit]
    old = sorted((when, int(number)) for number, when in swept.items()
                 if number.isdigit() and 1 <= int(number) <= highest and now - when >= SWEEP_EVERY)
    return (never + [str(number) for _, number in old])[:limit]


def _row_product(row) -> dict:
    product = dict(row)
    product["facets"] = list(product.get("facets") or [])
    return product


class Store:
    def __init__(self, connection, actor):
        self.connection, self.actor = connection, actor

    @asynccontextmanager
    async def transaction(self):
        async with self.connection.transaction():
            await self.connection.execute("select set_config('tcg.user_id',$1,true)", str(self.actor))
            await self.connection.execute("select set_config('tcg.request_id',$1,true)",
                                          "figure-market-" + str(uuid4()))
            await require_platform_admin(self.connection)
            yield

    async def ready(self) -> bool:
        return bool(await self.connection.fetchval(READY_SQL))

    async def swept(self, now):
        async with self.transaction():
            rows = await self.connection.fetch(SWEPT_SQL, now - SWEEP_EVERY * 20, JOB)
        return {str(row["box_number"]): row["swept_at"] for row in rows}

    async def products(self, numbers):
        async with self.transaction():
            rows = await self.connection.fetch(PRODUCTS_SQL, list(numbers) if numbers is not None else None,
                                               READER_CUTOFF)
        return [_row_product(row) for row in rows]

    async def open_run(self, run_id, report):
        async with self.transaction():
            state = await check_database_capacity(self.connection)
            if not state.refresh_allowed:
                raise StopPass(state.reason)
            await self.connection.execute(
                "insert into tcg.reference_asking_runs(id,actor_user_id,report) values($1,$2,$3::jsonb)",
                run_id, self.actor, json.dumps(report))

    async def reserve(self, run_id):
        """One Browse call on the shared ledger, committed before the request (fails closed)."""
        try:
            async with self.transaction():
                return await self.connection.fetchval("select tcg.reserve_reference_asking_request($1)", run_id)
        except Exception as exc:
            raise StopPass("LEDGER_RESERVATION_REFUSED") from exc

    async def save_number(self, run_id, admitted, observations, prices, seen, observed, checked):
        """Everything one box number produced, in one transaction: all of it or none of it."""
        async with self.transaction():
            for product in admitted:
                await self.connection.execute(
                    PRODUCT_SQL, product["product_id"], product["manufacturer"], product["product_line"],
                    product["box_number"], product["franchise"], product["character"], product["facets"],
                    product["exclusive"], product["variant_label"], product["name"], product["gtin"],
                    product["gtin_shared"], product["epid"], product["seller_count"], run_id, observed)
            if seen:
                await self.connection.execute(SEEN_SQL, sorted(seen), observed)
            for item in observations:
                await self.connection.execute(
                    OBSERVATION_SQL, run_id, self.actor, item["product_id"], item["box_number"],
                    sorted(item["facets"]), item["exclusive"], item["item_id"], item["seller_hash"],
                    item["price_gbp_minor"], item["shipping_gbp_minor"], item["delivered_gbp_minor"],
                    item["is_new"], item["listing_evidence"]["acquisition"], item["title"][:TITLE_LIMIT],
                    item["image_url"], observed)
            for product, estimate, evidence in prices:
                snapshot = await self.connection.fetchval(
                    HISTORY_SQL, run_id, self.actor, product["product_id"], estimate["estimate_minor"],
                    estimate["estimate_low_minor"], estimate["estimate_high_minor"], estimate["sample_count"],
                    estimate["seller_count"], observed, checked, observed + TTL, METHOD_VERSION,
                    json.dumps(evidence, ensure_ascii=False))
                if await self.connection.fetchval(PRICE_SQL, snapshot) != snapshot:
                    raise StopPass("PRICE_WRITE_MISMATCH")

    async def finish(self, run_id, status, report):
        async with self.transaction():
            await self.connection.execute(
                "update tcg.reference_asking_runs set status=$2,finished_at=clock_timestamp(),report=$3::jsonb "
                "where id=$1 and status='RUNNING'", run_id, status, json.dumps(report, default=str))


# --- the sweep ---------------------------------------------------------------------------------------

def _now():
    return datetime.now(timezone.utc)


async def _get_item(client, item_id):
    return await client.get_item(item_id)


def unknown_variants(observations, products) -> list[list[dict]]:
    """Variants no admitted product explains, offered by 3+ sellers: one list of listings per variant,
    one listing per seller, most sellers first."""
    groups: dict[tuple, dict[str, dict]] = defaultdict(dict)
    for observation in observations:
        if matching_products(observation, products):
            continue
        key = (tuple(sorted(observation["facets"])), observation["exclusive"])
        groups[key].setdefault(observation["seller_hash"], observation)
    ready = [sorted(by_seller.values(), key=lambda o: (o["delivered_gbp_minor"], o["item_id"]))
             for by_seller in groups.values() if len(by_seller) >= MIN_SELLERS]
    return sorted(ready, key=lambda rows: (-len(rows), rows[0]["item_id"]))


async def sweep_number(store, client, run_id, number, budget, *, clock, details_of, digest, report, apply):
    """One box number: search, admit new variants if calls allow, price every admitted product."""
    calls, query = 0, identity.search_query(number)
    await store.reserve(run_id)
    calls += 1
    payload = await client.search_items(query=query, limit=SEARCH_LIMIT, item_location_country="GB",
                                        fixed_price_only=True)
    observed = clock()
    summaries = payload.get("itemSummaries", []) if isinstance(payload, dict) else None
    if not isinstance(summaries, list) or len(summaries) > SEARCH_LIMIT:
        raise StopPass("INVALID_BROWSE_SUMMARIES")
    observations = []
    for row in summaries:
        observation, reason = observe(row, number, observed)
        if reason:
            report["rejections"][reason] = report["rejections"].get(reason, 0) + 1
        else:
            observations.append(observation)
    report.setdefault("by_number", {})[number] = {"listings": len(summaries), "kept": len(observations),
                                                  "rejected": len(summaries) - len(observations)}
    products = await store.products([number])
    known = {product["product_id"] for product in products}
    detailed = []
    for rows in unknown_variants(observations, products):
        chosen = rows[:DETAILS_PER_VARIANT]
        if calls + len(chosen) > budget:
            report["variants_waiting_for_calls"] = report.get("variants_waiting_for_calls", 0) + 1
            continue
        for summary in chosen:
            await store.reserve(run_id)
            calls += 1
            item_id = summary["row"].get("itemId")
            detail = bounded_detail(await details_of(client, item_id), item_id)
            observation, reason = observe(detail, number, clock()) if detail is not None else (None, "INVALID_DETAIL")
            if reason:
                report["rejections"][reason] = report["rejections"].get(reason, 0) + 1
            else:
                detailed.append(observation)
    admitted, held = admit(detailed)
    admitted = [product for product in admitted if product["product_id"] not in known]
    for reason, count in held.items():
        report["held"][reason] = report["held"].get(reason, 0) + count
    products = mark_shared_barcodes(products + admitted)
    stored, prices, seen = [], [], set()
    for observation in observations:
        matches = matching_products(observation, products)
        if len(matches) > 1:
            report["rejections"]["MATCHES_SEVERAL_PRODUCTS"] = report["rejections"].get("MATCHES_SEVERAL_PRODUCTS", 0) + 1
        product_id = matches[0]["product_id"] if len(matches) == 1 else None
        if product_id:
            seen.add(product_id)
        stored.append({**observation, "product_id": product_id})
    for product in products:
        rows = [o["row"] for o in stored if o["product_id"] == product["product_id"]]
        estimate = estimate_figure_asking(product, rows, observed_at=observed, now=clock())
        report["outcomes"][estimate["status"]] = report["outcomes"].get(estimate["status"], 0) + 1
        if estimate["status"] == "READY":
            prices.append((product, estimate, compact_evidence(estimate, product, digest, query)))
    if apply:
        await store.save_number(run_id, admitted, stored, prices, seen & known, observed, max(observed, clock()))
    report["listings"] += len(summaries)
    report["observations"] += len(stored)
    report["admitted"] += len(admitted)
    report["priced"] += len(prices)
    return calls


async def figure_market_pass(pool, actor, client, *, max_calls, postcode, apply=True, numbers=None, clock=_now,
                             details_of=_get_item, lock_name=None, store_factory=None):
    """Sweep the next box numbers within ``max_calls`` Browse calls. Returns a report.

    Holds the asking collector's advisory lock, so it never runs beside another collector. An eBay
    failure stops the pass with a receipt; the box number it was on stores nothing. ``apply=False``
    makes the same calls and reports what would be stored, writing only the run receipt.
    """
    from .reference_asking_backfill import LOCK_NAME, benchmark_digest
    report = {"version": 1, "job": JOB, "status": "RUNNING", "apply": bool(apply), "box_numbers": [],
              "reader_version": identity.READER_VERSION, "query_template": identity.SEARCH_QUERY_TEMPLATE,
              "by_number": {},
              "requests": 0, "listings": 0, "observations": 0, "admitted": 0, "priced": 0, "outcomes": {},
              "rejections": {}, "held": {}}
    if type(max_calls) is not int or max_calls < 1:
        report.update(status="SKIPPED", stop_reason="NO_CALLS")
        return report
    max_calls = min(max_calls, MAX_CALLS_PER_RUN)
    digest = benchmark_digest(postcode)
    actor = UUID(str(actor))
    async with pool.acquire() as connection:
        store = (store_factory or Store)(connection, actor)
        if not await store.ready():
            report.update(status="SKIPPED", stop_reason="MIGRATION_MISSING")
            return report
        if not await connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))",
                                         lock_name or LOCK_NAME):
            report.update(status="SKIPPED", stop_reason="ASKING_COLLECTOR_RUNNING")
            return report
        run_id, status = uuid4(), "COMPLETE"
        try:
            if numbers is None:
                numbers = due_numbers(await store.swept(clock()), clock())
            numbers = [str(number) for number in numbers][:MAX_NUMBERS_PER_RUN]
            if not numbers:
                report.update(status="SKIPPED", stop_reason="NOTHING_DUE")
                return report
            try:
                await store.open_run(run_id, report)
            except StopPass as exc:
                report.update(status="STOPPED", stop_reason=exc.code)
                return report
            report["run_id"] = str(run_id)
            try:
                for number in numbers:
                    remaining = max_calls - report["requests"]
                    if remaining < 1:
                        status, report["stop_reason"] = "INCOMPLETE", "REQUEST_LIMIT"
                        break
                    report["requests"] += await sweep_number(
                        store, client, run_id, number, remaining, clock=clock, details_of=details_of,
                        digest=digest, report=report, apply=apply)
                    report["box_numbers"].append(number)
            except EbayApiError as exc:
                status = "STOPPED"
                report.update(stop_reason="EBAY_PROVIDER_ERROR", provider_status=exc.status_code)
            except StopPass as exc:
                status = "STOPPED"
                report["stop_reason"] = exc.code
            except Exception as exc:  # the receipt below must still be written
                status = "FAILED"
                report.update(stop_reason="FIGURE_MARKET_FAILED", error_class=type(exc).__name__)
            report["status"] = status
            try:
                await store.finish(run_id, status, report)
            except Exception as exc:
                report["receipt_persistence_error"] = type(exc).__name__
        finally:
            await connection.fetchval("select pg_advisory_unlock(hashtextextended($1,0))", lock_name or LOCK_NAME)
    log.warning("EBAY_FIGURE_MARKET %s", json.dumps(report, sort_keys=True, default=str))
    return report


# --- display -----------------------------------------------------------------------------------------

DISPLAY_SQL = """select product_id, estimate_minor, estimate_high_minor, seller_count, observed_at, expires_at,
 evidence->'picture' as picture
 from tcg.figure_market_prices
 where product_id=any($1::text[]) and expires_at>$2 and seller_count>=3 and observed_at>=$3"""
ASKING_BASIS = "New in box · UK eBay asking prices, 3 or more sellers, delivered. Not a sale price."
_table_ready = False


async def attach_prices(connection, items, settings=None, *, now=None):
    """Asking price (and, with its own switch, an eBay listing picture) on this source's rows of one page.

    Read only. Off, before the migration, expired or under 3 sellers: the row is left exactly as
    it was. The price belongs to the row's own product id; no other variant is ever consulted.
    """
    global _table_ready
    if not display_enabled(settings):
        return items
    wanted = {item["provider_id"]: item for item in items
              if item.get("provider") == PROVIDER and isinstance(item.get("provider_id"), str)}
    if not wanted:
        return items
    if not _table_ready:
        _table_ready = bool(await connection.fetchval(READY_SQL))
        if not _table_ready:
            return items
    now = now or _now()
    for row in await connection.fetch(DISPLAY_SQL, sorted(wanted), now, READER_CUTOFF):
        item = wanted.get(row["product_id"])
        amount, sellers = row["estimate_minor"], row["seller_count"]
        if not after_cutoff(row["observed_at"]):
            continue
        if item is None or type(amount) is not int or amount <= 0 or type(sellers) is not int or sellers < MIN_SELLERS:
            continue
        item.update(market_value_minor=amount, market_value_high_minor=row["estimate_high_minor"],
                    market_value_source="EBAY_UK_ASKING", pricing_updated_at=row["observed_at"],
                    basis_condition=ASKING_BASIS, market_seller_count=sellers)
        picture = row["picture"]
        if isinstance(picture, str):
            try:
                picture = json.loads(picture)
            except ValueError:
                picture = None
        if (pictures_enabled(settings) and isinstance(picture, Mapping)
                and image_url({"imageUrl": picture.get("image_url")})
                and re.fullmatch(r"https://www\.ebay\.co\.uk/itm/\d{6,20}", str(picture.get("item_url")))):
            item.update(image_url=picture["image_url"], image_source="EBAY_LISTING",
                        image_link_url=picture["item_url"],
                        image_note="Picture from a current eBay listing of this exact figure")
    return items


# --- publication -------------------------------------------------------------------------------------

def revision_of(records) -> str:
    digest = hashlib.sha256("\n".join(json.dumps(record, sort_keys=True, ensure_ascii=False)
                                      for record in records).encode()).hexdigest()
    return f"ebay-observed-figures-v1;rows={len(records)};sha256:{digest}"


async def publish_products(pool, actor, settings, *, object_store=None) -> dict:
    """Publish every ADMITTED product as the ``ebay_observed_figures`` catalogue partition.

    Platform admin only, display switch required. The same verified upload, read-back and
    compare-and-swap publication every file-stored catalogue uses; a failure leaves the
    previous generation in place. An unchanged product list is not republished.
    """
    if not display_enabled(settings):
        raise PermissionError("TCG_FIGURE_MARKET_DISPLAY_ENABLED is not enabled; nothing published")
    import asyncio
    from . import r2_first_catalogue as codec, r2_first_import, r2_first_service as service
    actor = UUID(str(actor))
    async with pool.acquire() as connection:
        store = Store(connection, actor)
        if not await store.ready():
            return {"status": "MIGRATION_MISSING"}
        records = catalogue_records(await store.products(None))
        async with store.transaction():
            current = await connection.fetchrow(
                "select generation,source_revision from tcg_private.r2_first_catalogue_publications "
                "where provider=$1 and system_code=$2 and language=$3", PROVIDER, SYSTEM, LANGUAGE)
    if not records:
        return {"status": "NOTHING_ADMITTED"}
    revision = revision_of(records)
    if current and current["source_revision"] == revision:
        return {"status": "UNCHANGED", "rows": len(records)}
    bundle = await asyncio.to_thread(codec.prepare_catalogue, records, provider=PROVIDER, system_code=SYSTEM,
                                     language=LANGUAGE, source_url=SOURCE_URL, source_revision=revision,
                                     permission_ref=PERMISSION_REF)
    object_store = object_store or service.storage()
    manifest = await codec.upload_and_verify(bundle, object_store)
    snapshot = await codec.load_catalogue(manifest, object_store)
    try:
        smoke = await asyncio.to_thread(snapshot.search, limit=1)
        if smoke["total"] and not smoke["items"]:
            raise codec.R2FirstCatalogueError("Reconstructed search failed")
        result = await r2_first_import.publish_verified(
            pool, actor, snapshot, expected_generation=int(current["generation"]) if current else 0)
    finally:
        snapshot.close()
    return {**result, "source": PROVIDER, "rows": len(records), "searchable_records": smoke["total"]}
