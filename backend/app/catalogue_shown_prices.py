"""Highest value first for the trading-card library held in the database, by the figure shown.

Owner decision, 19 Dec 2026: a category, game or set lists the highest value first; items with
no price follow every priced item, in name order. For Pokemon, One Piece, Dragon Ball, Naruto
and sealed the value order had two faults (measured on production, 19 Dec 2026):

* slow: every matching printing was priced before the page was cut (One Piece 4.8 s);
* wrong key: rows were ordered by the stored guide, but the figure a row shows is chosen after
  the page is read (a UK asking average replaces the guide on about 670 printings; a shared
  alias price, a regional sales figure or a dated last-known amount can be shown instead).

This module stores, per browse row, the figure that row shows (``tcg.catalogue_shown_prices``,
migration 20261219220000) and orders a value page with one indexed read of that table. The
figure is chosen by the browser's own code: the fill reads each row with
``catalogue_browser.product_query`` and ``catalogue_browser.decorate_rows`` (the functions the
product page uses) and ``shown_figure`` below, which is the screen's choice
(``static/catalogue-browser.js`` ``marketPrice``) reduced to its amount. A parity test feeds
the same rows to both (tests/ui/catalogue-shown-price-parity.cjs).

The page then reads and decorates its rows exactly as a name-ordered page does, so a row always
shows its fresh figure. If prices changed since the fill, the fresh figure can differ from the
stored one used to place the row; the page logs how many rows differ
(``CATALOGUE_SHOWN_VALUE_DRIFT``), never changes the figure.

Switch ``TCG_SQL_VALUE_SORT_ENABLED`` (default off). Off: nothing here runs and browsing is
exactly as before. On but the table is missing, empty, not yet filled by a complete sweep,
older than its life, or filled under the other setting of the estimate display switch: the
value order is computed as before. Searches (typed text), saved keys, "in my collection"
filters and the comic, sports and figure sections also keep the previous order.

Read only for browsing. The fill writes only this table and its receipts.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import asyncpg

from .japanese_language_display import scoped_query

log = logging.getLogger(__name__)

SETTING = "TCG_SQL_VALUE_SORT_ENABLED"
LIFE = timedelta(days=2)                 # a stored figure older than this is not used
# 20 Dec 2026: the first production sweep (19 Dec 19:17 UTC) was not followed by another for
# over seven hours: a new sweep waited 12 hours unless one of four weekly/daily guide jobs had
# finished, so hourly eBay asking prices, Drop Rate estimates and CardTrader exact-link guides
# never made one due. A sweep is now due every REFRESH_EVERY at the latest, and as soon as any
# price feed the browse rows read has finished since the last sweep began (at most once per
# MIN_GAP). Both can be tuned without a deploy (minutes; clamped).
REFRESH_EVERY = timedelta(hours=3)       # a new sweep starts this long after the last one began
MIN_GAP = timedelta(hours=1)             # a price-triggered sweep waits this long after the last one began
REFRESH_SETTING = "TCG_SQL_VALUE_SORT_REFRESH_MINUTES"
MIN_GAP_SETTING = "TCG_SQL_VALUE_SORT_MIN_GAP_MINUTES"
PAUSE_SETTING = "TCG_SQL_VALUE_SORT_BATCH_PAUSE_MS"
BATCH_PAUSE_MS = 50                      # a short yield to other database work between batches
BATCH = 200                              # rows read, decorated and written per transaction
PASS_ROWS = 100_000                      # rows per pass; a longer sweep resumes on the next pass
RETRY_AFTER = timedelta(hours=1)         # a failed pass is retried (from its cursor) after this
LOCK_ID = 847220141                      # one sweep at a time across processes (overlapping deploys)
_LOCAL = asyncio.Lock()                  # ...and within this process
NOBODY = UUID(int=0)                     # owner for the fill's reads: no inventory, no owned counts
NOT_TCG = ("SPORTS_CARDS", "FIGURES", "MARVEL_COMICS", "DC_COMICS", "OTHER_COMICS", "MANGA")
_ON = {"1", "true", "yes", "on"}


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in _ON


def _minutes(setting: str, default: timedelta, low: int, high: int) -> timedelta:
    try:
        value = int(os.getenv(setting, "").strip())
    except ValueError:
        return default
    return timedelta(minutes=min(max(value, low), high))


def refresh_every() -> timedelta:
    return _minutes(REFRESH_SETTING, REFRESH_EVERY, 60, 12 * 60)


def min_gap() -> timedelta:
    return min(_minutes(MIN_GAP_SETTING, MIN_GAP, 15, 12 * 60), refresh_every())


def _batch_pause() -> float:
    try:
        value = int(os.getenv(PAUSE_SETTING, "").strip())
    except ValueError:
        value = BATCH_PAUSE_MS
    return min(max(value, 0), 2000) / 1000


def _estimates_display() -> bool:
    from .drop_rate_estimates import display_enabled
    return display_enabled()


# --- The figure a row shows (static/catalogue-browser.js marketPrice, amount only) -------------

_UNSUPPORTED_SOURCES = frozenset({
    "DROP_RATE_COMPUTED_MARKET_V1", "CARDTRADER_EXPANSION_ASKING", "TCGCSV_TCGPLAYER_CATALOGUE",
    "CARDMARKET_GUIDE_V1", "CARDMARKET_BULK_SINGLES", "CARDMARKET_BULK", "CARDMARKET_CATALOGUE",
    "CARDMARKET_ESTIMATE", "POKEWALLET_POKEMON_CARDMARKET_CATALOGUE", "SHARED_CATALOGUE_REFERENCE",
    "TCGDEX_CARDMARKET", "TCGDEX_CARDMARKET_VARIANT"})
_EU_GUIDE_SOURCES = frozenset({
    "CARDMARKET_GUIDE_V1", "CARDMARKET_BULK_SINGLES", "CARDMARKET_BULK", "CARDMARKET_CATALOGUE",
    "CARDMARKET_ESTIMATE", "POKEWALLET_POKEMON_CARDMARKET_CATALOGUE", "TCGDEX_CARDMARKET",
    "TCGDEX_CARDMARKET_VARIANT"})
_EU_GUIDE_METHODS = frozenset({"UK_ASKING_AVERAGE_V1", "CATALOGUE_CARDMARKET_V1", "CARDMARKET_CATALOGUE_GUIDE"})
_GUIDE_METHODS = frozenset({"CATALOGUE_CARDMARKET_V1", "CARDMARKET_CATALOGUE_GUIDE",
                            "DROP_RATE_UK_EU_MARKET_V1", "DROP_RATE_COMPUTED_MARKET_V1"})
_MODEL_METHODS = frozenset({"DROP_RATE_COMPUTED_MARKET_V1", "DROP_RATE_UK_EU_MARKET_V1"})
_ASKING_FINISHES = frozenset({"Normal", "Holo", "Reverse Holo", "Foil", "Parallel", "Alt Art", "Manga"})
_REGIONAL = frozenset({("TCGDEX_CARDMARKET", "EU", "avg7"), ("TCGDEX_CARDMARKET", "EU", "avg7-holo"),
                       ("TCGDEX_CARDMARKET_VARIANT", "EU", "avg7"), ("TCGDEX_CARDMARKET_VARIANT", "EU", "avg7-holo"),
                       ("CARDMARKET_PUBLIC_BULK", "EU", "avg7"), ("CARDMARKET_PUBLIC_BULK", "EU", "avg7-holo"),
                       ("TCGDEX_TCGPLAYER", "US", "marketPrice")})
_SAFE = 2 ** 53 - 1


def _amount(value) -> int | None:
    """Number.isSafeInteger(value) && value > 0."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if isinstance(value, int) and 0 < value <= _SAFE else None


def _safe_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if isinstance(value, int) and abs(value) <= _SAFE else None


def _ms(value) -> float | None:
    """Date.parse for the ISO strings the API sends (and the datetimes the server holds)."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp() * 1000


def _is_eu_guide(source) -> bool:
    return (isinstance(source, dict) and source.get("status") in ("REFERENCE_ESTIMATE", "CATALOGUE_GUIDE")
            and source.get("method") in _EU_GUIDE_METHODS)


def _unsupported(row) -> bool:
    shared = row.get("shared_price")
    return (row.get("market_value_source") in _UNSUPPORTED_SOURCES
            or (isinstance(shared, dict) and shared.get("status") in ("REFERENCE_ESTIMATE", "CATALOGUE_GUIDE",
                                                                      "UK_EU_MARKET_ESTIMATE")))


def _uk_sold(row) -> int | None:
    shared = row.get("shared_price")
    if (isinstance(shared, dict) and shared.get("status") in ("AVAILABLE", "CONDITION_REFERENCE")
            and not _is_eu_guide(shared) and shared.get("method") not in _MODEL_METHODS
            and _amount(shared.get("market_value_minor"))):
        return _amount(shared.get("market_value_minor"))
    if not _unsupported(row) and _amount(row.get("market_value_minor")):
        return _amount(row.get("market_value_minor"))
    return None


def _asking_estimate(row, now_ms) -> int | None:
    estimate = row.get("asking_price_estimate")
    if row.get("product_type") != "CARD" or not isinstance(estimate, dict):
        return None
    check = estimate.get("cardmarket_check")
    if isinstance(check, dict) and check.get("status") == "DISAGREES":
        return None
    low, high = _amount(estimate.get("estimate_minor")), _safe_int(estimate.get("estimate_high_minor"))
    listings, sellers = _safe_int(estimate.get("listing_count")), _safe_int(estimate.get("seller_count"))
    if (estimate.get("status") != "ASKING_PRICE_ESTIMATE" or estimate.get("source") != "EBAY_OFFICIAL_BROWSE"
            or estimate.get("method_version") != "EBAY_UK_RAW_ASK_V1" or estimate.get("currency") != "GBP"
            or estimate.get("shipping_basis") != "ITEM_PLUS_SHIPPING"
            or estimate.get("shipping_context") != "CONFIGURED_SHOP_POSTCODE_BENCHMARK"
            or estimate.get("physical_valuation_eligible") is not False
            or "recommended_retail_minor" not in estimate or estimate.get("recommended_retail_minor") is not None
            or estimate.get("condition") != "Near Mint" or estimate.get("finish") not in _ASKING_FINISHES
            or not low or high is None or high < low or listings is None or listings < 3
            or sellers is None or sellers < 3 or sellers > listings):
        return None
    observed, expires = _ms(estimate.get("observed_at")), _ms(estimate.get("expires_at"))
    window = 3 * 86_400_000
    if (observed is None or expires is None or not observed <= now_ms or observed < now_ms - window
            or not expires > now_ms or expires > observed + window):
        return None
    return low


def _regional(row, now_ms) -> list[dict]:
    shared = row.get("shared_price") if isinstance(row.get("shared_price"), dict) else None
    if (row.get("regional_context_permission") is not True or row.get("provider") != "TCGdex"
            or row.get("system_code") != "POKEMON_TCG" or row.get("source_kind") != "REFERENCE"
            or (shared and shared.get("status") == "AVAILABLE")
            or (shared and _amount(shared.get("market_value_minor")) and not _unsupported(row))
            or (_amount(row.get("market_value_minor")) and not _unsupported(row))):
        return []
    kept = []
    for quote in row.get("regional_quotes") or []:
        if not isinstance(quote, dict):
            continue
        sale = quote.get("regional_sale") if isinstance(quote.get("regional_sale"), dict) else {}
        if (quote.get("source"), sale.get("region"), sale.get("source_field")) not in _REGIONAL:
            continue
        fx, observed = _ms(sale.get("fx_effective_at")), _ms(quote.get("observed_at"))
        try:
            rate = float(sale.get("fx_rate_to_gbp"))
        except (TypeError, ValueError):
            continue
        if (fx is None or observed is None or not fx <= observed or fx < observed - 7 * 86_400_000
                or not math.isfinite(rate) or rate <= 0 or not sale.get("fx_source")
                or sale.get("physical_valuation_eligible") is not False
                or not _amount(sale.get("price_gbp_minor"))
                or not quote.get("variant_id") or not quote.get("product_id")
                or not 0 <= now_ms - observed <= 7 * 86_400_000):
            continue
        kept.append(quote)
    return kept


def _eu_guide(row) -> int | None:
    shared = row.get("shared_price")
    if _is_eu_guide(shared) and _amount(shared.get("market_value_minor")):
        return _amount(shared.get("market_value_minor"))
    if row.get("market_value_source") in _EU_GUIDE_SOURCES and _amount(row.get("market_value_minor")):
        return _amount(row.get("market_value_minor"))
    return None


def _reference_text(shared) -> int | None:
    """DropRateReferenceValue.text({reference_value: shared}) reduced to its amount."""
    status, method = shared.get("status"), shared.get("method")
    if status == "AVAILABLE" and method not in _GUIDE_METHODS:
        return _amount(shared.get("market_value_minor"))
    if _is_eu_guide(shared):
        return _amount(shared.get("market_value_minor"))
    if status == "STALE":
        return _amount(shared.get("last_known_minor"))
    return None


def shown_figure(row, *, now: datetime | None = None) -> tuple[int | None, str | None]:
    """(pence, internal code) of the first figure the browse tile shows for ``row``, or (None, None).

    Same order as the screen: the checked UK asking average, sold evidence, an asking median,
    regional sales (the lowest when several), a guide, a dated last-known amount. The Drop Rate
    estimate counts only when the row carries one (the display switch adds it). The codes are
    for audit in the database and are never sent to a screen.
    """
    now_ms = (now or datetime.now(timezone.utc)).timestamp() * 1000
    value = _amount(row.get("market_value_minor"))
    if row.get("market_value_source") == "DROP_RATE_UK_ASKING_MARKET_V1" and row.get("product_type") == "CARD" and value:
        return value, "ASKING_AVERAGE"
    sold = _uk_sold(row)
    if sold:
        return sold, "VALUE"
    asking = _asking_estimate(row, now_ms)
    if asking:
        return asking, "ASKING_MEDIAN"
    sales = _regional(row, now_ms)
    bulk = [q for q in sales if q.get("source") == "CARDMARKET_PUBLIC_BULK"]
    chosen = bulk or sales
    if chosen:
        return min(q["regional_sale"]["price_gbp_minor"] for q in chosen), "REGIONAL_SALES"
    guide = _eu_guide(row)
    if guide:
        return guide, "GUIDE"
    shared = row.get("shared_price")
    if isinstance(shared, dict) and shared.get("method") not in _MODEL_METHODS:
        amount = _reference_text(shared)
        if amount:
            return amount, "LAST_KNOWN" if shared.get("status") == "STALE" else "SHARED"
        # The screen shows the shared text here (no figure) and stops.
        return _estimate(row)
    if _unsupported(row):
        return _estimate(row)
    if value:
        return value, "VALUE"
    return _estimate(row)


def _estimate(row) -> tuple[int | None, str | None]:
    estimate = row.get("drop_rate_estimate")
    if isinstance(estimate, dict) and estimate.get("is_estimate") is True and _amount(estimate.get("estimate_minor")):
        return _amount(estimate.get("estimate_minor")), "ESTIMATE"
    return None, None


# --- Reading a value page ---------------------------------------------------------------------

READY_SQL = """select sweep_id,finished_at,report from tcg.catalogue_shown_price_runs
 where status='COMPLETE' and report->>'sweep_complete'='true' order by started_at desc limit 1"""

_PAGE_COLUMNS = "key,shown_value_minor,sort_name,provider,system_code,language,provider_id,catalogue_id,source_kind"
PAGE_SQL = """-- CATALOGUE_SHOWN_VALUE_ORDER: one page of keys, priced rows by the figure shown, then unpriced by name
select page.* from (
 select priced.*,0 as part,row_number() over(order by priced.shown_value_minor {direction},priced.key {direction}) as n
 from (select g.* from unnest($1::text[]) as s(code) cross join lateral (
   select {columns} from tcg.catalogue_shown_prices
   where system_code=s.code and shown_value_minor is not null and expires_at>$2{filters}
   order by shown_value_minor {direction},key {direction} limit $3) g
  order by g.shown_value_minor {direction},g.key {direction} limit $3) priced
 union all
 select unpriced.*,1,row_number() over(order by unpriced.sort_name,unpriced.key)
 from (select g.* from unnest($1::text[]) as s(code) cross join lateral (
   select {columns} from tcg.catalogue_shown_prices
   where system_code=s.code and shown_value_minor is null and expires_at>$2{filters}
   order by sort_name,key limit $3) g
  order by g.sort_name,g.key limit $3) unpriced
) page order by page.part,page.n limit $4 offset $5"""


def page_sql(descending: bool, filters: str) -> str:
    return PAGE_SQL.format(direction="desc" if descending else "asc", columns=_PAGE_COLUMNS, filters=filters)


# Pictured products first (browse_pictures.py, TCG_BROWSE_PICTURE_FIRST_ENABLED, default off; migration
# 20261220200000): the same two halves once per picture group (0 shows a picture, 1 not measured,
# 2 none), each one index range read; inside a group the order is exactly PAGE_SQL's.
PICTURE_PAGE_SQL = """-- CATALOGUE_SHOWN_VALUE_ORDER_PICTURES: one page of keys, pictured rows first, then as PAGE_SQL
select page.* from (
 select priced.*,priced.picture_rank*2 as part,row_number() over(partition by priced.picture_rank
        order by priced.shown_value_minor {direction},priced.key {direction}) as n
 from (select g.* from unnest(array[0,1,2]::smallint[]) as r(rank) cross join unnest($1::text[]) as s(code)
   cross join lateral (
   select {columns},picture_rank from tcg.catalogue_shown_prices
   where system_code=s.code and picture_rank=r.rank and shown_value_minor is not null and expires_at>$2{filters}
   order by shown_value_minor {direction},key {direction} limit $3) g) priced
 union all
 select unpriced.*,unpriced.picture_rank*2+1,row_number() over(partition by unpriced.picture_rank
        order by unpriced.sort_name,unpriced.key)
 from (select g.* from unnest(array[0,1,2]::smallint[]) as r(rank) cross join unnest($1::text[]) as s(code)
   cross join lateral (
   select {columns},picture_rank from tcg.catalogue_shown_prices
   where system_code=s.code and picture_rank=r.rank and shown_value_minor is null and expires_at>$2{filters}
   order by sort_name,key limit $3) g) unpriced
) page order by page.part,page.n limit $4 offset $5"""
PICTURE_COLUMN_SQL = """select exists(select 1 from information_schema.columns where table_schema='tcg'
 and table_name='catalogue_shown_prices' and column_name='picture_rank')"""


def picture_page_sql(descending: bool, filters: str) -> str:
    return PICTURE_PAGE_SQL.format(direction="desc" if descending else "asc", columns=_PAGE_COLUMNS,
                                   filters=filters)


def _picture_first() -> bool:
    from .browse_pictures import enabled
    return enabled()


def applies(*, sort, q, keys, owned, browse_group, category, system_code, product_type) -> bool:
    """Whether this listing can take the stored order (anything else keeps the previous order)."""
    from .catalogue_browser import browse_systems
    if not enabled() or sort not in ("value_desc", "value_asc") or str(q or "").strip() or keys is not None:
        return False
    if owned != "all" or browse_group:
        return False
    # The trading-card section, or a card/sealed listing: the rows the table holds.
    if category not in ("", "TCG") or product_type not in ("", "CARD", "SEALED"):
        return False
    if not category and not product_type:
        return False
    return not system_code or all(system not in NOT_TCG for system in browse_systems(system_code))


async def _ready(connection, now) -> dict | None:
    """The latest complete sweep, if it is current and matches the estimate display switch."""
    try:
        async with connection.transaction():   # a missing table must not poison the page's transaction
            latest = await connection.fetchrow(READY_SQL)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("CATALOGUE_SHOWN_VALUE_UNAVAILABLE type=%s", type(exc).__name__)
        return None
    if latest is None:
        return None
    report = latest["report"]
    report = json.loads(report) if isinstance(report, str) else dict(report or {})
    finished = latest["finished_at"]
    if (finished is None or finished <= now - LIFE or report.get("estimates_display") is not _estimates_display()
            or not report.get("rows")):
        return None
    return report


async def page(connection, *, owner_id, system_code, language, set_id, provider, category, product_type,
               descending, limit, offset, now=None, picture_first=False):
    """The value page's rows, read like a name-ordered page, or None to keep the previous order.

    ``picture_first`` (browse_pictures.py, the default order only): rows that show a picture come
    first, then rows not yet measured, then rows with none; each group in the order below. Used only
    once a complete sweep has stored every row's picture state; until then the order is as before.

    Returns ``(rows, stored)``: up to ``limit + 1`` SQL rows in value order (the extra row tells
    the caller there is a next page) and the stored figure of each key.
    """
    from .catalogue_browser import browse_systems, product_query
    now = now or datetime.now(timezone.utc)
    ready = await _ready(connection, now)
    if ready is None:
        return None
    systems = browse_systems(system_code) if system_code else sorted(ready.get("systems") or [])
    if not systems:
        return None
    args = [systems, now, offset + limit + 1, limit + 1, offset]
    filters = []

    def bind(value):
        args.append(value)
        return f"${len(args)}"
    for column, value in (("language", language), ("set_id", set_id), ("product_type", product_type),
                          ("provider", provider)):
        if value is not None and value != "":
            filters.append(f" and {column}={bind(value)}")
    pictures = picture_first and ready.get("picture_rank") is True
    sql = (picture_page_sql if pictures else page_sql)(descending, "".join(filters))
    try:
        async with connection.transaction():
            chosen = [dict(row) for row in await connection.fetch(sql, *args)]
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("CATALOGUE_SHOWN_VALUE_PAGE_FAILED type=%s", type(exc).__name__)
        return None
    stored = {row["key"]: row["shown_value_minor"] for row in chosen}
    if not chosen:
        return [], stored
    try:
        async with connection.transaction():
            query, params = product_query(owner_id=owner_id, system_code=system_code, language=language,
                                          category=category, set_id=set_id, provider=provider,
                                          product_type=product_type, sort="name", keys=list(stored),
                                          limit=len(stored), offset=0,
                                          page_identities=await page_printings(connection, chosen))
            by_key = {row["key"]: dict(row) for row in await connection.fetch(scoped_query(query), *params)}
    except asyncio.CancelledError:
        raise
    except (asyncpg.InterfaceError, asyncpg.PostgresConnectionError, TimeoutError, OSError):
        raise                                   # the route's retry handles a broken connection
    except Exception as exc:
        log.warning("CATALOGUE_SHOWN_VALUE_ROWS_FAILED type=%s", type(exc).__name__)
        return None
    rows = []
    for position, row in enumerate(chosen):
        found = by_key.get(row["key"])
        if found is not None:
            found["ordinal"] = offset + position + 1
            rows.append(found)
    return rows, stored


# Every printing that can link to one of these catalogue cards (catalogue_browser ``links``: a
# mapping, or the card whose variant is the printing's id). A superset is safe: an extra printing
# only adds rows the page's keys filter out, and each printing's own links are read in full.
LINKED_PRINTINGS_SQL = """select m.source_provider as provider,m.system_code,m.provider_language as language,m.provider_id
 from tcg.provider_catalogue_mappings m where m.catalogue_id=any($1::uuid[])
union
select r.provider,r.system_code,r.language,r.provider_id
 from tcg.catalogue_products p join tcg.reference_cards r on r.provider_id=p.variant
 where p.id=any($1::uuid[]) and p.product_type='CARD'"""


async def page_printings(connection, rows) -> list[dict]:
    """The printings a bounded read of these rows needs (catalogue_browser.page_identity_filter)."""
    columns = ("provider", "system_code", "language", "provider_id")
    printings = {tuple(row[c] for c in columns) for row in rows if row["source_kind"] == "REFERENCE"}
    catalogue = [str(row["catalogue_id"]) for row in rows if row["source_kind"] == "CATALOGUE" and row.get("catalogue_id")]
    if catalogue:
        printings |= {tuple(r[c] for c in columns) for r in await connection.fetch(LINKED_PRINTINGS_SQL, catalogue)}
    return [dict(zip(columns, printing)) for printing in sorted(printings)]


def note_drift(stored: dict, rows, *, now=None) -> dict:
    """How many shown rows now show a different figure from the one that placed them. Log only."""
    differ = sum(1 for row in rows if row.get("key") in stored
                 and shown_figure(row, now=now)[0] != stored[row["key"]])
    counts = {"rows": len(rows), "differ": differ}
    if differ:
        log.warning("CATALOGUE_SHOWN_VALUE_DRIFT rows=%s differ=%s", counts["rows"], differ)
    return counts


# --- Filling the table ------------------------------------------------------------------------

POPULATION_SQL_TAIL = """
select e.key,e.catalogue_id,e.product_type,coalesce(e.system_code,'') as system_code,e.language,e.set_id,
       coalesce(e.provider,'') as provider,coalesce(e.provider_id,'') as provider_id,e.source_kind,
       lower(coalesce(e.name,'')) as sort_name
from entry_identities e
where e.product_type in ('CARD','SEALED') and coalesce(e.system_code,'')<>all($2::text[])
order by e.key"""

UPSERT_SQL = """insert into tcg.catalogue_shown_prices(key,system_code,language,set_id,product_type,provider,
  provider_id,catalogue_id,source_kind,sort_name,shown_value_minor,shown_source,sweep_id,computed_at,expires_at)
select x.key,x.system_code,x.language,x.set_id,x.product_type,x.provider,x.provider_id,x.catalogue_id,
  x.source_kind,x.sort_name,x.shown_value_minor,x.shown_source,$2::uuid,$3,$4
from jsonb_to_recordset($1::jsonb) as x(key text,system_code text,language text,set_id text,product_type text,
  provider text,provider_id text,catalogue_id uuid,source_kind text,sort_name text,shown_value_minor bigint,
  shown_source text)
on conflict(key) do update set system_code=excluded.system_code,language=excluded.language,
  set_id=excluded.set_id,product_type=excluded.product_type,provider=excluded.provider,
  provider_id=excluded.provider_id,catalogue_id=excluded.catalogue_id,source_kind=excluded.source_kind,
  sort_name=excluded.sort_name,shown_value_minor=excluded.shown_value_minor,
  shown_source=excluded.shown_source,sweep_id=excluded.sweep_id,computed_at=excluded.computed_at,
  expires_at=excluded.expires_at"""
# The same upsert with each row's picture state (browse_pictures.py; migration 20261220200000).
UPSERT_PICTURES_SQL = (UPSERT_SQL
    .replace("shown_source,sweep_id,computed_at,expires_at)", "shown_source,sweep_id,computed_at,expires_at,picture_rank)")
    .replace("x.shown_source,$2::uuid,$3,$4", "x.shown_source,$2::uuid,$3,$4,coalesce(x.picture_rank,1)")
    .replace("shown_value_minor bigint,\n  shown_source text)", "shown_value_minor bigint,\n  shown_source text,picture_rank smallint)")
    .replace("expires_at=excluded.expires_at", "expires_at=excluded.expires_at,picture_rank=excluded.picture_rank"))
CLEAR_SQL = "delete from tcg.catalogue_shown_prices where sweep_id<>$1::uuid"
RUN_SQL = """insert into tcg.catalogue_shown_price_runs(id,sweep_id,actor_user_id,started_at,status,report)
 values($1::uuid,$2::uuid,$3,$4,$5,$6::jsonb)"""
LATEST_SQL = """select sweep_id,started_at,finished_at,status,report from tcg.catalogue_shown_price_runs
 order by started_at desc limit 1"""
TABLE_SQL = "select to_regclass('tcg.catalogue_shown_prices') is not null and to_regclass('tcg.catalogue_shown_price_runs') is not null"


def _report(value) -> dict:
    return json.loads(value) if isinstance(value, str) else dict(value or {})


# The price feeds whose finished runs make a new sweep due: every receipt of a job that can change
# a figure a browse row of this table shows. Each is read on its own (a missing table or column
# only drops that feed) and the latest finish wins.
PRICES_DONE_SQLS = (
    # Daily and hourly guide, value, model and exact-link jobs (catalogue_maintenance.daily_pass).
    ("JOBS", """select max(finished_at) from tcg.catalogue_job_runs
 where status in ('COMPLETE','INCOMPLETE') and job in ('REFERENCE_PRICES','SEALED_REFERENCE_PRICES',
 'CARDMARKET_VALUES','CATALOGUE_VALUES','DROP_RATE_DAILY_MODEL','ONE_PIECE_OFFICIAL_BASE_GUIDES',
 'CARDTRADER_EXPANSION_GUIDES','POKEWALLET_PRICES','POKEWALLET_DBS_PRICES','POKEWALLET_POKEMON_PRICES')"""),
    # Drop Rate estimates (drop_rate_estimates.recompute).
    ("ESTIMATES", """select max(finished_at) from tcg.drop_rate_estimate_runs
 where status in ('COMPLETE','PARTIAL')"""),
    # UK eBay asking prices (reference_asking_schedule): only runs that asked eBay anything.
    ("ASKING", """select max(finished_at) from tcg.reference_asking_runs
 where status in ('COMPLETE','INCOMPLETE') and requests>0"""),
)
PRICES_DONE_SQL = PRICES_DONE_SQLS[0][1]   # kept for callers of the previous name


def _new(now) -> dict:
    return {"sweep_id": uuid4(), "cursor": "", "sweep_started_at": now, "done": 0}


def _when(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            return _when(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def plan(latest, now, prices_at=None) -> dict | None:
    """What this pass does: continue an unfinished sweep, start a new one, or nothing.

    Driven only by the stored receipts, so a restart changes nothing: the first pass after a boot
    starts a sweep when the last one began more than ``refresh_every()`` ago. Otherwise a new sweep
    starts as soon as a price feed has finished since the last sweep began (at most once per
    ``min_gap()``), or when the estimate display switch differs from the one the last sweep used.
    A failed pass is resumed from its cursor after ``RETRY_AFTER``.
    """
    if latest is None:
        return _new(now)
    report = _report(latest["report"])
    if report.get("failure") and latest["started_at"] > now - RETRY_AFTER:
        return None
    if not report.get("sweep_complete") and report.get("cursor") is not None:
        return {"sweep_id": UUID(str(latest["sweep_id"])), "cursor": report["cursor"],
                "sweep_started_at": report.get("sweep_started_at") or latest["started_at"],
                "done": int(report.get("rows_done") or 0)}
    began = min(_when(report.get("sweep_started_at")) or latest["started_at"], latest["started_at"])
    if began <= now - refresh_every():
        return _new(now)
    if prices_at is not None and prices_at > began and latest["started_at"] <= now - min_gap():
        return _new(now)
    if "estimates_display" in report and report["estimates_display"] is not _estimates_display():
        return _new(now)
    if _picture_first() and "picture_rank" not in report:
        # The switch was turned on after this sweep: store every row's picture state once.
        return _new(now)
    return None


def why_not(latest, now, prices_at=None) -> str:
    """A short reason for the log when ``plan`` returns None."""
    if latest is None:
        return "NONE"
    report = _report(latest["report"])
    if report.get("failure") and latest["started_at"] > now - RETRY_AFTER:
        return "FAILED_RECENTLY"
    if prices_at is not None and latest["started_at"] > now - min_gap():
        return "MIN_GAP"
    return "CURRENT"


def stale(latest_complete_finished, now) -> bool:
    """The stored order is no longer used (or will not be within the hour): older than its life."""
    return latest_complete_finished is None or latest_complete_finished <= now - LIFE + timedelta(hours=1)


def _shown_row(identity, row, now, *, pictures=False) -> dict:
    value, code = shown_figure(row, now=now) if row is not None else (None, None)
    shown_row = {**{k: identity[k] for k in ("key", "system_code", "language", "set_id", "product_type",
                                             "provider", "provider_id", "source_kind", "sort_name")},
                 "catalogue_id": str(identity["catalogue_id"]) if identity.get("catalogue_id") else None,
                 "shown_value_minor": value, "shown_source": code}
    if pictures:
        # Whether the row the browser shows has a picture (browse_pictures.row_rank); unread: unknown.
        from .browse_pictures import UNKNOWN, row_rank
        shown_row["picture_rank"] = row_rank(row) if row is not None else UNKNOWN
    return shown_row


async def compute_batch(connection, identities, *, now, pictures=False) -> list[dict]:
    """Read and decorate one batch exactly as a browse page does, and keep each row's shown figure."""
    from .catalogue_browser import decorate_rows, product_query
    from .regional_catalogue_prices import attach_cached_regional_prices
    keys = [identity["key"] for identity in identities]
    query, params = product_query(owner_id=NOBODY, category="TCG", sort="name", keys=keys, limit=len(keys),
                                  offset=0, page_identities=await page_printings(connection, identities))
    rows = [dict(row) for row in await connection.fetch(scoped_query(query), *params)]
    rows = await decorate_rows(connection, rows, page_limit=len(rows))
    rows = attach_cached_regional_prices([dict(row) for row in rows])
    by_key = {row["key"]: row for row in rows}
    # A row the browser no longer lists is stored as unpriced; the next sweep removes it.
    return [_shown_row(identity, by_key.get(identity["key"]), now, pictures=pictures) for identity in identities]


async def _prices_at(connection):
    """The latest finish of any price feed, or None. A feed that cannot be read is skipped."""
    latest = None
    for name, sql in PRICES_DONE_SQLS:
        try:
            async with connection.transaction():   # a missing table must not poison the others
                value = _when(await connection.fetchval(sql))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("CATALOGUE_SHOWN_PRICES_FEED_UNREADABLE feed=%s type=%s", name, type(exc).__name__)
            continue
        if value is not None and (latest is None or value > latest):
            latest = value
    return latest


async def _state(pool, actor, request):
    """(migrated, latest receipt, latest price-feed finish, last complete sweep's finish). Cheap."""
    from .access_control import require_platform_admin
    from .db import user_connection
    async with user_connection(pool, actor, request, readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        if not await connection.fetchval(TABLE_SQL):
            return False, None, None, None, False
        latest = await connection.fetchrow(LATEST_SQL)
        complete = await connection.fetchrow(READY_SQL)
        prices_at = await _prices_at(connection)
        # Picture state is stored only with the switch on and migration 20261220200000 applied.
        pictures = _picture_first() and bool(await connection.fetchval(PICTURE_COLUMN_SQL))
    return True, latest, prices_at, (complete["finished_at"] if complete else None), pictures


async def _population(pool, actor, request):
    """Every browse row of the library: read only when a pass is due (one large read)."""
    from .access_control import require_platform_admin
    from .catalogue_browser import SOURCE_CTE
    from .db import user_connection
    async with user_connection(pool, actor, request, readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        # The whole library once per pass: hash joins, as catalogue_r2_live.fetch_current does.
        await connection.execute("set local enable_nestloop=off; set local enable_mergejoin=off; set local jit=off")
        return [dict(r) for r in await connection.fetch(SOURCE_CTE + POPULATION_SQL_TAIL, NOBODY, list(NOT_TCG))]


_last_skip_log: dict[str, datetime] = {}


def _note_skip(reason: str, now: datetime, **fields) -> None:
    """Say why no sweep ran, at most once an hour per reason (the worker checks every 5 minutes)."""
    previous = _last_skip_log.get(reason)
    if previous is not None and now - previous < timedelta(hours=1):
        return
    _last_skip_log[reason] = now
    log.info("CATALOGUE_SHOWN_PRICES_SKIPPED reason=%s %s", reason,
             " ".join(f"{k}={v}" for k, v in sorted(fields.items())))


async def sweep_pass(pool, actor: UUID, *, now: datetime | None = None, batch: int = BATCH,
                     pass_rows: int | None = None, force: bool = False) -> dict | None:
    """One pass of the fill. Off, not due, busy elsewhere, or the migration missing: None. Never raises.

    Single flight: one pass per process (an asyncio lock) and one across processes (a Postgres
    advisory lock, so overlapping deployments never sweep together). A pass that finds either
    held returns at once.
    """
    if not enabled():
        return None
    if _LOCAL.locked():
        _note_skip("BUSY", now or datetime.now(timezone.utc))
        return None
    async with _LOCAL:
        try:
            from .job_database import lock_session
            async with lock_session(pool) as lock:
                if not await lock.fetchval("select pg_try_advisory_lock($1)", LOCK_ID):
                    _note_skip("LOCKED", now or datetime.now(timezone.utc))
                    return None
                try:
                    return await _sweep(pool, actor, now=now, batch=batch, pass_rows=pass_rows, force=force)
                finally:
                    await lock.execute("select pg_advisory_unlock($1)", LOCK_ID)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("CATALOGUE_SHOWN_PRICES_PASS_FAILED type=%s", type(exc).__name__)
            return None


async def _sweep(pool, actor: UUID, *, now, batch, pass_rows, force) -> dict | None:
    from .access_control import require_platform_admin
    from .db import user_connection
    now = now or datetime.now(timezone.utc)
    run_id, started = uuid4(), datetime.now(timezone.utc)
    pass_rows = pass_rows or int(os.getenv("TCG_SQL_VALUE_SORT_PASS_ROWS", PASS_ROWS))
    try:
        migrated, latest, prices_at, complete_at, pictures = await _state(pool, actor, f"catalogue-shown-prices-due:{run_id}")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("CATALOGUE_SHOWN_PRICES_READ_FAILED type=%s", type(exc).__name__)
        return None
    if not migrated:
        log.error("CATALOGUE_SHOWN_PRICES_MIGRATION_MISSING")
        return None
    if stale(complete_at, now):
        # The page falls back to the previous (slower) value order once the stored one is past its life.
        log.error("CATALOGUE_SHOWN_PRICES_STALE last_complete=%s", complete_at.isoformat() if complete_at else None)
    step = plan(latest, now, prices_at)
    if step is None and force:
        step = _new(now)
    if step is None:
        _note_skip(why_not(latest, now, prices_at), now,
                   last_started=latest["started_at"].isoformat() if latest else None,
                   prices_at=prices_at.isoformat() if prices_at else None)
        return None
    try:
        population = await _population(pool, actor, f"catalogue-shown-prices-read:{run_id}")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("CATALOGUE_SHOWN_PRICES_READ_FAILED type=%s", type(exc).__name__)
        return None
    log.info("CATALOGUE_SHOWN_PRICES_STARTED sweep=%s cursor_set=%s rows=%s",
             step["sweep_id"], bool(step["cursor"]), len(population))
    pause = _batch_pause()
    todo = [row for row in population if row["key"] > step["cursor"]]
    this_pass = todo[:pass_rows]
    cursor, written, priced, failure = step["cursor"], 0, 0, None
    sources: dict[str, int] = {}
    for start in range(0, len(this_pass), batch):
        chunk = this_pass[start:start + batch]
        try:
            async with user_connection(pool, actor, f"catalogue-shown-prices:{run_id}:{start}") as connection:
                await require_platform_admin(connection)
                shown = await compute_batch(connection, chunk, now=now, **({"pictures": True} if pictures else {}))
                await connection.execute(UPSERT_PICTURES_SQL if pictures else UPSERT_SQL, json.dumps(shown),
                                         str(step["sweep_id"]), now, now + LIFE)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Earlier batches are committed; the next pass resumes from the last one.
            failure = type(exc).__name__
            log.error("CATALOGUE_SHOWN_PRICES_BATCH_FAILED type=%s", failure)
            break
        cursor, written = chunk[-1]["key"], written + len(chunk)
        for row in shown:
            if row["shown_value_minor"] is not None:
                priced += 1
                sources[row["shown_source"]] = sources.get(row["shown_source"], 0) + 1
        if pause and start + batch < len(this_pass):
            await asyncio.sleep(pause)
    finished = failure is None and len(this_pass) == len(todo)
    if finished:
        try:
            async with user_connection(pool, actor, f"catalogue-shown-prices-clear:{run_id}") as connection:
                await require_platform_admin(connection)
                removed = await connection.execute(CLEAR_SQL, str(step["sweep_id"]))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure, finished = type(exc).__name__, False
            log.error("CATALOGUE_SHOWN_PRICES_CLEAR_FAILED type=%s", failure)
        else:
            log.info("CATALOGUE_SHOWN_PRICES_CLEARED %s", removed)
    status = "COMPLETE" if failure is None else "PARTIAL" if written else "FAILED"
    sweep_started = step["sweep_started_at"]
    report = {"sweep_complete": finished, "cursor": cursor, "rows": len(population),
              "rows_done": step["done"] + written, "written": written, "priced": priced,
              "by_source": sources, "failure": failure, "estimates_display": _estimates_display(),
              **({"picture_rank": pictures} if _picture_first() else {}),
              "systems": sorted({row["system_code"] for row in population}),
              "sweep_started_at": sweep_started.isoformat() if isinstance(sweep_started, datetime) else sweep_started,
              "seconds": round((datetime.now(timezone.utc) - started).total_seconds(), 2)}
    try:
        async with user_connection(pool, actor, f"catalogue-shown-prices-receipt:{run_id}") as connection:
            await require_platform_admin(connection)
            await connection.execute(RUN_SQL, str(run_id), str(step["sweep_id"]), actor, started, status,
                                     json.dumps(report, default=str))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("CATALOGUE_SHOWN_PRICES_RECEIPT_FAILED type=%s", type(exc).__name__)
    log.warning("CATALOGUE_SHOWN_PRICES status=%s written=%s priced=%s complete=%s",
                status, written, priced, finished)
    return {"id": str(run_id), "status": status, "report": report}
