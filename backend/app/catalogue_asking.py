"""UK eBay asking prices for football cards held in stock (15 Dec 2026).

Behind TWO settings, both default off: TCG_ASKING_NO_CARDMARKET_FEED_ENABLED (the claim's feed)
and TCG_ASKING_SPORTS_CARDS_ENABLED (this collector). Football only: the sport must be football
and allowed by TCG_ALLOWED_SPORTS.

Sports cards have no tcg.reference_cards row: their identity is the catalogue profile
(tcg.catalogue_product_profiles.attributes->'sports_card'). ``no_cardmarket_asking.sports_card_query``
builds the eBay query and refuses an identity too thin to name one card. This module:

1. chooses held football cards (tcg.inventory_items, APPROVED or DRAFT) with no current price and
   not asked about in the last three days; they take the FIRST slots of the NO_CARDMARKET claim,
   ahead of the Naruto rotation, inside the same daily cap and per-claim share (``ebay_budget``);
2. asks eBay UK (Browse search, then at most six getItem details per card, each call reserved on
   the shared ledger tcg.reference_asking_runs BEFORE it is made, so the database's daily ceiling
   covers it);
3. matches strictly (``match_sports_listing``): player, card number, maker, set, season and the
   parallel and print run must all agree. A base card never takes a parallel's price or the other
   way round; a numbered card needs its own print run. Graded copies, lots, bundles, reprints,
   stickers and digital cards are refused. Raw Near Mint/Mint only, as for trading cards;
4. computes the SAME outlier-proof asking estimate as trading cards
   (``reference_asking_estimator.aggregate_comparables``): three distinct sellers or no price;
5. stores history and the current price in tcg.catalogue_asking_history / catalogue_asking_prices
   (migration 20261214230000, applied) in one transaction, with its evidence.

Displayed through ``inventory_reference_values.add_catalogue_asking_values`` with the same
"asking, not sold" label and wording trading-card asking values use. Never writes inventory rows,
Store Prices, Shopify, ownership or sold observations.
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from uuid import UUID, uuid4

from .access_control import require_platform_admin
from .allowed_sports import sport_allowed
from .database_capacity import check_database_capacity
from .ebay_official_client import EbayApiError
from .no_cardmarket_asking import feed_enabled, sports_card_query
from .reference_asking_estimator import (
    METHOD_VERSION, SOURCE, TTL, _MULTI_RE, _aspects, _condition_matches, _names_in_title, _number_parts,
    _phrase, _text, _title_number, aggregate_comparables, graded_trigger, listing_terms,
)

log = logging.getLogger(__name__)

SETTING = "asking_sports_cards_enabled"
JOB = "CATALOGUE_ASKING_V1"
SYSTEM = "SPORTS_CARDS"
SEARCH_LIMIT = 100
MAX_DETAILS_PER_CARD = 6
CALLS_PER_CARD = 1 + MAX_DETAILS_PER_CARD
ATTEMPT_MEMORY = timedelta(days=3)
MAX_TARGETS = 25
CONTEXT = "CONFIGURED_SHOP_POSTCODE_BENCHMARK"


def enabled(settings) -> bool:
    """Both switches on (each must be a real True)."""
    return feed_enabled(settings) and getattr(settings, SETTING, False) is True


# --- identity ---------------------------------------------------------------------------------------

def _clean(value: object) -> str:
    return " ".join(str(value).split()) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def card_identity(attributes: Mapping[str, Any] | str | None) -> tuple[dict | None, str | None]:
    """The football card a held catalogue row names, with its eBay query, or ``(None, refusal)``."""
    if isinstance(attributes, str):
        try:
            attributes = json.loads(attributes)
        except ValueError:
            return None, "INVALID_PROFILE"
    query, reason = sports_card_query(attributes)
    if reason:
        return None, reason
    card = attributes["sports_card"]
    sport = " ".join(str(card.get("sport") or "").split()).casefold()
    if sport not in {"football", "soccer", "association football"} or not sport_allowed(card.get("sport")):
        return None, "SPORT_NOT_ALLOWED"
    season = _clean(card.get("season")) or _clean(card.get("release_year"))
    return {"query": query, "subject_name": _clean(card.get("subject_name")),
            "card_number": _clean(card.get("card_number")), "manufacturer": _clean(card.get("manufacturer")),
            "set_name": _clean(card.get("set_name")), "season": season,
            "parallel": _clean(card.get("parallel")), "print_run": card.get("print_run"),
            "team": _clean(card.get("team"))}, None


# --- matching ---------------------------------------------------------------------------------------

# Words that name a parallel, an insert or a hit. A listing may use one only when the card's own
# parallel (or its set or maker name: "Topps Chrome", "Prizm") contains it.
PARALLEL_WORDS = frozenset({
    "gold", "silver", "red", "blue", "green", "orange", "purple", "pink", "black", "white", "yellow",
    "bronze", "aqua", "teal", "emerald", "ruby", "sapphire", "magenta", "platinum", "neon", "rose",
    "copper", "rainbow", "refractor", "refractors", "xfractor", "superfractor", "logofractor",
    "foilfractor", "prizm", "parallel", "foil", "wave", "shimmer", "mojo", "speckle", "holo", "cracked",
    "mosaic", "numbered", "sp", "ssp", "variation", "variant", "auto", "autograph", "autographed",
    "signed", "signature", "patch", "relic", "memorabilia", "insert", "geometric", "lava", "atomic",
    "raywave", "negative", "pulsar", "velocity", "disco", "checkerboard", "camo", "tiger", "zebra",
    "snakeskin", "sepia", "plate", "printing", "fotl", "die", "cut", "sparkle", "glitter", "chrome",
})
# Products that are not the single card itself.
NOT_THE_CARD = re.compile(
    r"\b(?:reprint|reprints|rp|facsimile|sticker|stickers|team\s+set|complete\s+set|base\s+set\s+of|"
    r"job\s*lot|binder|album|starter\s+pack|multipack|blaster|hobby\s+box|sealed\s+box|pack|packs|nft|"
    r"virtual|proxy|custom|art\s+card)\b", re.I)
# "2025/26", "2025-26", "25/26", "2025-2026" in the raw title.
SEASON_TEXT = re.compile(r"(?<!\d)((?:19|20)?\d{2})\s*[/-]\s*((?:19|20)?\d{2})(?!\d)")
# "23/99", "/99", "#/99", "numbered to 99" (a season is removed first; "#12" is a card number).
PRINT_RUN = re.compile(r"(?:(?<![\d/])\d{1,4}\s*/\s*(\d{1,4})(?![\d/])|(?:#\s*/|numbered\s+to\s+|/)\s*(\d{1,4})(?!\d))",
                       re.I)
HASH_NUMBER = re.compile(r"#\s*([A-Za-z]{0,4}-?\d{1,4}[A-Za-z]?)(?![\w/])")


def _season_years(season: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"((?:19|20)\d{2})\s*[/-]\s*(\d{2}|\d{4})", season.strip())
    if match:
        start, end = int(match.group(1)), int(match.group(2))
        end = end if end > 99 else start // 100 * 100 + end
        return (start, end) if end == start + 1 else None
    if re.fullmatch(r"(?:19|20)\d{2}", season.strip()):
        return (int(season), int(season))
    return None


def _season_in_text(raw: str) -> set[tuple[int, int]]:
    """Every season written as two years in the raw title (a print run like 12/99 is not a season)."""
    found = set()
    for first, second in SEASON_TEXT.findall(raw):
        start = int(first) if len(first) == 4 else 2000 + int(first)
        end = int(second) if len(second) == 4 else start // 100 * 100 + int(second)
        if end == start + 1:
            found.add((start, end))
    return found


def _without_seasons(raw: str) -> str:
    def drop(match: re.Match) -> str:
        first, second = match.group(1), match.group(2)
        start = int(first) if len(first) == 4 else 2000 + int(first)
        end = int(second) if len(second) == 4 else start // 100 * 100 + int(second)
        return " " if end == start + 1 else match.group(0)
    return SEASON_TEXT.sub(drop, raw)


def _print_runs(raw: str) -> set[int]:
    runs = set()
    for serial, slash in PRINT_RUN.findall(_without_seasons(raw)):
        value = serial or slash
        if value and int(value) > 0:
            runs.add(int(value))
    return runs


def _words(*values: str) -> set[str]:
    return {word for value in values for word in _text(value).split()}


def _number_proof(raw: str, aspect: str, number: str) -> bool:
    if aspect:
        return _number_parts(aspect) == _number_parts(number)
    if re.search(r"[A-Za-z]", number):
        return _title_number(raw, number)
    return bool(re.search(rf"(?:#\s*|\bno\.?\s*|\bnumber\s*)0*{int(number)}(?![\w/])", raw, re.I))


def match_sports_listing(row: Mapping[str, Any], card: Mapping[str, Any], *, strict: bool = True) -> str | None:
    """Why a listing is not this exact raw football card, or None.

    ``strict=False`` is the search-summary check before a getItem call: it refuses only explicit
    conflicts, because a summary carries no item specifics. A price is only ever made from
    ``strict=True`` matches on full item details.
    """
    raw = str(row.get("title") or "")
    title = _text(raw)
    if not title:
        return "MISSING_TITLE"
    aspects = _aspects(row)
    if graded_trigger(row):
        return "GRADED_OR_SLAB"
    if _MULTI_RE.search(title) or NOT_THE_CARD.search(title):
        return "MULTI_ITEM_OR_NOT_THE_CARD"
    sport = aspects.get("sport")
    if sport and sport not in {"football", "soccer", "association football"}:
        return "SPORT_MISMATCH"
    if not _names_in_title(title, (card["subject_name"],)):
        return "PLAYER_MISMATCH"
    player_aspect = aspects.get("player athlete") or aspects.get("player")
    if player_aspect and not all(word in player_aspect.split() for word in _text(card["subject_name"]).split()):
        return "PLAYER_MISMATCH"
    # Card number: another "#N" in the title, or a different number specific, is another card.
    number, number_aspect = card["card_number"], aspects.get("card number", "")
    for written in HASH_NUMBER.findall(raw):
        if _number_parts(written) != _number_parts(number):
            return "CARD_NUMBER_MISMATCH"
    if number_aspect and _number_parts(number_aspect) != _number_parts(number):
        return "CARD_NUMBER_MISMATCH"
    if strict and not _number_proof(raw, number_aspect, number):
        return "CARD_NUMBER_MISMATCH"
    # Season: another season written anywhere is another year's card.
    expected = _season_years(card["season"])
    if expected is None:
        return "SEASON_UNSUPPORTED"
    written = _season_in_text(raw) | _season_in_text(aspects.get("season", "").replace(" ", "/"))
    if written - {expected}:
        return "SEASON_MISMATCH"
    if strict and not written:
        single = expected[0] == expected[1] and _phrase(title, str(expected[0]))
        if not single:
            return "SEASON_MISMATCH"
    # Maker and set.
    maker_words = _words(card["manufacturer"])
    maker_text = " ".join((title, aspects.get("manufacturer", "")))
    if strict and not _phrase(maker_text, card["manufacturer"]):
        return "MANUFACTURER_MISMATCH"
    set_core = [word for word in _text(_without_seasons(card["set_name"])).split()
                if word not in maker_words and not word.isdigit()]
    if set_core:
        core = " ".join(set_core)
        if aspects.get("set") and not _phrase(aspects["set"], core):
            return "SET_MISMATCH"
        if strict and not (_phrase(title, core) or _phrase(aspects.get("set", ""), core)):
            return "SET_MISMATCH"
    # Parallel and print run: exactly the card's own, nothing more, nothing less.
    parallel = card["parallel"]
    is_base = parallel.casefold() == "base"
    own = set() if is_base else _words(parallel)
    allowed = own | _words(card["set_name"], card["manufacturer"], card["subject_name"], card.get("team") or "")
    signed = "autograph" if aspects.get("autographed") not in (None, "", "no", "n a", "na") else ""
    stated = (_words(raw, aspects.get("parallel variety", ""), aspects.get("parallel", ""),
                     aspects.get("features", ""), signed)
              & PARALLEL_WORDS) - allowed
    if stated:
        return "PARALLEL_MISMATCH"
    if own and not own <= _words(raw, aspects.get("parallel variety", ""), aspects.get("parallel", "")):
        return "PARALLEL_MISMATCH"
    runs = _print_runs(raw) | _print_runs(aspects.get("print run", ""))
    print_run = card.get("print_run")
    if print_run is None and runs:
        return "PRINT_RUN_MISMATCH"
    if print_run is not None and (runs - {print_run} or (strict and print_run not in runs)):
        return "PRINT_RUN_MISMATCH"
    if strict:
        condition_text = " ".join((title, _text(row.get("condition")),
                                   aspects.get("card condition", ""), aspects.get("condition", "")))
        if not _condition_matches(condition_text):
            return "CONDITION_OUTSIDE_NM_MINT"
    return None


def estimate_catalogue_asking_price(card: Mapping[str, Any], rows, *, observed_at: datetime,
                                    now: datetime | None = None) -> dict[str, Any]:
    """The trading-card asking estimate (three sellers, outlier-proof) for one football card."""
    current = now or datetime.now(timezone.utc)
    result: dict[str, Any] = {
        "source": SOURCE, "method_version": METHOD_VERSION, "basis": "ASKING_PRICE_ESTIMATE",
        "status": "INVALID_EVIDENCE_TIME", "price_gbp_minor": None, "estimate_minor": None,
        "estimate_low_minor": None, "estimate_high_minor": None, "currency": "GBP",
        "condition_basis": "RAW_NEAR_MINT_OR_MINT", "includes_shipping": True,
        "observed_at": None, "expires_at": None, "sample_count": 0, "seller_count": 0,
        "confidence": "NONE", "evidence": {}, "comparables": [], "rejection_counts": {},
        "selected_finish": None, "physical_valuation_eligible": False,
        "identity": {key: card.get(key) for key in ("subject_name", "card_number", "manufacturer", "set_name",
                                                    "season", "parallel", "print_run")}}
    if (not isinstance(observed_at, datetime) or observed_at.tzinfo is None or current.tzinfo is None
            or observed_at > current):
        return result
    result.update(observed_at=observed_at.isoformat(), expires_at=(observed_at + TTL).isoformat())
    if current >= observed_at + TTL:
        result["status"] = "STALE_EVIDENCE"
        return result
    finish = "Normal" if card["parallel"].casefold() == "base" else "Parallel"
    rejected: Counter[str] = Counter()
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, Mapping):
            rejected["INVALID_ROW"] += 1
            continue
        reason = match_sports_listing(row, card)
        if reason is None:
            listing, reason = listing_terms(row, current)
        if reason:
            rejected[reason] += 1
            continue
        by_id[listing["item_id"]].append({
            **listing, "finish": finish, "condition": "Near Mint",
            "match_proof": {"system_code": SYSTEM, "query": card["query"], "player": card["subject_name"],
                            "card_number": card["card_number"], "season": card["season"],
                            "parallel": card["parallel"], "print_run": card.get("print_run")}})
    return aggregate_comparables(result, by_id, rejected, observed_at)


def detail_candidates(card, summaries, *, limit=MAX_DETAILS_PER_CARD):
    """Search results worth a getItem call: no explicit conflict, distinct sellers first."""
    distinct, repeated, sellers, seen = [], [], set(), set()
    keys = {}
    for row in summaries:
        item_id = row.get("itemId") if isinstance(row, dict) else None
        if not isinstance(item_id, str) or item_id in seen or match_sports_listing(row, card, strict=False):
            continue
        seen.add(item_id)
        seller = row.get("seller") if isinstance(row.get("seller"), dict) else {}
        name = seller.get("username")
        key = name.strip().casefold() if isinstance(name, str) and name.strip() else item_id
        keys[item_id] = key
        (repeated if key in sellers else distinct).append(item_id)
        sellers.add(key)
    return (distinct + repeated)[:limit], keys


def reachable(card, details, remaining, keys, *, observed, now) -> bool:
    """Same rule as the trading-card collector: stop paying for details once 3 sellers cannot happen."""
    accepted = 0
    if details:
        interim = estimate_catalogue_asking_price(card, details, observed_at=observed, now=now)
        counts = interim.get("finish_bucket_counts") or {}
        if interim.get("status") == "READY" or any(count >= 3 for count in counts.values()):
            return True
        accepted = sum(counts.values()) + interim.get("rejection_counts", {}).get("PRICE_OUTLIER", 0)
    return accepted + len({keys.get(item_id, item_id) for item_id in remaining}) >= 3


# --- selection --------------------------------------------------------------------------------------

STOCK_SQL = """select distinct p.id::text as catalogue_id, pr.attributes
 from tcg.inventory_items i
 join tcg.catalogue_products p on p.id=i.catalogue_id
 join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
 where i.status in ('APPROVED','DRAFT') and pr.system_code='SPORTS_CARDS'
  and i.grading_company is null and coalesce(btrim(i.seal_status),'')=''
 order by 1"""
BUSY_SQL = """select catalogue_id::text from tcg.catalogue_asking_prices where expires_at>now()
union
select jsonb_array_elements_text(report->'catalogue_ids') from tcg.reference_asking_runs
 where started_at>=$1 and report->>'job'=$2 and jsonb_typeof(report->'catalogue_ids')='array'"""


async def held_targets(connection, now, *, timeout=None):
    """``(ready, refused)``: held football cards to ask about, in a fixed order, and refusal counts."""
    rows = await connection.fetch(STOCK_SQL, timeout=timeout)
    busy = {str(row["catalogue_id"])
            for row in await connection.fetch(BUSY_SQL, now - ATTEMPT_MEMORY, JOB, timeout=timeout)}
    ready, refused = [], {}
    for row in rows:
        row = dict(row)
        card, reason = card_identity(row.get("attributes"))
        if reason:
            code = reason.split(":", 1)[0]
            refused[code] = refused.get(code, 0) + 1
        elif row["catalogue_id"] not in busy:
            ready.append({"catalogue_id": row["catalogue_id"], "card": card})
    return ready, refused


# --- storage ----------------------------------------------------------------------------------------

HISTORY_SQL = """insert into tcg.catalogue_asking_history(run_id,actor_user_id,catalogue_id,system_code,
 catalogue_identity,estimate_minor,estimate_high_minor,currency,listing_count,seller_count,observed_at,
 checked_at,expires_at,method_version,evidence)
 values($1,$2,$3,$4,$5::jsonb,$6,$7,'GBP',$8,$9,$10,$11,$12,$13,$14::jsonb) returning snapshot_id"""
CACHE_COLUMNS = ("catalogue_id", "system_code", "snapshot_id", "catalogue_identity", "estimate_minor",
                 "estimate_high_minor", "currency", "listing_count", "seller_count", "observed_at",
                 "checked_at", "expires_at", "method_version", "evidence")
CACHE_SQL = ("insert into tcg.catalogue_asking_prices(" + ",".join(CACHE_COLUMNS) + ") select "
             + ",".join(CACHE_COLUMNS) + " from tcg.catalogue_asking_history where snapshot_id=$1"
             " on conflict (catalogue_id) do update set "
             + ",".join(f"{c}=excluded.{c}" for c in CACHE_COLUMNS if c != "catalogue_id")
             + " returning snapshot_id")


def catalogue_identity_of(card) -> dict:
    return {key: card.get(key) for key in ("query", "subject_name", "card_number", "manufacturer", "set_name",
                                           "season", "parallel", "print_run", "team")}


def compact_evidence(estimate, card, digest) -> dict:
    rows = [{key: row[key] for key in ("item_id", "seller_hash", "price_gbp_minor", "shipping_gbp_minor")}
            | {"title": str(row.get("title", ""))[:80], "listing_evidence": row.get("listing_evidence", {})}
            for row in estimate["comparables"]]
    evidence = {"source": SOURCE, "shipping_basis": "ITEM_PLUS_SHIPPING", "shipping_context": CONTEXT,
                "benchmark_digest": digest, "condition": "Near Mint", "finish": estimate["selected_finish"],
                "confidence": estimate["confidence"], "physical_valuation_eligible": False,
                "observed_at": estimate["observed_at"], "method_version": METHOD_VERSION,
                "catalogue_identity": catalogue_identity_of(card), "comparables": rows,
                "match_proof": estimate["comparables"][0].get("match_proof", {}),
                "estimate_low_minor": estimate["estimate_low_minor"], "estimate_minor": estimate["estimate_minor"],
                "estimate_high_minor": estimate["estimate_high_minor"], "sample_count": estimate["sample_count"],
                "seller_count": estimate["seller_count"], "query": card["query"],
                "basis": "UK eBay asking prices, not sold prices"}
    if len(json.dumps(evidence, ensure_ascii=False).encode()) > 32_000:
        raise ValueError("EVIDENCE_SIZE_LIMIT")
    return evidence


class StopPass(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class Store:
    def __init__(self, connection, actor):
        self.connection, self.actor = connection, actor

    @asynccontextmanager
    async def transaction(self):
        async with self.connection.transaction():
            await self.connection.execute("select set_config('tcg.user_id',$1,true)", str(self.actor))
            await self.connection.execute("select set_config('tcg.request_id',$1,true)",
                                          "catalogue-asking-" + str(uuid4()))
            await require_platform_admin(self.connection)
            yield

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

    async def save(self, run_id, target, estimate, observed, checked, digest):
        card = target["card"]
        evidence = compact_evidence(estimate, card, digest)
        async with self.transaction():
            snapshot = await self.connection.fetchval(
                HISTORY_SQL, run_id, self.actor, UUID(target["catalogue_id"]), SYSTEM,
                json.dumps(catalogue_identity_of(card), ensure_ascii=False), estimate["estimate_minor"],
                estimate["estimate_high_minor"], estimate["sample_count"], estimate["seller_count"],
                observed, checked, observed + TTL, METHOD_VERSION, json.dumps(evidence, ensure_ascii=False))
            cached = await self.connection.fetchval(CACHE_SQL, snapshot)
            if cached != snapshot:
                raise StopPass("CACHE_WRITE_MISMATCH")
        return snapshot

    async def finish(self, run_id, status, report):
        async with self.transaction():
            await self.connection.execute(
                "update tcg.reference_asking_runs set status=$2,finished_at=clock_timestamp(),report=$3::jsonb "
                "where id=$1 and status='RUNNING'", run_id, status, json.dumps(report, default=str))


def _now():
    return datetime.now(timezone.utc)


async def ask_card(store, client, run_id, target, budget, *, clock, details_of, digest, report):
    """One card: search, details while three sellers stay possible, estimate, store if READY."""
    from .reference_asking_backfill import bounded_item_detail
    card = target["card"]
    calls = 0
    await store.reserve(run_id)
    calls += 1
    payload = await client.search_items(query=card["query"], limit=SEARCH_LIMIT, item_location_country="GB",
                                        fixed_price_only=True)
    observed = clock()
    summaries = payload.get("itemSummaries", []) if isinstance(payload, dict) else None
    if not isinstance(summaries, list) or len(summaries) > SEARCH_LIMIT:
        raise StopPass("INVALID_BROWSE_SUMMARIES")
    selected, keys = detail_candidates(card, summaries)
    details = []
    for position, item_id in enumerate(selected):
        if calls >= budget:
            break
        if not reachable(card, details, selected[position:], keys, observed=observed, now=clock()):
            report["detail_calls_avoided_unreachable"] = (report.get("detail_calls_avoided_unreachable", 0)
                                                          + len(selected) - position)
            break
        await store.reserve(run_id)
        calls += 1
        detail = bounded_item_detail(await details_of(client, item_id), item_id)
        if detail is not None:
            details.append(detail)
    estimate = estimate_catalogue_asking_price(card, details, observed_at=observed, now=clock())
    for code, count in estimate["rejection_counts"].items():
        report["rejections"][code] = report["rejections"].get(code, 0) + count
    if estimate["status"] == "READY":
        await store.save(run_id, target, estimate, observed, max(observed, clock()), digest)
        return calls, "PRICED"
    return calls, estimate["status"]


async def _get_item(client, item_id):
    return await client.get_item(item_id)


async def catalogue_asking_pass(pool, actor, client, targets, *, max_calls, postcode, clock=_now,
                                details_of=_get_item, lock_name=None):
    """Ask about ``targets`` (from ``held_targets``) within ``max_calls`` Browse calls. Returns a report.

    Holds the collector's advisory lock (the collector closes other open runs of the same actor).
    An eBay failure stops the pass with a receipt; nothing is stored for the card it was asking about.
    """
    from .reference_asking_backfill import LOCK_NAME, benchmark_digest
    lock_name = lock_name or LOCK_NAME
    targets = list(targets)[:MAX_TARGETS]
    report = {"version": 1, "job": JOB, "status": "RUNNING", "catalogue_ids": [t["catalogue_id"] for t in targets],
              "cards": 0, "requests": 0, "priced": 0, "outcomes": {}, "rejections": {}}
    if not targets or type(max_calls) is not int or max_calls < 1:
        report.update(status="SKIPPED", stop_reason="NOTHING_TO_ASK")
        return report
    digest = benchmark_digest(postcode)
    actor = UUID(str(actor))
    async with pool.acquire() as connection:
        if not await connection.fetchval("select pg_try_advisory_lock(hashtextextended($1,0))", lock_name):
            report.update(status="SKIPPED", stop_reason="ASKING_COLLECTOR_RUNNING")
            return report
        store, run_id, status = Store(connection, actor), uuid4(), "COMPLETE"
        try:
            try:
                await store.open_run(run_id, report)
            except StopPass as exc:
                report.update(status="STOPPED", stop_reason=exc.code)
                return report
            report["run_id"] = str(run_id)
            try:
                for target in targets:
                    remaining = max_calls - report["requests"]
                    if remaining < 1:
                        status, report["stop_reason"] = "INCOMPLETE", "REQUEST_LIMIT"
                        break
                    calls, outcome = await ask_card(store, client, run_id, target, remaining, clock=clock,
                                                    details_of=details_of, digest=digest, report=report)
                    report["requests"] += calls
                    report["cards"] += 1
                    report["priced"] += outcome == "PRICED"
                    report["outcomes"][outcome] = report["outcomes"].get(outcome, 0) + 1
            except EbayApiError as exc:
                status = "STOPPED"
                report.update(stop_reason="EBAY_PROVIDER_ERROR", provider_status=exc.status_code)
            except StopPass as exc:
                status = "STOPPED"
                report["stop_reason"] = exc.code
            except Exception as exc:  # the receipt below must still be written
                status = "FAILED"
                report.update(stop_reason="CATALOGUE_ASKING_FAILED", error_class=type(exc).__name__)
            report["status"] = status
            try:
                await store.finish(run_id, status, report)
            except Exception as exc:
                report["receipt_persistence_error"] = type(exc).__name__
        finally:
            await connection.fetchval("select pg_advisory_unlock(hashtextextended($1,0))", lock_name)
    log.warning("EBAY_CATALOGUE_ASKING %s", json.dumps(report, sort_keys=True, default=str))
    return report


# --- display ----------------------------------------------------------------------------------------

DISPLAY_SQL = """select catalogue_id::text as catalogue_id, estimate_minor, seller_count, observed_at, expires_at,
 evidence->>'finish' as finish
 from tcg.catalogue_asking_prices
 where catalogue_id=any($1::uuid[]) and system_code='SPORTS_CARDS' and expires_at>$2 and seller_count>=3"""
