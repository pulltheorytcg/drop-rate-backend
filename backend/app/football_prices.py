"""Football card prices from matched UK eBay listings (20 Dec 2026).

Owner request (20 Dec 2026): "with football, lets get the prices". The listing sweep
(``football_listing_sweep.py``) stores every live UK fixed-price listing it can tie to one exact
checklist card in ``tcg.football_listing_observations``. Until now nothing read them. This module:

1. **Job** (``TCG_FOOTBALL_PRICES_ENABLED``, default off): once an hour, per exact printing
   (checklist card + parallel + print run; raw only, graded listings never mixed in), applies the
   card asking rule ``reference_asking_estimator.aggregate_comparables`` to the current
   observations: one listing per seller, outliers removed, three or more independent sellers left,
   the spread limits, and evidence no older than the card asking life (``TTL``, three days). A
   parallel is its own printing: never priced from its base card or the other way round. The
   figure is stored in ``tcg.football_listing_prices`` (GBP pence, basis, seller count, observed
   range, computed_at, expires_at, run receipt in ``tcg.football_price_runs``; migration
   ``20261220100000_football_listing_prices.sql``). One run at a time (in-process lock and a
   unique RUNNING receipt). A failed or partial run keeps every previous row; nothing is deleted.
2. **Display** (``TCG_FOOTBALL_PRICES_DISPLAY_ENABLED``, default off): a football catalogue row
   (browse, search, details sheet) shows its own printing's figure through the same
   ``market_value_minor`` field Cardmarket guides and Funko asking prices use, so the screens
   print the bare figure and the value order ranks it (``r2_first_value_sort``). Collection,
   inventory and scan suggestions get a separate display-only object ``football_price`` that the
   screens print as a bare figure (``reference-value-display.js``) and that no total, Market
   Value, prefill or sell path reads. Founder screens name basis, sellers and date.

Never read by: Store Price, Shopify/eBay/Whatnot listings, settlement, payout, stock Market Value,
portfolio totals or sell/quick-sell prefill. Condition: the sweep keeps search summaries only, so a
listing counts when eBay states it ungraded (or new) and its title names no worse condition; the
card rule's positive "Near Mint" wording is not required (documented in
``docs/FOOTBALL_PRICES_20261220.md``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping
from uuid import UUID, uuid4

from decimal import Decimal

from .reference_asking_estimator import TTL, _phrase, _text, aggregate_comparables

log = logging.getLogger(__name__)

COMPUTE_SETTING = "TCG_FOOTBALL_PRICES_ENABLED"
DISPLAY_SETTING = "TCG_FOOTBALL_PRICES_DISPLAY_ENABLED"
_ON = {"1", "true", "yes", "on"}

PROVIDER = "sportscardchecklist"
SYSTEM_CODE = "SPORTS_CARDS"
LANGUAGE = "English"
METHOD_VERSION = "FOOTBALL_EBAY_UK_ASK_V1"
BASIS = "RAW_UK_EBAY_ASKING_DELIVERED"
SOURCE = "DROP_RATE_FOOTBALL_UK_ASKING_V1"      # market_value_source on browse rows (founder audit)
PRICE_KIND = "FOOTBALL_LISTING_PRICE"
USE = "DISPLAY_ONLY_NOT_A_MARKET_PRICE"
MIN_SELLERS = 3                                   # the default and today's rule
# Owner decision (24 Dec 2026): "Let's change that rule then to have pricing for football".
# TCG_FOOTBALL_MIN_SELLERS: 3 (default, the rule until now) or 2. Anything else, or unreadable, is 3.
MIN_SELLERS_SETTING = "TCG_FOOTBALL_MIN_SELLERS"
ALLOWED_MIN_SELLERS = (2, 3)
# Two sellers (docs/FOOTBALL_TWO_SELLERS_NARUTO_20261224.md): the figure is the LOWER of the two
# delivered asks, and only when the two agree: the higher is at most 25% above the lower, or at
# most GBP 1.00 above it (postage noise on a cheap card). Tighter than the 3+ rule (50% / GBP 3).
TWO_SELLER_MAX_RATIO = Decimal("1.25")
TWO_SELLER_ABS_FLOOR_MINOR = 100
METHOD_VERSION_TWO = "FOOTBALL_EBAY_UK_ASK_2S_V1"
WINDOW = TTL                                      # the card asking life: three days
ACCEPTED_CONDITIONS = frozenset({"ungraded", "new"})
# The card rule's words for a copy below Near Mint (``_condition_matches``), plus crease words.
BELOW_MINT = ("played", "lightly played", "moderately played", "heavily played", "damaged", "poor", "good",
              "excellent", "fair", "lp", "mp", "hp", "dmg", "crease", "creased", "creases", "creasing")
_NOT_MINT = re.compile(r"\b(?:not|no|non|below|under|less than)\s+(?:near\s+)?mint\b")
_CARD_ID = re.compile(r"sportscardchecklist:([1-9][0-9]{0,11})")
_SELLER = re.compile(r"[0-9a-f]{64}")
MAX_OBSERVATIONS = 200_000                        # a larger window fails closed (previous prices kept)
BATCH = 500
LOOP_FIRST_DELAY_SECONDS = 1200
LOOP_SECONDS = 3600
EVIDENCE_ITEMS = 40
_LOCAL = asyncio.Lock()


def min_sellers() -> int:
    """The football minimum-seller count in force: 2 or 3 (default 3; anything else is 3)."""
    raw = os.getenv(MIN_SELLERS_SETTING, "").strip()
    return int(raw) if raw in {"2", "3"} else MIN_SELLERS


def two_seller_figure(comparables: list[Mapping[str, Any]]) -> tuple[dict | None, str | None]:
    """Two independent sellers' delivered asks -> ``({price, low, high, ratio}, None)`` or ``(None, reason)``.

    The figure is the lower ask (an honest "you can buy it at this"; a median of two would be an
    average that one high ask drags up). Refused when the asks disagree (``TWO_SELLER_SPREAD``)."""
    prices = sorted(int(row["delivered_gbp_minor"]) for row in comparables)
    if len(prices) != 2 or prices[0] <= 0 or len({row["seller_hash"] for row in comparables}) != 2:
        return None, "INSUFFICIENT_COMPARABLES"
    low, high = prices
    ratio = Decimal(high) / Decimal(low)
    if ratio > TWO_SELLER_MAX_RATIO and high - low > TWO_SELLER_ABS_FLOOR_MINOR:
        return None, "TWO_SELLER_SPREAD"
    return {"price": low, "low": low, "high": high, "ratio": float(ratio)}, None


def compute_enabled() -> bool:
    return os.getenv(COMPUTE_SETTING, "false").strip().lower() in _ON


def display_enabled() -> bool:
    return os.getenv(DISPLAY_SETTING, "false").strip().lower() in _ON


def reference_key(provider_card_id: str) -> str:
    """The catalogue row key of a checklist card (the same key the file-stored catalogue uses)."""
    from .r2_first_catalogue import stable_key
    return stable_key(PROVIDER, SYSTEM_CODE, LANGUAGE, provider_card_id)


# --- the rule (pure) ------------------------------------------------------------------------------

def _aware(value: Any) -> datetime | None:
    return value if isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None else None


def observation_problem(row: Mapping[str, Any], now: datetime) -> str | None:
    """Why one stored observation cannot count, or None."""
    if not isinstance(row, Mapping):
        return "INVALID_OBSERVATION"
    card = row.get("provider_card_id")
    match = _CARD_ID.fullmatch(card) if isinstance(card, str) else None
    checklist = row.get("checklist_id")
    if not match or type(checklist) is not int or str(checklist) != match[1]:
        return "INVALID_OBSERVATION"
    price, shipping = row.get("price_gbp_minor"), row.get("shipping_gbp_minor")
    if type(price) is not int or price <= 0 or type(shipping) is not int or shipping < 0:
        return "INVALID_OBSERVATION"
    if not isinstance(row.get("seller_hash"), str) or not _SELLER.fullmatch(row["seller_hash"]):
        return "INVALID_OBSERVATION"
    if not isinstance(row.get("item_id"), str) or not row["item_id"].strip() or not isinstance(row.get("title"), str):
        return "INVALID_OBSERVATION"
    parallel, run = row.get("parallel"), row.get("print_run")
    if parallel is not None and (not isinstance(parallel, str) or not parallel.strip() or len(parallel) > 200):
        return "INVALID_OBSERVATION"
    if run is not None and (type(run) is not int or run <= 0):
        return "INVALID_OBSERVATION"
    seen = _aware(row.get("observed_at"))
    if seen is None or seen > now:
        return "INVALID_OBSERVATION"
    if row.get("grade_company") is not None or row.get("grade") is not None:
        return "GRADED"
    if seen <= now - WINDOW:
        return "STALE_OBSERVATION"
    condition = row.get("condition")
    if not isinstance(condition, str) or condition.strip().casefold() not in ACCEPTED_CONDITIONS:
        return "CONDITION_NOT_STATED_RAW"
    title = _text(row["title"])
    if _NOT_MINT.search(title) or any(_phrase(title, term) for term in BELOW_MINT):
        return "CONDITION_BELOW_MINT"
    return None


def printing_key(row: Mapping[str, Any]) -> tuple[str, str, int]:
    """(card, parallel, print run): the exact printing. A parallel and its base never share one."""
    return row["provider_card_id"], row.get("parallel") or "", row.get("print_run") or 0


def price_printings(observations: Iterable[Mapping[str, Any]], *, now: datetime,
                    minimum: int = MIN_SELLERS) -> tuple[list[dict], dict]:
    """``(rows to store, report)``. Pure: the same observations and clock give the same rows.

    ``minimum`` 3 is the rule until 24 Dec 2026 exactly; 2 adds the two-seller figure
    (``two_seller_figure``) where the card rule finds exactly two sellers left."""
    if minimum not in ALLOWED_MIN_SELLERS:
        raise ValueError("minimum sellers must be 2 or 3")
    rejected: Counter[str] = Counter()
    groups: dict[tuple, dict[str, dict]] = defaultdict(dict)
    for row in observations:
        reason = observation_problem(row, now)
        if reason:
            rejected[reason] += 1
            continue
        group = groups[printing_key(row)]
        item = row["item_id"].strip()
        held = group.get(item)
        # One listing counts once: the newest sighting of it (its current ask).
        if held is None or row["observed_at"] > held["observed_at"]:
            if held is not None:
                rejected["SAME_LISTING_EARLIER_DAY"] += 1
            group[item] = dict(row)
        else:
            rejected["SAME_LISTING_EARLIER_DAY"] += 1
    own_runs: dict[str, set[int]] = defaultdict(set)
    for card, parallel, run in groups:
        if not parallel:
            own_runs[card].add(run)
    stored, outcomes = [], Counter()
    for key in sorted(groups):
        card, parallel, run = key
        if not parallel and len(own_runs[card]) > 1:
            # The card's own printing seen under two print runs: which one the row is, is unclear.
            outcomes["AMBIGUOUS_OWN_PRINTING"] += 1
            continue
        finish = "Parallel" if parallel else "Normal"
        by_id = {item: [{**row, "item_id": item, "finish": finish,
                         "delivered_gbp_minor": row["price_gbp_minor"] + row["shipping_gbp_minor"]}]
                 for item, row in groups[key].items()}
        newest = max(row["observed_at"] for row in groups[key].values())
        result = aggregate_comparables({}, by_id, Counter(), newest)
        status = result.get("status") or "READY"
        two = None
        if status == "INSUFFICIENT_COMPARABLES" and minimum == 2 and len(result.get("comparables") or ()) == 2:
            two, reason = two_seller_figure(result["comparables"])
            status = "READY" if two else reason
        if status != "READY":
            outcomes[status] += 1
            continue
        kept = result["comparables"]
        seen = [groups[key][row["item_id"]]["observed_at"] for row in kept]
        expires = min(seen) + WINDOW
        if expires <= now or len(kept) < minimum:
            outcomes["STALE_EVIDENCE"] += 1
            continue
        delivered = sorted(row["delivered_gbp_minor"] for row in kept)
        checklist = int(card.split(":", 1)[1])
        if two:
            price, low, high, confidence = two["price"], two["low"], two["high"], "LOW"
            rule, method, dispersion = "football_prices.two_seller_figure", METHOD_VERSION_TWO, two["ratio"]
            outcomes["READY_TWO_SELLERS"] += 1
        else:
            price, low, high = result["price_gbp_minor"], result["estimate_low_minor"], result["estimate_high_minor"]
            confidence, rule, method = result["confidence"], "reference_asking_estimator.aggregate_comparables", METHOD_VERSION
            dispersion = result.get("dispersion_ratio")
        stored.append({
            "provider_card_id": card, "checklist_id": checklist, "reference_key": reference_key(card),
            "parallel": parallel or None, "print_run": run or None,
            "price_gbp_minor": price, "low_minor": low,
            "high_minor": high, "observed_low_minor": delivered[0],
            "observed_high_minor": delivered[-1], "seller_count": len(kept),
            "sellers_before_outliers": max(result["matched_seller_count_before_outliers"], len(kept)),
            "confidence": confidence, "basis": BASIS, "method_version": method,
            "evidence_from": min(seen).isoformat(), "evidence_to": max(seen).isoformat(),
            "evidence": {"rule": rule, "minimum_sellers": minimum,
                         "window_days": WINDOW.days, "dispersion_ratio": dispersion,
                         "rejections": result.get("rejection_counts") or {},
                         "items": [{"item_id": row["item_id"], "delivered_minor": row["delivered_gbp_minor"]}
                                   for row in kept[:EVIDENCE_ITEMS]]},
            "computed_at": now.isoformat(), "expires_at": expires.isoformat()})
        outcomes["READY"] += 1
    report = {"observations_rejected": dict(sorted(rejected.items())),
              "printings_seen": len(groups), "printings_priced": len(stored),
              "cards_priced": len({row["provider_card_id"] for row in stored}),
              "row_printings_priced": sum(1 for row in stored if row["parallel"] is None),
              "minimum_sellers": minimum,
              "two_seller_printings": sum(1 for row in stored if row["seller_count"] == 2),
              "outcomes": dict(sorted(outcomes.items()))}
    return stored, report


def remap_observations(rows: Iterable[Mapping[str, Any]], *, absorbed: Mapping[int, Mapping[str, Any]],
                       hidden: Iterable[tuple[str, str]] = ()) -> tuple[list[dict], dict]:
    """Read-time view of stored observations (20 Dec 2026). Nothing stored is rewritten.

    * A listing of a line hidden as non-UK product does not count (football_line_hides).
    * A listing matched before parallel linking to a checklist card that is now a parallel or a
      duplicate page (football_parallel_links.absorbed_cards) counts for the card and printing it
      now is: the parent card + that parallel and print run (a duplicate page: the surviving card,
      same printing). A listing already naming a parallel on such a card is left out (unclear).
    """
    hidden = set(hidden)
    kept, counts = [], Counter()
    for row in rows:
        if (row.get("season"), row.get("line_slug")) in hidden:
            counts["HIDDEN_LINE"] += 1
            continue
        target = absorbed.get(row.get("checklist_id")) if type(row.get("checklist_id")) is int else None
        if target is None:
            kept.append(dict(row))
            continue
        if target.get("parallel") is not None and row.get("parallel") is not None:
            counts["ABSORBED_PARALLEL_UNCLEAR"] += 1
            continue
        new = dict(row)
        new["checklist_id"] = int(target["checklist_id"])
        new["provider_card_id"] = f"{PROVIDER}:{int(target['checklist_id'])}"
        if target.get("parallel") is not None:
            new["parallel"], new["print_run"] = target["parallel"], target.get("print_run")
        counts["REMAPPED_" + str(target.get("kind") or "LINK")] += 1
        kept.append(new)
    return kept, dict(sorted(counts.items()))


async def _read_time_rules(pool, actor) -> tuple[dict, set]:
    """(absorbed cards, hidden lines) while their switches are on; ({}, set()) otherwise."""
    from . import football_line_hides as hides
    from .football_checklist import PgStageStore, parallel_linking_enabled, publishable_lines
    linking, hiding = parallel_linking_enabled(), hides.enabled()
    if not linking and not hiding:
        return {}, set()
    stage = PgStageStore(pool, actor)
    hidden = set(await stage.hidden_lines()) if hiding else set()
    absorbed: dict = {}
    if linking:
        from .football_parallel_links import absorbed_cards
        state = await stage.seasons_state()
        published = [season for season, known in state.items() if known.get("status") == "PUBLISHED"]
        staged = await stage.staged_lines(published)
        absorbed = await asyncio.to_thread(lambda: absorbed_cards(publishable_lines(staged)))
    return absorbed, hidden


# --- the job --------------------------------------------------------------------------------------

READY_SQL = ("select to_regclass('tcg.football_listing_prices') is not null "
             "and to_regprocedure('tcg.record_football_listing_prices(uuid,jsonb)') is not null")
OBSERVATIONS_SQL = """select provider_card_id,checklist_id,parallel,print_run,grade_company,grade,item_id,seller_hash,
 title,condition,price_gbp_minor,shipping_gbp_minor,observed_at,season,line_slug
 from tcg.football_listing_observations
 where observed_at>$1 and observed_at<=$2 and grade_company is null
 order by provider_card_id,observed_at,item_id limit $3"""
# Two-seller rows need migration 20261224180000_football_two_sellers.sql (seller_count>=2). Until
# it is applied a run with TCG_FOOTBALL_MIN_SELLERS=2 prices with three (reported), so no write fails.
TWO_SELLER_READY_SQL = """select exists(select 1 from pg_catalog.pg_constraint
 where conrelid=to_regclass('tcg.football_listing_prices') and conname='football_listing_prices_seller_count_min2')"""
OPEN_SQL = "select tcg.open_football_price_run($1,$2)"
RECORD_SQL = "select tcg.record_football_listing_prices($1,$2::jsonb)"
FINISH_SQL = "select tcg.finish_football_price_run($1,$2,$3::jsonb)"


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def run_once(pool, actor, *, now: datetime | None = None, batch: int = BATCH) -> dict:
    """One run. Off, busy, or the migration missing: nothing is written. Never raises."""
    if not compute_enabled():
        return {"status": "DISABLED"}
    if _LOCAL.locked():
        return {"status": "BUSY"}
    async with _LOCAL:
        try:
            return await _run(pool, UUID(str(actor)), now=now or _now(), batch=batch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a background job never takes the app down
            log.error("FOOTBALL_PRICES_FAILED type=%s", type(exc).__name__)
            return {"status": "FAILED", "error_class": type(exc).__name__}


async def _run(pool, actor: UUID, *, now: datetime, batch: int) -> dict:
    import asyncpg
    from .access_control import require_platform_admin
    from .db import user_connection
    run_id = uuid4()
    async with user_connection(pool, actor, f"football-prices-open:{run_id}") as connection:
        await require_platform_admin(connection)
        if not await connection.fetchval(READY_SQL):
            log.error("FOOTBALL_PRICES_MIGRATION_MISSING")
            return {"status": "MIGRATION_MISSING"}
        minimum, wanted = min_sellers(), min_sellers()
        if minimum == 2 and not await connection.fetchval(TWO_SELLER_READY_SQL):
            minimum = MIN_SELLERS
        try:
            await connection.fetchval(OPEN_SQL, run_id, now)
        except asyncpg.PostgresError as exc:
            if "FOOTBALL_PRICE_RUN_BUSY" in str(exc):
                return {"status": "BUSY"}
            raise
    report: dict[str, Any] = {"job": "FOOTBALL_PRICES_V1", "method_version": METHOD_VERSION,
                              "window_days": WINDOW.days, "computed_at": now.isoformat(),
                              "minimum_sellers_setting": wanted}
    if minimum != wanted:
        report["two_seller_migration_missing"] = True
    status, written = "COMPLETE", 0
    try:
        async with user_connection(pool, actor, f"football-prices-read:{run_id}") as connection:
            rows = [dict(row) for row in await connection.fetch(
                OBSERVATIONS_SQL, now - WINDOW, now, MAX_OBSERVATIONS + 1)]
        if len(rows) > MAX_OBSERVATIONS:
            raise RuntimeError("TOO_MANY_OBSERVATIONS")
        report["observations_read"] = len(rows)
        absorbed, hidden = await _read_time_rules(pool, actor)
        if absorbed or hidden:
            rows, report["read_time_mapping"] = remap_observations(rows, absorbed=absorbed, hidden=hidden)
        stored, summary = price_printings(rows, now=now, minimum=minimum)
        report.update(summary)
        for start in range(0, len(stored), batch):
            chunk = stored[start:start + batch]
            try:
                async with user_connection(pool, actor, f"football-prices-write:{run_id}:{start}") as connection:
                    written += int(await connection.fetchval(RECORD_SQL, run_id, json.dumps(chunk)) or 0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - earlier batches stay; untouched rows keep their figure
                status = "PARTIAL"
                report["failure"] = {"stage": "WRITE", "error_class": type(exc).__name__, "at_printing": start}
                break
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        status = "FAILED"
        report["failure"] = {"stage": "READ_OR_RULE", "error_class": type(exc).__name__,
                             "detail": str(exc)[:120]}
    report["rows_written"] = written
    try:
        async with user_connection(pool, actor, f"football-prices-finish:{run_id}") as connection:
            await connection.fetchval(FINISH_SQL, run_id, status, json.dumps(report, default=str))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the run is marked ABANDONED by the next open
        log.error("FOOTBALL_PRICES_FINISH_FAILED type=%s", type(exc).__name__)
    log.info("FOOTBALL_PRICES_RUN status=%s printings=%s cards=%s written=%s", status,
             report.get("printings_priced"), report.get("cards_priced"), written)
    return {"status": status, "run_id": str(run_id), **report}


async def run_loop(pool, actor) -> None:
    """Started from main.py. Quiet while the switch is off."""
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        try:
            if compute_enabled():
                await run_once(pool, actor)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.error("FOOTBALL_PRICES_LOOP_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(LOOP_SECONDS)


# --- display --------------------------------------------------------------------------------------

# Shown only while current and backed by at least the minimum-seller count IN FORCE NOW (so turning
# TCG_FOOTBALL_MIN_SELLERS back to 3 hides every two-seller row at once); the row is the card's own
# printing (parallel_key ''). The constants are the default (3) rule; the code reads the functions.
def shown_rule(minimum: int | None = None) -> str:
    minimum = min_sellers() if minimum is None else minimum
    if minimum not in ALLOWED_MIN_SELLERS:
        raise ValueError("minimum sellers must be 2 or 3")
    return f"expires_at>now() and seller_count>={int(minimum)}"


def rows_sql(minimum: int | None = None) -> str:
    return """select reference_key,provider_card_id,print_run,price_gbp_minor,seller_count,observed_low_minor,
 observed_high_minor,computed_at,expires_at,evidence_to
 from tcg.football_listing_prices
 where reference_key=any($1::text[]) and parallel_key='' and grade_key='RAW' and """ + shown_rule(minimum)


def held_sql(minimum: int | None = None) -> str:
    minimum = min_sellers() if minimum is None else minimum
    shown_rule(minimum)  # validates
    return """select l.catalogue_id,f.parallel,f.print_run,f.price_gbp_minor,f.seller_count,f.observed_low_minor,
 f.observed_high_minor,f.computed_at,f.expires_at,f.evidence_to,
 pp.attributes->'sports_card'->>'parallel' as row_parallel,pp.attributes->'sports_card'->>'print_run' as row_print_run
 from tcg_private.r2_first_catalogue_links l
 join tcg.football_listing_prices f on f.provider_card_id=l.provider_id and f.grade_key='RAW'
 left join tcg.catalogue_product_profiles pp on pp.catalogue_id=l.catalogue_id
 where l.catalogue_id=any($1::uuid[]) and l.provider='sportscardchecklist' and l.system_code='SPORTS_CARDS'
   and f.expires_at>$2 and f.seller_count>=""" + str(int(minimum))


SHOWN_RULE = shown_rule(MIN_SELLERS)
ROWS_SQL = rows_sql(MIN_SELLERS)
HELD_SQL = held_sql(MIN_SELLERS)
_READY: dict[str, bool] = {}


def _stamp(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def payload(row: Mapping[str, Any]) -> dict | None:
    """The display-only object; anything malformed is not shown."""
    amount, sellers = row.get("price_gbp_minor"), row.get("seller_count")
    if type(amount) is not int or amount <= 0 or type(sellers) is not int or sellers < min_sellers():
        return None
    return {"price_kind": PRICE_KIND, "use": USE, "is_estimate": False, "currency": "GBP",
            "estimate_minor": amount, "seller_count": sellers,
            "observed_low_minor": row.get("observed_low_minor"), "observed_high_minor": row.get("observed_high_minor"),
            "basis": BASIS, "method": METHOD_VERSION, "computed_at": _stamp(row.get("computed_at")),
            "evidence_at": _stamp(row.get("evidence_to")), "expires_at": _stamp(row.get("expires_at"))}


def _row_print_run(item: Mapping[str, Any]) -> int | None:
    sports = item.get("sports_card") if isinstance(item.get("sports_card"), Mapping) else {}
    if "print_run" in sports:
        value = sports.get("print_run")
        return value if type(value) is int and value > 0 else None
    raw = str((item.get("details") or {}).get("print_run") or "")
    return int(raw) if re.fullmatch(r"[1-9][0-9]{0,6}", raw) else None


async def _ready(connection) -> bool:
    if not _READY.get("prices"):
        _READY["prices"] = bool(await connection.fetchval(
            "select to_regclass('tcg.football_listing_prices') is not null"))
    return _READY["prices"]


async def _fetch(connection, sql, *args):
    """One read in its own savepoint; None when it fails (the page stays as it was)."""
    try:
        if not await _ready(connection):
            return None
        async with connection.transaction():
            return await connection.fetch(sql, *args)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed
        log.error("FOOTBALL_PRICES_READ_FAILED type=%s", type(exc).__name__)
        return None


async def attach_prices(connection, items: list) -> list:
    """Catalogue rows (browse, search, details): the row's own printing's figure. One read a page.

    Only football checklist rows with no value of their own are touched; the figure goes in the
    same fields a Cardmarket guide uses, so the screen prints the bare figure and the value order
    ranks it. ``football_price`` carries basis, sellers and dates for founder screens.
    """
    if not display_enabled() or not items:
        return items
    wanted = {}
    for item in items:
        if (isinstance(item, dict) and item.get("provider") == PROVIDER and item.get("system_code") == SYSTEM_CODE
                and isinstance(item.get("key"), str) and item["key"].startswith("x:")
                and item.get("market_value_minor") is None):
            wanted.setdefault(item["key"], []).append(item)
    if not wanted:
        return items
    rows = await _fetch(connection, rows_sql(), sorted(wanted))
    for row in rows or ():
        shown = payload(row)
        for item in wanted.get(row["reference_key"], ()):
            if not shown or item.get("provider_id") != row["provider_card_id"] or row["print_run"] != _row_print_run(item):
                continue
            item.update(market_value_minor=shown["estimate_minor"], market_value_high_minor=None,
                        market_value_source=SOURCE, pricing_updated_at=row["computed_at"],
                        basis_condition="Raw", market_seller_count=shown["seller_count"],
                        football_price=shown)
    return items


def _same_parallel(stored: Any, row_parallel: Any) -> bool:
    text = " ".join(str(row_parallel or "").split()).casefold()
    if stored is None:
        return text in ("", "base")
    return text == " ".join(str(stored).split()).casefold()


def _held_print_run(value: Any) -> int | None:
    raw = str(value or "").strip()
    return int(raw) if re.fullmatch(r"[1-9][0-9]{0,6}", raw) else None


def held_key(item: Mapping[str, Any]) -> str | None:
    """A raw football copy (or scan suggestion) whose own value shows nothing: its catalogue id."""
    if not isinstance(item, dict):
        return None
    if item.get("grading_company") or item.get("grade") or item.get("seal_status"):
        return None
    if not (item.get("system_code") == SYSTEM_CODE or item.get("game") == "Sports Cards"):
        return None
    amount = item.get("market_value_minor")
    if amount is not None or item.get("shared_price"):
        return None
    for field in ("reference_value", "catalogue_reference"):
        ref = item.get(field)
        if isinstance(ref, Mapping) and isinstance(ref.get("market_value_minor"), int) and ref["market_value_minor"] > 0:
            return None
    value = item.get("catalogue_id")
    return str(value).lower() if value else None


async def add_to_held_items(connection, items: list, *, now: datetime | None = None) -> list:
    """Collection, inventory and scan suggestions: ``football_price`` beside a raw football copy.

    The copy's catalogue row must be linked to its checklist card, and the row's own parallel and
    print run must name exactly one stored printing (base: no parallel; a parallel: the same name
    and print run). Display only: ``market_value_minor``, ``reference_value`` and every total,
    prefill and sell path are untouched.
    """
    if not display_enabled() or not items:
        return items
    picks = {}
    for item in items:
        key = held_key(item)
        if key:
            picks.setdefault(key, []).append(item)
    if not picks:
        return items
    try:
        ids = [UUID(key) for key in picks]
    except ValueError:
        return items
    rows = await _fetch(connection, held_sql(), ids, now or _now())
    matches: dict[str, list] = defaultdict(list)
    for row in rows or ():
        if _same_parallel(row["parallel"], row["row_parallel"]) and row["print_run"] == _held_print_run(row["row_print_run"]):
            matches[str(row["catalogue_id"]).lower()].append(row)
    for key, found in matches.items():
        shown = payload(found[0]) if len(found) == 1 else None
        if shown:
            for item in picks.get(key, ()):
                item["football_price"] = shown
    return items


# --- value order (r2_first_value_sort) ------------------------------------------------------------

def keyed_join() -> str:
    """Extra join for one keyed value page: the football figure of a key, when the display is on."""
    return ("\nleft join tcg.football_listing_prices f on f.reference_key=k.key and f.parallel_key=''"
            " and f.grade_key='RAW' and f." + shown_rule().replace(" and ", " and f."))


def walk_union(direction: str, after: str) -> str:
    return ("\nunion all\nselect * from (select reference_key,'SPORTS_CARDS'::text as system_code,"
            "price_gbp_minor as market_value_minor from tcg.football_listing_prices\n"
            "  where 'SPORTS_CARDS'=any($1::text[]) and parallel_key='' and grade_key='RAW' and "
            + shown_rule() + after.replace("market_value_minor", "price_gbp_minor")
            + f"\n  order by price_gbp_minor {direction},reference_key {direction} limit $3) fp")


# --- founder status -------------------------------------------------------------------------------

from typing import Annotated  # noqa: E402

from fastapi import APIRouter, Depends, Request  # noqa: E402

from .auth import AuthenticatedUser, require_user  # noqa: E402

router = APIRouter(prefix="/api/v1/founder/football-prices", tags=["football-prices"])
def status_sql(minimum: int | None = None) -> str:
    rule = shown_rule(minimum)
    return f"""select
 (select count(*) from tcg.football_listing_prices where {rule})::int as shown_printings,
 (select count(*) from tcg.football_listing_prices where {rule} and parallel_key='')::int as shown_rows,
 (select count(distinct provider_card_id) from tcg.football_listing_prices where {rule})::int as shown_cards,
 (select count(*) from tcg.football_listing_prices where {rule} and seller_count=2)::int as shown_two_seller_printings,
 (select to_jsonb(r) from (select id,status,started_at,finished_at,report from tcg.football_price_runs
   order by started_at desc limit 1) r) as last_run"""


def sample_sql(minimum: int | None = None) -> str:
    return """select provider_card_id,parallel,print_run,price_gbp_minor,seller_count,observed_low_minor,
 observed_high_minor,basis,method_version,computed_at,expires_at from tcg.football_listing_prices
 where """ + shown_rule(minimum) + " order by price_gbp_minor desc limit 20"


def basis_text(minimum: int | None = None) -> str:
    """Founder-screen basis: says how many sellers back a figure. Collector screens print the bare figure."""
    minimum = min_sellers() if minimum is None else minimum
    if minimum == 2:
        return ("UK eBay asking prices, raw, delivered; not sold prices. 3+ independent sellers: the card "
                "asking rule (median). Exactly 2 sellers: the lower of the two asks, only when the higher "
                "is within 25% or GBP 1.00 of it")
    return "UK eBay asking prices, raw, 3+ independent sellers, delivered; not sold prices"


def seller_basis(seller_count: Any) -> str:
    """One printing's founder label: '2 sellers · lower ask' or 'N sellers · median'."""
    if seller_count == 2:
        return "UK eBay asking · 2 sellers · lower ask"
    return f"UK eBay asking · {seller_count} sellers · median"


STATUS_SQL = status_sql(MIN_SELLERS)
SAMPLE_SQL = sample_sql(MIN_SELLERS)


@router.get("/status")
async def status(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]):
    """Founders: how many football printings show a figure, the last run, and the dearest 20 with
    basis, sellers and dates (founder screens may name source, method and date)."""
    from .access_control import require_platform_admin
    from .db import user_connection
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        if not await connection.fetchval(READY_SQL):
            return {"migration_applied": False, "compute_enabled": compute_enabled(),
                    "display_enabled": display_enabled()}
        minimum = min_sellers()
        summary = dict(await connection.fetchrow(status_sql(minimum)))
        sample = [{**dict(row), "seller_basis": seller_basis(row["seller_count"])}
                  for row in await connection.fetch(sample_sql(minimum))]
    last = summary.get("last_run")
    return {"migration_applied": True, "compute_enabled": compute_enabled(), "display_enabled": display_enabled(),
            "minimum_sellers": minimum, "basis": basis_text(minimum),
            **{k: v for k, v in summary.items() if k != "last_run"},
            "last_run": json.loads(last) if isinstance(last, str) else last, "dearest": sample}
