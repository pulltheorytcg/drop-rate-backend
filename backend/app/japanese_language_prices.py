"""Japanese-language figures for Japanese One Piece / Fusion World rows that show a mixed guide.

Owner (24 Dec 2026), told that 3,779 Japanese rows show a Cardmarket guide that is not
Japanese-only and offered hiding them: "Change this to find a better solution that's accurate".
Standing rule: a price from another language is never shown as the card's own.

What the mixed figure is (measured 24 Dec, docs/PRICING_JAPANESE_ACCURATE_20261224.md): every one
of those rows is already linked to its own Cardmarket product in Cardmarket's separate
Non-English / Asia-region expansion (quote ``valuation_role`` ``MIXED_NON_ENGLISH_REFERENCE``),
not to the English product. Cardmarket's public file gives one trend per product, and the
Non-English product holds Japanese, Chinese and Korean copies together, so the file cannot give a
Japanese-only figure. Against Japanese-only offers the mixed figure is low (median about 0.3x the
Japanese asking median; about 0.6x once the usual gap between CardTrader asking and Cardmarket
trend, measured on the English twins, is taken out).

The accurate route (this module). CardTrader lists each printing once (a "blueprint") with the
Cardmarket product ids it is, English and Non-English, and states the language of every offer.
For a Japanese row whose shown figure is a mixed guide on Cardmarket product P:
  * exactly one CardTrader blueprint in the whole game names P (CardTrader's own crosswalk, from
    the weekly export ``exact_printing_guides`` already keeps; read only here, never fetched);
  * that blueprint's collector number, without a treatment suffix (a, b, SP, TR), is the row's
    card number; a base row needs a base blueprint (no suffix, no treatment in its version) and a
    parallel/reprint row (``_p``/``_r``) needs a treatment blueprint; anything else is refused;
  * the live blueprint export of that release has exactly one single-card blueprint with that
    number naming P, and P belongs to one row only;
  * only offers whose own language field says Japanese count, under the existing CardTrader guide
    rule unchanged (``cardtrader_bulk_guides.asking_guide``: raw, Near Mint, one unit, in stock,
    not signed/altered, seller not away, one finish, 3+ different sellers, each seller's lowest,
    lowest seven, at most 3x spread, median). Seven-day life.
Written through the existing identity-guarded catalogue write
(``pokewallet_one_piece_market.WRITE_SQL``) to ``tcg.reference_catalogue_prices`` with source
``CARDTRADER_JAPANESE_ASKING`` (the source the browse already labels "Japanese · CardTrader
Japanese-language asking"). That write never replaces another feed's positive price and a rerun
replaces only its own older row. The mixed guide row (``tcg.reference_market_prices``) is never
written, changed or deleted; its history is kept. No inventory, owner, store price, Shopify,
listing or settlement row is read or written; stock values never read this source.

Switches (all default off):
  ``TCG_JAPANESE_LANGUAGE_PRICES_ENABLED``        the pass runs (hourly at most); dry run.
  ``TCG_JAPANESE_LANGUAGE_PRICES_APPLY_ENABLED``  the pass writes, and the catalogue shows a fresh
                                                  Japanese-language figure in place of the mixed
                                                  guide on that row (``scoped_query``).
  ``TCG_JAPANESE_MIXED_GUIDES_WITHDRAWN``         the catalogue stops showing a mixed guide on any
                                                  Japanese One Piece / Fusion World row; a row with
                                                  no Japanese figure shows no price. Takes effect
                                                  only while the apply switch is also on, so
                                                  accurate figures land before mixed ones go.
  ``TCG_JAPANESE_LANGUAGE_PRICES_EXPANSION_LIMIT`` releases per pass, default 10 (1-30):
                                                  2 + 2 per release CardTrader calls.
The operator bulk hold (``DROP_RATE_CATALOGUE_BULK_HOLD``) stops the pass before any call.
Displaying CardTrader asking prices needs the owner's go (4 Dec decision: CardTrader identifies
cards only): the apply and withdraw switches must not be set without it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .access_control import require_platform_admin
from .cardtrader_bulk_guides import MIN_SELLERS, asking_guide
from .cardtrader_client import CardTraderApiError
from .cardtrader_media import _collector_number
from .db import user_connection
from .exact_printing_guides import GAMES, normalized
from .japanese_language_display import (  # noqa: F401  (switches and display rule live there)
    ANCHOR, APPLY_SETTING, ENABLED_SETTING, FUSION, MIXED_QUOTE, ONE_PIECE, PREFER_RULE,
    WITHDRAW_RULE, WITHDRAW_SETTING, apply_enabled, display_rule, enabled, scoped_query,
    withdraw_enabled)
from .pokewallet_one_piece_market import WRITE_SQL
from .reference_sealed import normalized as source_normalized

log = logging.getLogger(__name__)

SOURCE = "CARDTRADER_JAPANESE_ASKING"   # same source and display label as cardtrader_japanese_guides
JOB = "JAPANESE_LANGUAGE_PRICES"
REVISION = 1
MATCH_BASIS = "CARDTRADER_JP_OFFERS_ON_THE_ONE_BLUEPRINT_NAMING_THE_ROWS_CARDMARKET_PRODUCT"
LIMIT_SETTING = "TCG_JAPANESE_LANGUAGE_PRICES_EXPANSION_LIMIT"
DEFAULT_LIMIT = 10
MAX_LIMIT = 30
RUN_EVERY = timedelta(hours=1)
PASS_TIMEOUT_SECONDS = 900
LIFE = timedelta(days=7)

SYSTEMS = {
    ONE_PIECE: {"game_names": {"one piece", "one piece card game"},
                "category_names": {"one piece single card"}},
    FUSION: {"game_names": {"dragon ball super", "dragon ball super masters"},
             "category_names": {"dragon ball super singles"}},
}
# A CardTrader version that only restates the finish or rarity of the base printing.
BASE_VERSIONS = frozenset({"", "foil", "foilrare", "nonfoil", "normal"})
# CardTrader rarities that are only ever given to a parallel printing (SP, TR, alternate art).
PARALLEL_RARITIES = frozenset({"specialrare", "treasurerare", "alternateart"})

READ_SQL = f"""select r.provider,r.system_code,r.language,r.provider_id,r.name,r.set_id,r.card_number,
 r.rarity,r.image_url,s.name as set_name,m.quotes->0->>'product_id' as mixed_product_id,
 (m.quotes->0->>'price_gbp_minor')::bigint as mixed_minor,
 (coalesce(b.market_value_minor,0)>0 and b.pricing_updated_at>=now()-interval '7 days'
  and b.expires_at>now()) as has_catalogue,
 coalesce(b.market_value_minor,0)>0 as has_any_catalogue,
 b.quotes->0->>'source' as existing_catalogue_source
 from tcg.reference_cards r
 join tcg.reference_sets s using(provider,system_code,language,set_id)
 join tcg.reference_market_prices m using(provider,system_code,language,provider_id)
 left join tcg.reference_catalogue_prices b using(provider,system_code,language,provider_id)
 where r.language='Japanese' and r.system_code in ('ONE_PIECE_CARD_GAME','DRAGON_BALL_SUPER_FUSION_WORLD')
 and (s.release_date is null or s.release_date<=current_date)
 and {MIXED_QUOTE}
 and coalesce(m.market_value_minor,0)>0 and m.pricing_updated_at>=now()-interval '7 days' and m.expires_at>now()
 and m.quotes->0->'reference_identity'=jsonb_build_object(
   'name',r.name,'set_id',r.set_id,'card_number',r.card_number,'set_name',s.name)"""
LAST_RUN_SQL = """select started_at,report from tcg.reference_sync_runs
 where source=$1 order by started_at desc limit 1"""
RECEIPT_SQL = """insert into tcg.reference_sync_runs(source,status,finished_at,sets_loaded,cards_loaded,report)
 values($1,$2,now(),$3,$4,$5::jsonb) returning id"""
WRITTEN_SQL = """select count(*) from tcg.reference_catalogue_prices
 where provider=$1 and system_code=$2 and language='Japanese'
 and provider_id=any($3::text[]) and quotes->0->>'source'=$4 and checked_at=$5"""


def expansion_limit() -> int:
    try:
        value = int(os.getenv(LIMIT_SETTING, "").strip())
    except ValueError:
        return DEFAULT_LIMIT
    return min(max(value, 1), MAX_LIMIT)


# --- Identity ---------------------------------------------------------------------------------

def _local_id(ref) -> str:
    provider_id, set_id = str(ref.get("provider_id") or ""), str(ref.get("set_id") or "")
    return provider_id[len(set_id) + 1:] if provider_id.startswith(set_id + ":") else provider_id


def row_kind(ref) -> tuple[str, bool] | None:
    """(card number, is parallel or reprint) for a Japanese checklist row, or None."""
    game = GAMES.get(ref.get("system_code"))
    if not game or ref.get("language") != "Japanese":
        return None
    number = str(ref.get("card_number") or "")
    match = re.fullmatch(rf"({game['number']})(?:_([pr])\d{{1,2}})?", _local_id(ref))
    if not match or match[1] != number:
        return None
    return number, match[2] is not None


def blueprint_kind(system_code: str, number, rarity, version) -> tuple[str, bool] | None:
    """(number without treatment suffix, is a treatment) for a CardTrader printing, or None."""
    game = GAMES.get(system_code)
    match = re.fullmatch(rf"({game['number']})([A-Za-z]{{0,3}})", str(number or "").strip()) if game else None
    if not match:
        return None
    plain = (normalized(version) in BASE_VERSIONS | {normalized(rarity)}
             and normalized(rarity) not in PARALLEL_RARITIES)
    return match[1], bool(match[2]) or not plain


def link(ref, printings) -> tuple[int, str] | tuple[None, str]:
    """(CardTrader expansion id, collector number) for the row's own Cardmarket product, or (None, reason).

    ``printings``: {cardmarket product id: [reduced blueprint rows naming it]} for the game.
    """
    kind = row_kind(ref)
    if kind is None:
        return None, "row_not_a_checklist_printing"
    product = str(ref.get("mixed_product_id") or "")
    if not product.isdigit():
        return None, "no_cardmarket_product"
    named = printings.get(product, [])
    if not named:
        return None, "no_cardtrader_printing"
    if len(named) != 1:
        return None, "cardmarket_product_on_two_printings"
    expansion, _name, number, rarity, version = named[0][:5]
    theirs = blueprint_kind(ref["system_code"], number, rarity, version)
    if theirs is None or theirs[0] != kind[0]:
        return None, "number_disagrees"
    if theirs[1] != kind[1]:
        return None, "base_and_parallel_disagree"
    return expansion, str(number).strip()


def index_printings(blueprints) -> dict[str, list]:
    """{cardmarket product id: [reduced rows]} from ``exact_printing_guides.reduce_blueprints`` rows."""
    found = defaultdict(list)
    for row in blueprints or []:
        if not isinstance(row, list) or len(row) < 6 or not isinstance(row[5], list):
            continue
        for product in set(row[5]):
            if type(product) is int and product > 0:
                found[str(product)].append(row)
    return found


def live_blueprint(blueprints, expansion_id, number, product, category_ids) -> int | None:
    """The one single-card blueprint of the release with this number that names ``product``."""
    found = []
    for bp in blueprints:
        if (bp.get("expansion_id") != expansion_id or bp.get("category_id") not in category_ids
                or type(bp.get("id")) is not int or bp["id"] <= 0):
            continue
        ids = bp.get("card_market_ids")
        if str(_collector_number(bp) or "").strip() != number or not isinstance(ids, list):
            continue
        if any(str(i) == product for i in ids if type(i) is int):
            found.append(bp["id"])
    return found[0] if len(found) == 1 else None


def candidates(refs) -> list[dict]:
    """Rows to price: a Japanese-language figure is missing or ours, and the product is one row's."""
    by_product = defaultdict(list)
    for ref in refs:
        by_product[(ref.get("system_code"), str(ref.get("mixed_product_id") or ""))].append(ref)
    chosen = []
    for (_system, _product), group in by_product.items():
        if len(group) != 1:
            continue  # one Cardmarket product on two of our rows: neither is priced
        ref = group[0]
        if ref.get("has_catalogue") and ref.get("existing_catalogue_source") != SOURCE:
            continue
        if ref.get("has_any_catalogue") and ref.get("existing_catalogue_source") not in (SOURCE, None):
            continue  # another feed's figure: the guarded write would refuse it anyway
        chosen.append(ref)
    return chosen


def plan_releases(refs, printings_by_system, *, previous_cursor=None, limit=DEFAULT_LIMIT):
    """([(cursor, system, expansion id, [(ref, number)])], available, link reasons)."""
    grouped, reasons = defaultdict(list), defaultdict(int)
    for ref in candidates(refs):
        printings = printings_by_system.get(ref["system_code"])
        if printings is None:
            reasons["no_cardtrader_export"] += 1
            continue
        expansion, detail = link(ref, printings)
        if expansion is None:
            reasons[detail] += 1
            continue
        grouped[(ref["system_code"], expansion)].append((ref, detail))
    rows = sorted(((f"{system}:{expansion}", system, expansion, group)
                   for (system, expansion), group in grouped.items()),
                  key=lambda row: (-len(row[3]), row[0]))
    if previous_cursor:
        index = next((i + 1 for i, row in enumerate(rows) if row[0] == previous_cursor), 0)
        rows = rows[index:] + rows[:index]
    return rows[:limit], len(rows), dict(sorted(reasons.items()))


def category_ids(system, games, categories) -> set:
    spec = SYSTEMS[system]
    game_ids = {g.get("id") for g in games if source_normalized(g.get("name")) in spec["game_names"]}
    if len(game_ids) != 1 or game_ids != {GAMES[system]["cardtrader_game"]}:
        return set()
    game_id = game_ids.pop()
    return {c.get("id") for c in categories if c.get("game_id") == game_id
            and source_normalized(c.get("name")) in spec["category_names"]}


def japanese_quote(quote, ref, observed):
    quote = dict(quote)
    quote.update({
        "source": SOURCE,
        "endpoint": "/marketplace/products?expansion_id=...&language=jp",
        "offer_language": "jp",
        "reference_language": "Japanese",
        "physical_language_confirmed": True,
        "physical_valuation_eligible": False,
        "match_basis": MATCH_BASIS,
        "cardmarket_product_id": str(ref["mixed_product_id"]),
        "mixed_guide_minor_at_pricing": ref.get("mixed_minor"),
        "observed_at": observed.isoformat(),
        "expires_after_days": LIFE.days,
    })
    return quote


async def load_printings(storage, now):
    """{system: {product: [rows]} or None} from the stored weekly CardTrader export (no call)."""
    from .exact_printing_guides import printings_for
    result, status = {}, {}
    for system in SYSTEMS:
        printings, state = await printings_for(system, storage=storage, client=None, now=now)
        status[system] = state
        result[system] = index_printings(printings["blueprints"]) if printings else None
    return result, status


async def run_pass(pool, actor, client, fx_provider, printings_by_system, *, dry_run=True,
                   limit=DEFAULT_LIMIT, previous_cursor=None, now=None, cycle_seen=()):
    """One bounded pass. Returns a receipt-ready report; never raises for provider errors."""
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError("invalid Japanese-language release batch size")
    observed = now or datetime.now(timezone.utc)
    report = {"source": SOURCE, "job": JOB, "revision": REVISION, "dry_run": dry_run,
              "input_cursor": previous_cursor, "cursor": previous_cursor, "provider_calls": 0,
              "provider_failures": 0, "releases_checked": 0, "mixed_rows": 0, "candidates": 0,
              "linked": 0, "exact_printings": 0, "eligible_quotes": 0, "writes_attempted": 0,
              "writes_applied": 0, "inventory_writes": 0, "store_price_writes": 0,
              "mixed_guide_writes": 0, "by_release": {}, "request_limit": limit,
              "offer_language": "jp", "quote_type": "ACTIVE_ASKING_NOT_SOLD",
              "scope": "CATALOGUE_ONLY", "cycle_complete": False}
    async with user_connection(pool, actor, str(uuid4())) as connection:
        await require_platform_admin(connection)
        refs = [dict(row) for row in await connection.fetch(READ_SQL)]
    report["mixed_rows"] = len(refs)
    report["candidates"] = len(candidates(refs))
    selected, available, reasons = plan_releases(refs, printings_by_system,
                                                 previous_cursor=previous_cursor, limit=limit)
    report["available_releases"] = available
    report["link_rejections"] = reasons
    report["linked"] = sum(len(row[3]) for row in plan_releases(
        refs, printings_by_system, limit=MAX_LIMIT * 100)[0])
    seen = set(cycle_seen or ())
    if not selected:
        report["cycle_complete"], report["cycle_seen"] = True, []
        return report
    fx_cache = {}
    try:
        report["provider_calls"] += 2
        games, categories = await asyncio.gather(client.list_games(), client.list_categories())
        singles = {system: category_ids(system, games, categories) for system in SYSTEMS}
        for cursor, system, expansion_id, group in selected:
            release = {"rows": len(group), "matched": 0, "quotes": 0, "writes": 0,
                       "with_three_japanese_sellers": 0, "rejection_counts": {}}
            report["by_release"][cursor] = release
            try:
                if not singles[system]:
                    raise ValueError("CardTrader game or single-card category not unique")
                report["provider_calls"] += 2
                blueprints, offers = await asyncio.gather(
                    client.list_blueprints(expansion_id=expansion_id),
                    client.list_marketplace_expansion_products(expansion_id=expansion_id, language="jp"))
                if not blueprints or len(blueprints) > 10_000:
                    raise ValueError("invalid blueprint export size")
                values, rejections = [], defaultdict(int)
                claimed = defaultdict(list)
                for ref, number in group:
                    bp_id = live_blueprint(blueprints, expansion_id, number,
                                           str(ref["mixed_product_id"]), singles[system])
                    if bp_id is None:
                        rejections["no_single_live_blueprint"] += 1
                        continue
                    claimed[bp_id].append(ref)
                for bp_id, owners in claimed.items():
                    if len(owners) != 1:
                        rejections["blueprint_claimed_twice"] += len(owners)
                        continue
                    ref = owners[0]
                    release["matched"] += 1
                    diagnostics = {}
                    guide = await asking_guide(ref, bp_id, expansion_id, offers.get(bp_id, []),
                                               fx_provider, observed, fx_cache, diagnostics=diagnostics,
                                               verified_single_blueprint=True, offer_language="jp")
                    release["with_three_japanese_sellers"] += int(
                        diagnostics.get("qualified_distinct_sellers", 0) >= MIN_SELLERS)
                    for key, value in diagnostics.items():
                        if key != "finish_signatures":
                            rejections[key] += value
                    if not guide:
                        continue
                    quote, minor = guide
                    quote = japanese_quote(quote, ref, observed)
                    values.append((ref["provider"], ref["system_code"], ref["language"],
                                   ref["provider_id"], json.dumps([quote], ensure_ascii=False), minor,
                                   minor, observed, observed, observed + LIFE, ref["name"],
                                   ref["set_id"], ref["card_number"], ref["set_name"], ref.get("rarity"),
                                   SOURCE, ref.get("image_url"), None))
                report["exact_printings"] += release["matched"]
                release["quotes"] = len(values)
                release["rejection_counts"] = dict(sorted(rejections.items()))
                report["eligible_quotes"] += len(values)
                if values and not dry_run:
                    async with user_connection(pool, actor, str(uuid4())) as connection:
                        await require_platform_admin(connection)
                        for start in range(0, len(values), 100):
                            batch = values[start:start + 100]
                            report["writes_attempted"] += len(batch)
                            await connection.executemany(WRITE_SQL, batch)
                        by_provider = defaultdict(list)
                        for row in values:
                            by_provider[row[0]].append(row[3])
                        written = 0
                        for provider, ids in by_provider.items():
                            written += await connection.fetchval(
                                WRITTEN_SQL, provider, system, ids, SOURCE, observed)
                        release["writes"] = written
                    report["writes_applied"] += release["writes"]
                report["releases_checked"] += 1
                report["cursor"] = cursor
            except (CardTraderApiError, ValueError, TypeError, KeyError) as exc:
                release["error_type"] = type(exc).__name__
                if isinstance(exc, CardTraderApiError):
                    release["error_detail"] = exc.detail
                    release["http_status"] = exc.status_code
                report["provider_failures"] += 1
                report["reason"] = type(exc).__name__
                if (not isinstance(exc, CardTraderApiError) or exc.retryable
                        or exc.status_code in {401, 403, 429}):
                    break  # the cursor stays on the last finished release
                report["cursor"] = cursor
            await asyncio.sleep(1)
    except (CardTraderApiError, ValueError, TypeError, KeyError) as exc:
        report["reason"] = type(exc).__name__
        report["provider_failures"] += 1
    # A cycle is complete once every release with work has been read since the cycle began
    # (across passes; a dry run and an applying run keep separate cycles).
    seen |= {cursor for cursor in report["by_release"]
             if "error_type" not in report["by_release"][cursor]}
    wanted = {row[0] for row in plan_releases(refs, printings_by_system, limit=MAX_LIMIT * 100)[0]}
    report["cycle_complete"] = wanted <= seen
    report["cycle_seen"] = [] if report["cycle_complete"] else sorted(seen & wanted)
    return report


def due(last, now) -> bool:
    return last is None or last["started_at"] is None or now - last["started_at"] >= RUN_EVERY


async def maintenance_pass(pool, actor, settings, *, client=None, fx_provider=None, storage=None,
                           now=None):
    """Catalogue-pass hook. Off: returns None and makes no call or read. Never raises (but cancel)."""
    if not enabled():
        return None
    token = getattr(settings, "cardtrader_api_token", None)
    if not token and client is None:
        log.warning("JAPANESE_LANGUAGE_PRICES_SKIPPED reason=NO_API_TOKEN")
        return {"reason": "NO_API_TOKEN", "writes_applied": 0}
    now = now or datetime.now(timezone.utc)
    try:
        from .database_capacity import operator_bulk_hold_requested
        if operator_bulk_hold_requested():
            log.warning("JAPANESE_LANGUAGE_PRICES_SKIPPED reason=OPERATOR_BULK_HOLD")
            return {"reason": "OPERATOR_BULK_HOLD", "writes_applied": 0}
        async with user_connection(pool, actor, str(uuid4())) as connection:
            await require_platform_admin(connection)
            last = await connection.fetchrow(LAST_RUN_SQL, JOB)
        if not due(last, now):
            return {"reason": "NOT_DUE", "writes_applied": 0}
        prior = last["report"] if last else None
        if isinstance(prior, str):
            prior = json.loads(prior)
        prior = prior or {}
        apply = apply_enabled()
        cursor = prior.get("cursor")
        if prior.get("dry_run") and apply:
            cursor = prior.get("input_cursor")  # dry run to apply: replay the window it read
        if storage is None:
            from .object_storage import configured_object_storage
            storage = configured_object_storage()
        printings, export_status = await load_printings(storage, now)
        if all(value is None for value in printings.values()):
            report, status = {"source": SOURCE, "reason": "NO_CARDTRADER_EXPORT",
                              "export_status": export_status, "writes_applied": 0}, "INCOMPLETE"
        else:
            if client is None:
                from .cardtrader_client import CardTraderClient
                client = CardTraderClient(api_token=token, timeout_seconds=30)
            if fx_provider is None:
                from .fx import EcbHistoricalFxProvider
                fx_provider = EcbHistoricalFxProvider(timeout_seconds=6)
            report = await asyncio.wait_for(
                run_pass(pool, actor, client, fx_provider, printings, dry_run=not apply,
                         limit=expansion_limit(), previous_cursor=cursor, now=now,
                         cycle_seen=(prior.get("cycle_seen") or ())
                         if bool(prior.get("dry_run")) == (not apply) else ()),
                timeout=PASS_TIMEOUT_SECONDS)
            report["export_status"] = export_status
            status = "INCOMPLETE" if report.get("provider_failures") else "COMPLETE"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = "TIMEOUT" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
        log.error("JAPANESE_LANGUAGE_PRICES_FAILED reason=%s", reason)
        report, status = {"source": SOURCE, "reason": reason, "writes_applied": 0}, "FAILED"
    report["display"] = {"apply": apply_enabled(), "withdrawn": withdraw_enabled()}
    try:
        async with user_connection(pool, actor, str(uuid4())) as connection:
            await require_platform_admin(connection)
            await connection.fetchval(RECEIPT_SQL, JOB, status, report.get("releases_checked", 0),
                                      report.get("writes_applied", 0),
                                      json.dumps(report, ensure_ascii=False, default=str))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("JAPANESE_LANGUAGE_PRICES_RECEIPT_FAILED %s", type(exc).__name__)
    log.warning("JAPANESE_LANGUAGE_PRICES %s", json.dumps(
        {k: report.get(k) for k in ("dry_run", "releases_checked", "linked", "eligible_quotes",
                                    "writes_applied", "provider_failures", "reason")},
        sort_keys=True))
    return report
