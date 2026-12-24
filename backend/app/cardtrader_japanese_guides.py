"""Japanese One Piece and Dragon Ball Fusion World prices from CardTrader Japanese offers.

Owner goal (24 Dec 2026): "Let's get pricing on everything then". Japanese One Piece and
Japanese Fusion World printings had no exact-language price route (coverage status
SOURCE_ACCESS_REQUIRED). The only prices some of them carry are Cardmarket guides that mix every
language. CardTrader's official API (already connected; one token) lists each printing once
(a "blueprint") and states the language of every offer in the offer itself
(``onepiece_language`` / ``dragonball_language`` = ``jp``). One expansion-wide read with
``language=jp`` returns the cheapest Japanese offers of every blueprint in a release.

Behind ``TCG_CARDTRADER_JAPANESE_GUIDES_ENABLED`` (default off: nothing runs, no call, no row).
``TCG_CARDTRADER_JAPANESE_GUIDES_APPLY_ENABLED`` (default off) is needed before anything is
written; without it a pass is a dry run with a receipt. Each pass reads at most
``TCG_CARDTRADER_JAPANESE_GUIDES_EXPANSION_LIMIT`` releases (default 10, 1-30): 3 + 2 per release
CardTrader calls. The operator bulk hold (``DROP_RATE_CATALOGUE_BULK_HOLD``) stops it.

Identity (CLAUDE.md section 9). Only the BASE printing of a card in its OWN release is priced:
  * the Japanese checklist row is a base row (no ``_p``/``_r`` suffix), its number is printed with
    its own release's code (``OP12-056`` in 【OP-12】, ``FB09-001`` in [FB09]); reprints in another
    release, promos, parallels and alternate arts are never priced here;
  * the English checklist has exactly one name for that number in the same release, and (One
    Piece) the same rarity;
  * CardTrader has exactly one release whose code and title both name that release, and in it
    exactly one single-card blueprint printed with exactly that number (no letter suffix, not an
    alternate art or DON!!), with the English name and (where known) the rarity;
  * only offers whose own language field says Japanese count (``language=jp`` in the request and
    the field checked per offer). A blueprint is never shared between two numbers.
Anything else stays unpriced.

Price: the existing CardTrader guide rule unchanged (``cardtrader_bulk_guides.asking_guide``):
raw, Near Mint, one confirmed unit, in stock, not signed or altered, sellers not on holiday, one
finish across the qualifying offers, at least three different sellers, each seller's lowest offer,
the lowest seven, at most 3x high/low spread, median. Offers come in GBP; any other currency is
converted with the existing ECB provider (``fx.EcbHistoricalFxProvider``). Seven-day life.

Written through the existing identity-guarded catalogue write
(``pokewallet_one_piece_market.WRITE_SQL``) into ``tcg.reference_catalogue_prices`` with source
``CARDTRADER_JAPANESE_ASKING``. That write never replaces a positive price from another source and
refuses a row whose identity changed. A rerun replaces only its own older rows (idempotent). A row
that already has a fresh price in either price table is not touched. No inventory, owner, store
price, Shopify, listing or settlement row is read or written.
"""
from __future__ import annotations

import asyncio
import html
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
from .one_piece_market import normalized
from .pokewallet_one_piece_market import WRITE_SQL
from .reference_sealed import normalized as source_normalized

log = logging.getLogger(__name__)

SOURCE = "CARDTRADER_JAPANESE_ASKING"
JOB = "CARDTRADER_JAPANESE_GUIDES"
REVISION = 1
MATCH_BASIS = "CARDTRADER_JP_OFFERS_ON_UNIQUE_BASE_BLUEPRINT_SAME_RELEASE_NUMBER_ENGLISH_NAME"
ENABLED_SETTING = "TCG_CARDTRADER_JAPANESE_GUIDES_ENABLED"
APPLY_SETTING = "TCG_CARDTRADER_JAPANESE_GUIDES_APPLY_ENABLED"
LIMIT_SETTING = "TCG_CARDTRADER_JAPANESE_GUIDES_EXPANSION_LIMIT"
DEFAULT_LIMIT = 10
MAX_LIMIT = 30
RUN_EVERY = timedelta(hours=1)
PASS_TIMEOUT_SECONDS = 900
LIFE = timedelta(days=7)
_ON = {"1", "true", "yes", "on"}

ONE_PIECE = "ONE_PIECE_CARD_GAME"
FUSION = "DRAGON_BALL_SUPER_FUSION_WORLD"
SYSTEMS = {
    ONE_PIECE: {
        "game_names": {"one piece", "one piece card game"},
        "category_names": {"one piece single card"},
        "providers": {"Punk Records", "Bandai Official"},
        "number": re.compile(r"(OP|ST|EB|PRB)(\d{2})-(\d{3})"),
        "set_code": re.compile(r"[【\[]\s*(OP|ST|EB|PRB)-?(\d{2})\s*[】\]]"),
        "expansion_code": re.compile(r"(op|st|eb|prb)-?(\d{2})"),
        "expansion_title": re.compile(r"(OP|ST|EB|PRB)-(\d{2})\b"),
        "rarity_field": "onepiece_rarity",
    },
    FUSION: {
        "game_names": {"dragon ball super", "dragon ball super masters"},
        "category_names": {"dragon ball super singles"},
        "providers": {"Bandai Official"},
        "number": re.compile(r"(FB|FS|SB|ST)(\d{2})-(\d{2,3})"),
        "set_code": re.compile(r"[【\[]\s*(FB|FS|SB|ST)-?(\d{2})\s*[】\]]"),
        "expansion_code": re.compile(r"(fb|fs|sb|st)(\d{2})"),
        "expansion_title": None,
        "rarity_field": "dragonball_rarity",
    },
}
# Checklist rarity spellings (Punk Records words, Bandai codes) -> CardTrader's, normalised.
RARITY = {"l": "leader", "leader": "leader", "c": "common", "common": "common",
          "uc": "uncommon", "uncommon": "uncommon", "r": "rare", "rare": "rare",
          "sr": "superrare", "superrare": "superrare",
          "sec": "secretrare", "secretrare": "secretrare", "scr": "secretrare"}
NOT_BASE_RARITIES = {"alternateart", "don", "promo"}

READ_SQL = """select r.provider,r.system_code,r.language,r.provider_id,r.name,r.set_id,r.card_number,
 r.rarity,r.image_url,s.name as set_name,
 (coalesce(p.market_value_minor,0)>0 and p.pricing_updated_at>=now()-interval '7 days'
  and p.expires_at>now()) as has_detail,
 (coalesce(b.market_value_minor,0)>0 and b.pricing_updated_at>=now()-interval '7 days'
  and b.expires_at>now()) as has_catalogue,
 coalesce(b.market_value_minor,0)>0 as has_any_catalogue,
 b.quotes->0->>'source' as existing_catalogue_source
 from tcg.reference_cards r
 join tcg.reference_sets s using(provider,system_code,language,set_id)
 left join tcg.reference_market_prices p using(provider,system_code,language,provider_id)
 left join tcg.reference_catalogue_prices b using(provider,system_code,language,provider_id)
 where r.language in ('Japanese','English')
 and ((r.system_code='ONE_PIECE_CARD_GAME' and r.provider in ('Punk Records','Bandai Official'))
   or (r.system_code='DRAGON_BALL_SUPER_FUSION_WORLD' and r.provider='Bandai Official'))
 and (s.release_date is null or s.release_date<=current_date)"""

LAST_RUN_SQL = """select started_at,report from tcg.reference_sync_runs
 where source=$1 order by started_at desc limit 1"""
RECEIPT_SQL = """insert into tcg.reference_sync_runs(source,status,finished_at,sets_loaded,cards_loaded,report)
 values($1,$2,now(),$3,$4,$5::jsonb) returning id"""
WRITTEN_SQL = """select count(*) from tcg.reference_catalogue_prices
 where provider=$1 and system_code=$2 and language='Japanese'
 and provider_id=any($3::text[]) and quotes->0->>'source'=$4 and checked_at=$5"""


def _flag(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in _ON


def enabled() -> bool:
    return _flag(ENABLED_SETTING)


def apply_enabled() -> bool:
    return _flag(APPLY_SETTING)


def expansion_limit() -> int:
    try:
        value = int(os.getenv(LIMIT_SETTING, "").strip())
    except ValueError:
        return DEFAULT_LIMIT
    return min(max(value, 1), MAX_LIMIT)


def rarity_key(value):
    return RARITY.get(normalized(value)) if value not in (None, "") else None


def release_code(system: str, set_name) -> str | None:
    """The one release code printed in a checklist set title (【OP-12】, [FB09]), or None."""
    found = {m[1].upper() + m[2] for m in SYSTEMS[system]["set_code"].finditer(str(set_name or ""))}
    return found.pop() if len(found) == 1 else None


def base_number(system: str, ref) -> str | None:
    """The card number when ``ref`` is the base row of a card printed in its own release."""
    number = str(ref.get("card_number") or "").strip()
    match = SYSTEMS[system]["number"].fullmatch(number)
    if not match or ref.get("provider") not in SYSTEMS[system]["providers"]:
        return None
    expected = number if system == ONE_PIECE else f"{ref.get('set_id')}:{number}"
    if ref.get("provider_id") != expected:
        return None
    if release_code(system, ref.get("set_name")) != match[1] + match[2]:
        return None  # a reprint of another release's card, or an unrecognised release
    return number


def expansion_code(system: str, expansion) -> str | None:
    """The release a CardTrader expansion is, only when its code and title agree."""
    spec = SYSTEMS[system]
    match = spec["expansion_code"].fullmatch(str(expansion.get("code") or "").strip().lower())
    if not match:
        return None
    code = match[1].upper() + match[2]
    name = str(expansion.get("name") or "")
    if spec["expansion_title"] is not None:
        title = spec["expansion_title"].match(name.strip())
        if not title or title[1] + title[2] != code:
            return None  # e.g. code st04 titled "ST-05: ..." on CardTrader: refused
    elif not (name.startswith("Fusion World") or name.startswith("Starter Deck")):
        return None
    return code


def missing(ref) -> bool:
    return (ref.get("language") == "Japanese" and not ref.get("has_detail")
            and not ref.get("has_catalogue")
            and (not ref.get("has_any_catalogue") or ref.get("existing_catalogue_source") == SOURCE))


def english_counterparts(system: str, refs):
    """{(release, number): (english name, rarity key or None)} where the English checklist is unambiguous."""
    grouped = defaultdict(list)
    for ref in refs:
        if ref.get("language") != "English" or ref.get("system_code") != system:
            continue
        number = base_number(system, ref)
        if number:
            grouped[(release_code(system, ref.get("set_name")), number)].append(ref)
    result = {}
    for key, group in grouped.items():
        names = {normalized(html.unescape(r.get("name") or "")) for r in group}
        rarities = {rarity_key(r.get("rarity")) for r in group}
        if len(names) != 1 or "" in names or len(rarities) != 1:
            continue
        raw_rarities = {r.get("rarity") for r in group if r.get("rarity") not in (None, "")}
        rarity = rarities.pop()
        if raw_rarities and rarity is None:
            continue  # a stated rarity we cannot read: not proof of anything
        result[key] = (html.unescape(group[0].get("name") or ""), rarity)
    return result


def base_blueprints(system: str, blueprints, expansion, category_ids):
    """{number: blueprint} for numbers with exactly one base single-card blueprint."""
    spec = SYSTEMS[system]
    found = defaultdict(list)
    for bp in blueprints:
        if (bp.get("expansion_id") != expansion.get("id") or bp.get("category_id") not in category_ids
                or type(bp.get("id")) is not int or bp["id"] <= 0):
            continue
        number = str(_collector_number(bp) or "").strip().upper()
        if not spec["number"].fullmatch(number):
            continue  # suffixed parallels (OP01-001a, FB09-025a) and unnumbered rows
        rarity = normalized((bp.get("fixed_properties") or {}).get(spec["rarity_field"]))
        if rarity in NOT_BASE_RARITIES:
            continue
        found[number].append(bp)
    return {number: group[0] for number, group in found.items() if len(group) == 1}


def match_release(system: str, japanese_refs, english, blueprints, expansion, category_ids, code):
    """{japanese provider_id: (blueprint id, english name)} for one CardTrader release."""
    spec = SYSTEMS[system]
    bases = base_blueprints(system, blueprints, expansion, category_ids)
    by_number = defaultdict(list)
    for ref in japanese_refs:
        number = base_number(system, ref)
        if number and release_code(system, ref.get("set_name")) == code:
            by_number[(ref["provider"], number)].append(ref)
    result = {}
    for (_provider, number), group in by_number.items():
        if len(group) != 1:
            continue  # two base rows for one number in one checklist
        ref = group[0]
        counterpart = english.get((code, number))
        bp = bases.get(number)
        if not counterpart or not bp:
            continue
        english_name, english_rarity = counterpart
        if normalized(bp.get("name")) != normalized(english_name):
            continue
        bp_rarity = rarity_key((bp.get("fixed_properties") or {}).get(spec["rarity_field"]))
        jp_rarity = rarity_key(ref.get("rarity"))
        if ref.get("rarity") not in (None, "") and jp_rarity is None:
            continue
        if system == ONE_PIECE and (jp_rarity is None or jp_rarity != english_rarity
                                    or jp_rarity != bp_rarity):
            continue
        if system == FUSION:
            known = {value for value in (jp_rarity, english_rarity) if value is not None}
            if len(known) > 1 or (known and bp_rarity is not None and known != {bp_rarity}):
                continue
        result[ref["provider_id"]] = (bp["id"], english_name, number)
    claims = defaultdict(set)
    for blueprint_id, _name, number in result.values():
        claims[blueprint_id].add(number)
    return {key: (bp_id, name) for key, (bp_id, name, _n) in result.items() if len(claims[bp_id]) == 1}


def plan_releases(refs, games, categories, expansions, *, previous_cursor=None, limit=DEFAULT_LIMIT):
    """[(cursor, system, code, expansion, category ids, japanese refs)] with something to price."""
    candidates = []
    for system, spec in SYSTEMS.items():
        game_ids = {g.get("id") for g in games if source_normalized(g.get("name")) in spec["game_names"]}
        if len(game_ids) != 1:
            continue
        game_id = game_ids.pop()
        category_ids = {c.get("id") for c in categories if c.get("game_id") == game_id
                        and source_normalized(c.get("name")) in spec["category_names"]}
        if not category_ids:
            continue
        by_code = defaultdict(list)
        for expansion in expansions:
            if expansion.get("game_id") != game_id or type(expansion.get("id")) is not int:
                continue
            code = expansion_code(system, expansion)
            if code:
                by_code[code].append(expansion)
        wanted = defaultdict(list)
        for ref in refs:
            if ref.get("system_code") != system or ref.get("language") != "Japanese":
                continue
            if base_number(system, ref) and missing(ref):
                wanted[release_code(system, ref.get("set_name"))].append(ref)
        for code, group in wanted.items():
            if len(by_code.get(code, [])) != 1:
                continue
            candidates.append((f"{system}:{code}", system, code, by_code[code][0], category_ids, group))
    candidates.sort(key=lambda row: (-len(row[5]), row[0]))
    if previous_cursor:
        index = next((i + 1 for i, row in enumerate(candidates) if row[0] == previous_cursor), 0)
        candidates = candidates[index:] + candidates[:index]
    return candidates[:limit], len(candidates)


def japanese_quote(quote, ref, english_name, observed):
    """The shared CardTrader quote, restated for a Japanese printing priced from Japanese offers."""
    quote = dict(quote)
    quote.update({
        "source": SOURCE,
        "endpoint": "/marketplace/products?expansion_id=...&language=jp",
        "offer_language": "jp",
        "reference_language": "Japanese",
        "physical_language_confirmed": True,
        "physical_valuation_eligible": False,
        "match_basis": MATCH_BASIS,
        "english_counterpart_name": english_name,
        "observed_at": observed.isoformat(),
        "expires_after_days": LIFE.days,
    })
    return quote


async def run_pass(pool, actor, client, fx_provider, *, dry_run=True, limit=DEFAULT_LIMIT,
                   previous_cursor=None, now=None):
    """One bounded pass. Returns a receipt-ready report; never raises for provider errors."""
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError("invalid CardTrader Japanese release batch size")
    observed = now or datetime.now(timezone.utc)
    report = {"source": SOURCE, "revision": REVISION, "dry_run": dry_run,
              "input_cursor": previous_cursor, "cursor": previous_cursor, "provider_calls": 0,
              "provider_failures": 0, "releases_checked": 0, "japanese_missing_examined": 0,
              "exact_printings": 0, "eligible_quotes": 0, "writes_attempted": 0,
              "writes_applied": 0, "inventory_writes": 0, "store_price_writes": 0,
              "by_release": {}, "request_limit": limit, "offer_language": "jp",
              "quote_type": "ACTIVE_ASKING_NOT_SOLD", "scope": "CATALOGUE_ONLY"}
    async with user_connection(pool, actor, str(uuid4())) as connection:
        await require_platform_admin(connection)
        refs = [dict(row) for row in await connection.fetch(READ_SQL)]
    english = {system: english_counterparts(system, refs) for system in SYSTEMS}
    fx_cache = {}
    try:
        report["provider_calls"] += 3
        games, expansions, categories = await asyncio.gather(
            client.list_games(), client.list_expansions(), client.list_categories())
        selected, available = plan_releases(refs, games, categories, expansions,
                                            previous_cursor=previous_cursor, limit=limit)
        report["available_releases"] = available
        for index, (cursor, system, code, expansion, category_ids, group) in enumerate(selected):
            release = {"japanese_missing": len(group), "matched": 0, "quotes": 0, "writes": 0,
                       "with_three_japanese_sellers": 0, "rejection_counts": {}}
            report["by_release"][cursor] = release
            report["japanese_missing_examined"] += len(group)
            try:
                report["provider_calls"] += 2
                blueprints, offers = await asyncio.gather(
                    client.list_blueprints(expansion_id=expansion["id"]),
                    client.list_marketplace_expansion_products(expansion_id=expansion["id"],
                                                               language="jp"))
                if not blueprints or len(blueprints) > 10_000:
                    raise ValueError("invalid blueprint export size")
                matches = match_release(system, group, english[system], blueprints, expansion,
                                        category_ids, code)
                release["matched"] = len(matches)
                report["exact_printings"] += len(matches)
                values, rejections = [], defaultdict(int)
                for ref in group:
                    if ref["provider_id"] not in matches:
                        continue
                    bp_id, english_name = matches[ref["provider_id"]]
                    diagnostics = {}
                    guide = await asking_guide(ref, bp_id, expansion["id"], offers.get(bp_id, []),
                                               fx_provider, observed, fx_cache,
                                               diagnostics=diagnostics, verified_single_blueprint=True,
                                               offer_language="jp")
                    release["with_three_japanese_sellers"] += int(
                        diagnostics.get("qualified_distinct_sellers", 0) >= MIN_SELLERS)
                    for key, value in diagnostics.items():
                        if key != "finish_signatures":
                            rejections[key] += value
                    if not guide:
                        continue
                    quote, minor = guide
                    quote = japanese_quote(quote, ref, english_name, observed)
                    values.append((ref["provider"], ref["system_code"], ref["language"],
                                   ref["provider_id"], json.dumps([quote], ensure_ascii=False), minor,
                                   minor, observed, observed, observed + LIFE, ref["name"],
                                   ref["set_id"], ref["card_number"], ref["set_name"], ref.get("rarity"),
                                   SOURCE, ref.get("image_url"), None))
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
    return report


def due(last, now) -> bool:
    return last is None or last["started_at"] is None or now - last["started_at"] >= RUN_EVERY


async def maintenance_pass(pool, actor, settings, *, client=None, fx_provider=None, now=None):
    """Catalogue-pass hook. Off: returns None and makes no call or read. Never raises (but cancel)."""
    if not enabled():
        return None
    token = getattr(settings, "cardtrader_api_token", None)
    if not token and client is None:
        log.warning("CARDTRADER_JAPANESE_GUIDES_SKIPPED reason=NO_API_TOKEN")
        return {"reason": "NO_API_TOKEN", "writes_applied": 0}
    now = now or datetime.now(timezone.utc)
    try:
        from .database_capacity import operator_bulk_hold_requested
        if operator_bulk_hold_requested():
            log.warning("CARDTRADER_JAPANESE_GUIDES_SKIPPED reason=OPERATOR_BULK_HOLD")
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
        if client is None:
            from .cardtrader_client import CardTraderClient
            client = CardTraderClient(api_token=token, timeout_seconds=30)
        if fx_provider is None:
            from .fx import EcbHistoricalFxProvider
            fx_provider = EcbHistoricalFxProvider(timeout_seconds=6)
        report = await asyncio.wait_for(
            run_pass(pool, actor, client, fx_provider, dry_run=not apply, limit=expansion_limit(),
                     previous_cursor=cursor, now=now),
            timeout=PASS_TIMEOUT_SECONDS)
        status = "INCOMPLETE" if report.get("provider_failures") else "COMPLETE"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = "TIMEOUT" if isinstance(exc, asyncio.TimeoutError) else type(exc).__name__
        log.error("CARDTRADER_JAPANESE_GUIDES_FAILED reason=%s", reason)
        report, status = {"source": SOURCE, "reason": reason, "writes_applied": 0}, "FAILED"
    try:
        async with user_connection(pool, actor, str(uuid4())) as connection:
            await require_platform_admin(connection)
            await connection.fetchval(RECEIPT_SQL, JOB, status, report.get("releases_checked", 0),
                                      report.get("writes_applied", 0),
                                      json.dumps(report, ensure_ascii=False, default=str))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("CARDTRADER_JAPANESE_GUIDES_RECEIPT_FAILED %s", type(exc).__name__)
    log.warning("CARDTRADER_JAPANESE_GUIDES %s", json.dumps(
        {k: report.get(k) for k in ("dry_run", "releases_checked", "exact_printings",
                                    "eligible_quotes", "writes_applied", "provider_failures", "reason")},
        sort_keys=True))
    return report
