"""Plan 31 engine 2: the wanted list (a demand score per card, refreshed nightly).

Signals, all free and all our own or Shopify's:
  * "Want this card" presses on store card pages (tcg.store_card_wants);
  * card-page views (tcg.store_card_views, recorded by store_boost when a card page loads), and Shopify's
    sessions that landed on the card page;
  * store searches that did not lead to a click (Shopify analytics ``search_queries``), shared out over the
    cards whose name, number and set contain every word searched;
  * store copies of the card that sold in the last 90 days while none is live now ("sold out");
  * price movement: eBay asking history (7-45 days ago against the last week), else this job's own
    nightly price points.

The universe is the card-page batch (card_pages.load_batch): the printings we publish card pages for,
with the one-price rule's UK price and our live stock. Cards we do not hold, with demand and a price of
£1 or more, are the wanted list: ranked by demand × price. Scores are derived data and are overwritten
in place each night (never deleted); readers only see the latest run.

Shown to sellers (``GET /api/v1/wanted``), as a note at scan time (``GET /api/v1/wanted/check``) and on
the store (``GET /api/v1/public/store/wanted``). No seller step depends on it: the scan note is text only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from . import card_pages
from .access_control import require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .store_boost import UNAVAILABLE, boost_enabled, cors_headers

log = logging.getLogger(__name__)

SETTING = "TCG_WANTED_LIST_ENABLED"
# 14 Dec 2026: deploys landed every 10-15 minutes, and a first run 25 minutes after start never came.
# The pass is short (reads, one write, one Shopify entry) and safe to repeat, so it starts 5 minutes in.
LOOP_FIRST_DELAY_SECONDS = 5 * 60
LOOP_SECONDS = 24 * 60 * 60
SIGNAL_DAYS = 30
SOLD_DAYS = 90
MIN_PRICE_MINOR = 100                # the £1 selling minimum
MAX_SEARCH_MATCHES = 30
SCAN_NOTE = "Buyers are looking for this one"

# Weights: one press of "Want this card" is worth five page views; a sold-out copy four.
W_WANT, W_VIEW, W_SEARCH, W_SOLD = 5.0, 1.0, 3.0, 4.0
RISE_FROM_PCT, RISE_MAX = 10.0, 5.0
# 30 Dec 2026: Google showing a card's price page is weaker evidence than a visit (nobody has
# arrived yet), so it counts half a view per showing and can never outweigh two "Want" presses.
GOOGLE_SETTING = "TCG_WANTED_LIST_GOOGLE_ENABLED"
W_GOOGLE, GOOGLE_MAX = 0.5, 10.0


def enabled() -> bool:
    return os.getenv(SETTING, "true").strip().lower() not in {"0", "false", "no", "off"}


def google_enabled() -> bool:
    return os.getenv(GOOGLE_SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


# --- Scoring (pure) ---------------------------------------------------------------

def price_change_pct(now_minor: int | None, then_minor: int | None) -> float | None:
    if not now_minor or not then_minor or then_minor <= 0:
        return None
    return round((now_minor / then_minor - 1) * 100, 2)


def score(*, wants: int = 0, views: int = 0, searches: float = 0.0, sold_out: int = 0,
          change_pct: float | None = None, google: int = 0) -> tuple[float, list[str]]:
    """Demand score and plain-words reasons. Price movement only adds to a card buyers already show up for,
    or one that is rising fast: a rise alone is a signal of demand in the wider market."""
    total, reasons = 0.0, []
    if wants:
        total += W_WANT * wants
        reasons.append(f"{wants} buyer{'s' if wants != 1 else ''} pressed “Want this card”")
    if views:
        total += W_VIEW * views
        reasons.append(f"{views} visit{'s' if views != 1 else ''} to its page with none in stock")
    if searches > 0:
        total += W_SEARCH * searches
        reasons.append("Searched for in our store")
    if sold_out:
        total += W_SOLD * sold_out
        reasons.append(f"Sold out in our store ({sold_out} sold)")
    if google > 0:
        total += min(GOOGLE_MAX, W_GOOGLE * google)
        reasons.append(f"Shown in Google searches {google} time{'s' if google != 1 else ''}")
    if change_pct is not None and change_pct >= RISE_FROM_PCT:
        total += min(RISE_MAX, change_pct / 10)
        reasons.append(f"UK price up {change_pct:.0f}%")
    return round(total, 2), reasons


def rank(demand: float, price_minor: int | None) -> float:
    """Demand × price, softened: a £50 card with the same demand ranks above a £2 one, not 25 times above."""
    if demand <= 0:
        return 0.0
    return round(demand * (1 + math.log1p(max(price_minor or 0, 0) / 100)), 2)


_WORD = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def words(text: Any) -> list[str]:
    return _WORD.findall(str(text or "").casefold())


def card_text(card: Mapping[str, Any]) -> str:
    parts = (card.get("name_en"), card.get("name"), card.get("number"), card.get("set_name_en"), card.get("language"))
    return " " + " ".join(words(" ".join(str(p or "") for p in parts))) + " "


def search_shares(terms: Iterable[Mapping[str, Any]], cards: list[Mapping[str, Any]]) -> tuple[dict[str, float], list[dict]]:
    """Searches that did not lead to a click, shared over the not-in-stock cards matching every word.

    A term matching more than MAX_SEARCH_MATCHES cards goes to the highest-priced ones (a buyer typing "luffy"
    is not asking for every Luffy). Terms matching nothing are returned for the founders' report."""
    # Only priced cards we do not hold can go on the list, so only they share a search.
    texts = [(card, card_text(card)) for card in cards
             if not card.get("stock") and ((card.get("price") or {}).get("market_value_minor") or 0) > 0]
    shares: dict[str, float] = {}
    unmatched: list[dict] = []
    for term in terms:
        missed = max(0.0, float(term.get("searches") or 0) - float(term.get("clicks") or 0))
        tokens = [w for w in words(term.get("term")) if len(w) > 1]
        if not missed or not tokens:
            continue
        matches = [card for card, text in texts if all(f" {t} " in text or (len(t) > 3 and t in text) for t in tokens)]
        if not matches:
            unmatched.append({"term": str(term.get("term")), "missed": missed})
            continue
        matches.sort(key=lambda c: -int(((c.get("price") or {}).get("market_value_minor")) or 0))
        matches = matches[:MAX_SEARCH_MATCHES]
        for card in matches:
            shares[card["key"]] = shares.get(card["key"], 0.0) + missed / len(matches)
    return shares, unmatched


# --- Loading ----------------------------------------------------------------------

CATALOGUE_IDS_SQL = """
select m.system_code, m.provider_language as language, m.provider_id, array_agg(distinct m.catalogue_id) as ids
from tcg.provider_catalogue_mappings m
where m.provider_entity_type = 'CARD_PRINTING' and m.match_status = 'VERIFIED' and m.system_code = any($1::text[])
group by 1, 2, 3
"""

SOLD_SQL = """
select m.system_code, m.provider_language as language, m.provider_id, count(distinct l.inventory_id)::int as sold
from tcg.shopify_inventory_links l
join tcg.inventory_items i on i.id = l.inventory_id
join tcg.provider_catalogue_mappings m on m.catalogue_id = i.catalogue_id
  and m.provider_entity_type = 'CARD_PRINTING' and m.match_status = 'VERIFIED'
where not l.test_mode and l.sold_at > now() - make_interval(days => $1) and m.system_code = any($2::text[])
group by 1, 2, 3
"""

ASKING_MOVE_SQL = """
select system_code, language, provider_id,
       (array_agg(estimate_minor order by observed_at) filter (
            where observed_at between now() - interval '45 days' and now() - interval '7 days'))[1] as then_minor,
       (array_agg(estimate_minor order by observed_at desc) filter (
            where observed_at > now() - interval '7 days'))[1] as now_minor
from tcg.reference_asking_history
where currency = 'GBP' and estimate_minor > 0 and system_code = any($1::text[])
  and observed_at > now() - interval '45 days'
group by 1, 2, 3
"""

SEARCH_QL = ("FROM search_queries SHOW search_queries, search_queries_with_clicks GROUP BY search_query "
             f"SINCE -{SIGNAL_DAYS}d UNTIL today ORDER BY search_queries DESC LIMIT 500")
LANDING_QL = ("FROM sessions SHOW sessions GROUP BY landing_page_path "
              f"SINCE -{SIGNAL_DAYS}d UNTIL today ORDER BY sessions DESC LIMIT 1000")
SHOPIFYQL_QUERY = """
query DropRateWanted($q: String!) {
  shopifyqlQuery(query: $q) { tableData { rows } parseErrors }
}
"""


def _rows(data: Any) -> list[dict]:
    result = (data or {}).get("shopifyqlQuery") or {}
    if result.get("parseErrors"):
        return []
    rows = (result.get("tableData") or {}).get("rows") or []
    return [json.loads(r) if isinstance(r, str) else dict(r) for r in rows]


async def shop_signals(client: Any) -> dict[str, Any]:
    """Store searches and card-page landings from Shopify's analytics (needs read_reports). Never raises."""
    out: dict[str, Any] = {"status": "UNAVAILABLE", "terms": [], "landings": {}, "pages": None}
    if client is None:
        return out
    try:
        async with client.session():
            # The card pages that exist on the store: the list links only to these (13 Dec: new
            # Japanese Pokémon pages are written in nightly batches, so a priced card may have none yet).
            out["pages"] = set(await card_pages.existing_pages(client, card_pages.CARD_TYPE))
    except Exception as exc:  # noqa: BLE001 - without the page list nothing is linked
        log.warning("WANTED_CARD_PAGES_UNREADABLE type=%s", type(exc).__name__)
    try:
        async with client.session():
            searches = _rows(await client.graphql(query=SHOPIFYQL_QUERY, variables={"q": SEARCH_QL}))
            landings = _rows(await client.graphql(query=SHOPIFYQL_QUERY, variables={"q": LANDING_QL}))
    except Exception as exc:  # noqa: BLE001 - the other signals still count
        log.warning("WANTED_SHOPIFYQL_FAILED type=%s", type(exc).__name__)
        return out
    out["status"] = "OK"
    out["terms"] = [{"term": r.get("search_query"), "searches": float(r.get("search_queries") or 0),
                     "clicks": float(r.get("search_queries_with_clicks") or 0)} for r in searches]
    for r in landings:
        path = str(r.get("landing_page_path") or "")
        if path.startswith("/pages/card/"):
            handle = path[len("/pages/card/"):].split("?", 1)[0].strip("/").lower()
            out["landings"][handle] = out["landings"].get(handle, 0) + int(float(r.get("sessions") or 0))
    return out


def page_handle(handles: Iterable[str], pages: set[str] | None) -> str | None:
    """The card's page address, only when that page exists on the store (no page list: no link)."""
    if not pages:
        return None
    return next((h for h in handles if h in pages), None)


def _identity(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (row["system_code"], row["language"], row["provider_id"])


def _count(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


async def google_showings(connection: Any) -> dict[str, int]:
    """{card page handle: times Google showed it}, or {} when switched off, not connected, or the
    function is not there yet. Read inside its own savepoint so a refusal cannot spoil the pass."""
    if not google_enabled():
        return {}
    try:
        async with connection.transaction():
            raw = await connection.fetchval("select tcg_private.search_console_card_impressions($1)", SIGNAL_DAYS)
        data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        return {str(handle): _count(shown) for handle, shown in data.items() if _count(shown)}
    except Exception as exc:  # noqa: BLE001 - the list is built without this signal
        log.warning("WANTED_LIST_GOOGLE_SIGNAL_SKIPPED type=%s", type(exc).__name__)
        return {}


async def build_rows(connection: Any, shop: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    batch = await card_pages.load_batch(connection, now=now)
    cards = batch["cards"]
    systems = sorted({c["system_code"] for c in cards})
    ids = {_identity(r): list(r["ids"]) for r in await connection.fetch(CATALOGUE_IDS_SQL, systems)}
    sold = {_identity(r): int(r["sold"]) for r in await connection.fetch(SOLD_SQL, SOLD_DAYS, systems)}
    asking = {_identity(r): (r["then_minor"], r["now_minor"]) for r in await connection.fetch(ASKING_MOVE_SQL, systems)}
    raw = await connection.fetchval("select tcg_private.store_card_signal_counts($1)", SIGNAL_DAYS)
    counts = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    wants, views = counts.get("wants") or {}, counts.get("views") or {}
    today = now.astimezone(timezone.utc).date()
    raw_past = await connection.fetchval("select tcg_private.card_demand_past_prices($1, $2)",
                                         today - timedelta(days=14), today - timedelta(days=6))
    past = json.loads(raw_past) if isinstance(raw_past, str) else dict(raw_past or {})
    shares, unmatched = search_shares(shop.get("terms") or [], cards)
    shown = await google_showings(connection)
    landings = shop.get("landings") or {}
    pages = shop.get("pages")
    rows = []
    for card in cards:
        identity = _identity(card)
        handle = card_pages.card_handle(card)
        handles = list(dict.fromkeys(h for h in (handle, card.get("handle_legacy")) if h))
        price = card.get("price") or {}
        price_minor = price.get("market_value_minor")
        in_stock = bool(card.get("stock"))
        then_minor, now_minor = asking.get(identity, (None, None))
        change = price_change_pct(now_minor, then_minor)
        if change is None:
            change = price_change_pct(price_minor, past.get(card["key"]))
        card_wants = sum(int(wants.get(h, 0)) for h in handles)
        card_views = 0 if in_stock else max(sum(int(views.get(h, 0)) for h in handles),
                                            sum(int(landings.get(h, 0)) for h in handles))
        sold_out = 0 if in_stock else sold.get(identity, 0)
        card_google = 0 if in_stock else sum(shown.get(h, 0) for h in handles)
        demand, reasons = score(wants=card_wants, views=card_views, searches=shares.get(card["key"], 0.0),
                                sold_out=sold_out, change_pct=change, google=card_google)
        rows.append({
            "card_key": card["key"], "system_code": card["system_code"], "language": card["language"],
            "provider_id": card["provider_id"], "card_handle": page_handle(handles, pages),
            "name": card.get("name_en") or card.get("name") or card["provider_id"], "card_number": card.get("number"),
            "set_name": card.get("set_name_en"), "catalogue_ids": [str(i) for i in ids.get(identity, [])],
            "price_minor": price_minor, "price_label": price.get("label"), "in_stock": in_stock,
            "wants": card_wants, "views": card_views, "searches": round(shares.get(card["key"], 0.0), 2),
            "sold_out": sold_out, "price_change_pct": change, "demand_score": demand,
            "rank_score": rank(demand, price_minor), "reasons": reasons})
    return {"rows": rows, "unmatched_searches": unmatched}


def summary(rows: list[Mapping[str, Any]], shop: Mapping[str, Any], unmatched: list[dict]) -> dict[str, Any]:
    wanted = [r for r in rows if not r["in_stock"] and r["demand_score"] > 0 and (r["price_minor"] or 0) >= MIN_PRICE_MINOR]
    wanted.sort(key=lambda r: (-r["rank_score"], r["card_key"]))
    return {"cards": len(rows), "wanted": len(wanted), "shopify_analytics": shop.get("status"),
            "signals": {"wants": sum(r["wants"] for r in rows), "views": sum(r["views"] for r in rows),
                        "search_cards": sum(1 for r in rows if r["searches"]),
                        "sold_out_cards": sum(1 for r in rows if r["sold_out"]),
                        "rising_cards": sum(1 for r in rows if (r["price_change_pct"] or 0) >= RISE_FROM_PCT)},
            "unmatched_searches": unmatched[:20],
            "top": [{"name": r["name"], "number": r["card_number"], "language": r["language"],
                     "price_minor": r["price_minor"], "demand_score": r["demand_score"], "reasons": r["reasons"]}
                    for r in wanted[:15]]}


async def run_pass(pool: Any, client: Any, actor_user_id: UUID, *, apply: bool,
                   now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    shop = await shop_signals(client)
    async with user_connection(pool, actor_user_id, f"wanted-list:{uuid4()}", readonly_snapshot=True) as connection:
        built = await build_rows(connection, shop, now=now)
    rows = built["rows"]
    result = {"mode": "APPLY" if apply else "DRY_RUN", **summary(rows, shop, built["unmatched_searches"])}
    if apply and rows:
        async with user_connection(pool, actor_user_id, f"wanted-list-write:{uuid4()}") as connection:
            result["written"] = await connection.fetchval(
                "select tcg_private.store_card_demand($1::jsonb, $2)", json.dumps(rows, default=str), now)
        result["store_list"] = await write_store_list(client, rows, now=now)
    log.info("WANTED_LIST_PASS mode=%s cards=%s wanted=%s analytics=%s", result["mode"], result["cards"],
             result["wanted"], result["shopify_analytics"])
    return result


# --- The store's "Cards we want" section ------------------------------------------------
# The theme renders the list server-side (owner limit, 13 Dec: links and prices are never injected by script)
# from one metaobject entry, type wanted_list, handle "current", written after each nightly pass.

WANTED_TYPE = "wanted_list"
WANTED_HANDLE = "current"
STORE_LIST_SIZE = 24


def store_list(rows: list[Mapping[str, Any]], *, now: datetime) -> dict[str, str]:
    """The fields of the store's list: names, numbers, sets, languages, UK prices and card-page links only."""
    wanted = [r for r in rows if not r["in_stock"] and r["demand_score"] > 0 and (r["price_minor"] or 0) >= MIN_PRICE_MINOR]
    wanted.sort(key=lambda r: (-r["rank_score"], r["card_key"]))
    cards = [{"name": r["name"], "number": r.get("card_number") or "", "set": r.get("set_name") or "",
              "language": r["language"], "price": f"£{int(r['price_minor']) / 100:,.2f}",
              "url": f"/pages/card/{r['card_handle']}" if r.get("card_handle") else ""}
             for r in wanted[:STORE_LIST_SIZE]]
    body = json.dumps(cards, ensure_ascii=False, sort_keys=True)
    day = now.astimezone(timezone.utc)
    updated = f"{day.day} {day:%B %Y}"
    digest = hashlib.sha256(f"{updated}|{body}".encode("utf-8")).hexdigest()[:32]
    return {"cards": body, "updated_on": updated, "data_digest": digest}


async def write_store_list(client: Any, rows: list[Mapping[str, Any]], *, now: datetime) -> str:
    """Write the store's list; quiet until the wanted_list type exists. Never raises."""
    if client is None:
        return "NO_SHOPIFY"
    try:
        async with client.session():
            data = await client.graphql(query=card_pages.DEFINITIONS_QUERY)
            types = {n.get("type") for n in ((data.get("metaobjectDefinitions") or {}).get("nodes") or [])
                     if isinstance(n, dict)}
            if WANTED_TYPE not in types:
                return "TYPE_MISSING"
            _, wrote = await card_pages.upsert(client, WANTED_TYPE, WANTED_HANDLE, store_list(rows, now=now))
    except Exception as exc:  # noqa: BLE001 - the app's list is already written; the store's waits a night
        log.warning("WANTED_STORE_LIST_FAILED type=%s", type(exc).__name__)
        return "FAILED"
    return "WRITTEN" if wrote else "UNCHANGED"


def _shopify_client(settings: Any) -> Any:
    try:
        from .shopify_one_off_jobs import shopify_client_for
        return shopify_client_for(settings)
    except Exception as exc:  # noqa: BLE001 - our own signals still count without Shopify
        log.warning("WANTED_SHOPIFY_CLIENT_UNAVAILABLE type=%s", type(exc).__name__)
        return None


async def run_loop(pool: Any, settings: Any, actor_user_id: str) -> None:
    """5 minutes after each start, then every 24 hours."""
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        if enabled():
            try:
                await run_pass(pool, _shopify_client(settings), UUID(str(actor_user_id)), apply=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - background loop must keep running
                log.error("WANTED_LIST_PASS_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(LOOP_SECONDS)


# --- Routes -----------------------------------------------------------------------

router = APIRouter(tags=["wanted"])
founder_router = APIRouter(prefix="/api/v1/founder/wanted", tags=["wanted"],
                           dependencies=[Depends(require_platform_admin_request)])

_DB_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError)


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def scan_note(found: Mapping[str, Any] | None) -> dict[str, Any]:
    if not found:
        return {"wanted": False}
    price = found.get("price_minor")
    return {"wanted": True, "note": SCAN_NOTE, "price_minor": price, "price_label": found.get("price_label"),
            "reasons": found.get("reasons") or []}


@router.get("/api/v1/wanted")
async def wanted_for_sellers(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                             limit: Annotated[int, Query(ge=1, le=200)] = 50,
                             offset: Annotated[int, Query(ge=0, le=10000)] = 0) -> dict[str, Any]:
    try:
        async with user_connection(request.app.state.db_pool, user.user_id, f"wanted-read:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            raw = await connection.fetchval("select tcg_private.wanted_cards($1, $2)", limit, offset)
    except _DB_ERRORS as exc:
        log.warning("WANTED_READ_FAILED type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None
    return _json(raw) or {"refreshed_at": None, "total": 0, "cards": []}


@router.get("/api/v1/wanted/check")
async def wanted_check(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                       catalogue_id: UUID | None = None,
                       system_code: Annotated[str | None, Query(max_length=60)] = None,
                       language: Annotated[str | None, Query(max_length=40)] = None,
                       provider_id: Annotated[str | None, Query(max_length=80)] = None) -> dict[str, Any]:
    """The scan-time note, for a catalogue card or for the exact library printing a scan names
    (reference_selection). Never an error the scanner must handle: anything wrong answers "not wanted"."""
    printing = (system_code, language, provider_id)
    if catalogue_id is None and not all(printing):
        return {"wanted": False}
    try:
        async with user_connection(request.app.state.db_pool, user.user_id, f"wanted-check:{uuid4()}",
                                   readonly_snapshot=True) as connection:
            raw = None
            if catalogue_id is not None:
                raw = await connection.fetchval("select tcg_private.wanted_for_catalogue($1)", catalogue_id)
            if raw is None and all(printing):
                raw = await connection.fetchval("select tcg_private.wanted_for_printing($1, $2, $3)", *printing)
    except _DB_ERRORS as exc:
        log.warning("WANTED_CHECK_FAILED type=%s", type(exc).__name__)
        return {"wanted": False}
    return scan_note(_json(raw))


PUBLIC_FIELDS = ("handle", "name", "number", "set_name", "language", "price_minor")


@router.api_route("/api/v1/public/store/wanted", methods=["OPTIONS"], include_in_schema=False)
async def public_wanted_preflight(request: Request) -> Response:
    return Response(status_code=204, headers=cors_headers(request))


@router.get("/api/v1/public/store/wanted")
async def public_wanted(request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 30) -> JSONResponse:
    """The store's "Cards we want": names, numbers, sets and UK prices only (no counts, no scores)."""
    headers = cors_headers(request)
    if not boost_enabled():
        return JSONResponse({"detail": "Switched off"}, status_code=404, headers=headers)
    try:
        async with request.app.state.db_pool.acquire() as connection:
            raw = await connection.fetchval("select tcg_private.wanted_cards($1, 0)", limit)
    except _DB_ERRORS as exc:
        log.warning("WANTED_PUBLIC_FAILED type=%s", type(exc).__name__)
        return JSONResponse({"detail": UNAVAILABLE}, status_code=503, headers=headers)
    data = _json(raw) or {}
    cards = [{key: card.get(key) for key in PUBLIC_FIELDS} for card in data.get("cards") or []]
    return JSONResponse({"refreshed_at": data.get("refreshed_at"), "cards": cards},
                        headers={**headers, "Cache-Control": "public, max-age=900"})


class RefreshRequest(BaseModel):
    apply: bool = False


@founder_router.post("/refresh")
async def founder_refresh(payload: RefreshRequest, request: Request,
                          user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict[str, Any]:
    """Run the nightly pass now: a dry run shows the top of the list; apply writes the scores."""
    client = _shopify_client(request.app.state.settings)
    return await run_pass(request.app.state.db_pool, client, user.user_id, apply=payload.apply)


# --- The public "Cards we want" page (server-rendered, so search engines read it as it is) ---------

PAGE_LIMIT = 60


def _esc(value: Any) -> str:
    from html import escape
    return escape(str(value or ""), quote=True)


def wanted_page_html(data: Mapping[str, Any]) -> str:
    rows = []
    for card in data.get("cards") or []:
        label = " · ".join(_esc(part) for part in (card.get("name"), card.get("number"), card.get("language")) if part)
        name = (f'<a href="https://droprate.co.uk/pages/card/{_esc(card["handle"])}">{label}</a>'
                if card.get("handle") else label)
        price = f'£{int(card["price_minor"]) / 100:,.2f}' if card.get("price_minor") else ""
        rows.append(f'<li><span class="wanted-name">{name}</span><span class="wanted-set">{_esc(card.get("set_name"))}'
                    f'</span><span class="wanted-price">{price}</span></li>')
    refreshed = data.get("refreshed_at")
    when = ""
    if refreshed:
        try:
            when = datetime.fromisoformat(str(refreshed)).strftime("%d %B %Y")
        except ValueError:
            when = ""
    body = ("<ol class=\"wanted-list\">" + "".join(rows) + "</ol>") if rows else (
        "<p>No cards on the list right now. Check back tomorrow: it is updated every night.</p>")
    return f"""<!doctype html>
<html lang="en-GB">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cards we want | Drop Rate</title>
<meta name="description" content="Trading cards UK buyers are looking for that Drop Rate does not have in stock, with today's UK price. Got one? Scan it in the Drop Rate app and sell it.">
<link rel="canonical" href="https://app.droprate.co.uk/wanted">
<link rel="stylesheet" href="/assets/wanted-page.css">
</head>
<body>
<main class="wanted-page">
<p class="wanted-kicker"><a href="https://droprate.co.uk/">Drop Rate</a></p>
<h1>Cards we want</h1>
<p>Buyers are looking for these cards and we don't have them in stock. The price shown is the card's current UK price.</p>
<p>Got one? Scan it into your collection in the Drop Rate app, then choose it in your collection and press Sell. It goes on sale in our shop, and you keep track of it in the app.</p>
{body}
<p class="wanted-updated">{"Updated " + _esc(when) + ". " if when else ""}Updated every night from what shoppers ask for, search for and buy in our shop, and from UK price movement.</p>
</main>
</body>
</html>"""


@router.get("/wanted", include_in_schema=False)
async def public_wanted_page(request: Request):
    from .asset_versions import VersionedHTMLResponse
    if not boost_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    try:
        async with request.app.state.db_pool.acquire() as connection:
            raw = await connection.fetchval("select tcg_private.wanted_cards($1, 0)", PAGE_LIMIT)
    except _DB_ERRORS as exc:
        log.warning("WANTED_PAGE_FAILED type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None
    return VersionedHTMLResponse(wanted_page_html(_json(raw) or {}))
