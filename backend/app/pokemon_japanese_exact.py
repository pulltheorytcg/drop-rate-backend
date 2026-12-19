"""Japanese Pokémon printings tied to their own Cardmarket product through CardTrader's IDs.

Why (owner, 19 Dec 2026: "90% of pricing on everything"): 13,361 Japanese Pokémon printings,
9,821 priced, all through TCGdex. TCGdex names no Cardmarket product for whole recent Japanese
releases (Black Bolt, White Flare, Mega Brave, Inferno X, Nihil Zero...). CardTrader's export
of a Japanese expansion lists, per printing, its collector number, printed total ("037/086"),
print language and Cardmarket product IDs. This module ties one Japanese library printing to one
CardTrader printing and takes its one Cardmarket product. English printings are not touched
(``pokemon_cardtrader_market.py`` handles those, "Japanese never").

A printing is linked only when every check holds; anything else stays blank with a counted
reason (``REASONS``):

* our set code (TCGdex ``set_id``, "SV11B") equals the code of exactly one CardTrader Pokémon
  expansion (game 5), and none of that expansion's singles states a print language other than
  Japanese; the printing's own CardTrader blueprint states Japanese;
* our printing id is ``<set>-<number>`` and its card number reads "<number>/<printed total>";
  the library holds one printing of that number in the set and CardTrader holds one single of
  that number in the expansion (a mirror, master ball or other parallel of the number makes two,
  so neither is linked), and both say the same printed total;
* the CardTrader printing names exactly one Cardmarket product; that product is a Pokémon single
  in today's Cardmarket product file (game 6, as ``sealed_market.GAMES``) and its card name equals
  CardTrader's;
* the product's Cardmarket expansion is one Cardmarket itself marks Japanese: every sealed
  product of it says "JP" / "Japanese" ("Black Bolt JP Booster Box"). It is never used when any
  product of it is stored for an English printing (``region_evidence``). TCGdex is NOT taken as
  evidence of an expansion's language: on 19 Dec 2026 TCGdex named Simplified Chinese products
  (Cardmarket expansion 6603) for the Japanese 30th Celebration printings (M6a);
* the product is held by no other printing, in any language (a share would also be blocked by
  the database trigger of 20261204150000_cardmarket_shared_product_blocks.sql), and no two
  printings are linked to it here; where TCGdex already names a product for the printing, it is
  the same product.

The guide is Cardmarket's current trend (and trend-holo when positive), stored in
``tcg.reference_catalogue_prices`` like the English exact guides, marked
``physical_valuation_eligible=false`` and ``reference_language='Japanese'``. The one market price
reads it only behind ``TCG_EXACT_ID_QUOTES_POKEMON_JP`` (``market_price.pokemon_jp_exact_enabled``),
by the same finish rule as English (``market_price.pokemon_exact_guide``): a Normal row takes the
trend, a Holofoil row only when Cardmarket prices one version, a reverse never.

The CardTrader export is read once a week (one request per tied expansion, about 90, paced
0.35 s) and kept in private storage (``job-state/exact-printings-pokemon-tcg-japanese``); a failed
read keeps the stored copy for up to 30 days, and with neither nothing is written, so existing
guides are untouched (they lapse on their own one-day expiry).

Switch: ``TCG_EXACT_ID_QUOTES_POKEMON_JP`` (default off): off, nothing is fetched, linked, stored
or counted. Sources and terms relied on: CardTrader API v2
(https://www.cardtrader.com/docs/api/full/reference, our own account token) and Cardmarket's
public product catalogue files (https://downloads.s3.cardmarket.com/productCatalog/), both
already used by this service.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from . import market_price
from .pokemon_catalogue_market import normalized, product_card_name

log = logging.getLogger(__name__)

BASIS = market_price.POKEMON_JP_EXACT_BASIS
SOURCE = market_price.POKEMON_GUIDE_SOURCE
STATE = "POKEMON_TCG_JAPANESE"   # job-state/exact-printings-pokemon-tcg-japanese
CARDTRADER_GAME = 5
CARDMARKET_SINGLE = (51, "Pokémon Single")
SINGLE_CATEGORY_NAMES = {"pokemon single", "pokemon singles", "pokemon single card",
                         "pokemon single cards", "single card", "single cards"}
JAPANESE_MARK = re.compile(r"\b(?:JP|JPN|Japanese)\b", re.I)
PACE_SECONDS = 0.35
MAX_EXPANSIONS = 400
MAX_BLUEPRINTS = 60_000
REASONS = (
    "set_not_tied", "set_ties_to_several_expansions", "cardtrader_export_missing",
    "expansion_not_japanese", "printing_id_not_understood", "no_printed_total",
    "several_printings_of_one_number", "no_cardtrader_printing", "several_cardtrader_printings",
    "printed_total_differs", "blueprint_not_japanese", "invalid_cardtrader_row",
    "cardmarket_ids_not_one", "product_not_in_cardmarket_file", "cardmarket_expansion_not_japanese",
    "cardmarket_name_differs", "tcgdex_names_another_product", "cardmarket_product_held_elsewhere",
    "cardmarket_product_shared",
)


def enabled() -> bool:
    return market_price.pokemon_jp_exact_enabled()


def _int(value) -> int | None:
    text = str(value or "").strip()
    return int(text) if re.fullmatch(r"\d{1,4}", text) else None


def our_number(ref) -> tuple[str, int | None, int | None]:
    """(reason or "", number, printed total) of a library printing."""
    first, slash, total = str(ref.get("card_number") or "").partition("/")
    number = _int(first)
    if number is None or str(ref.get("provider_id")) != f"{ref.get('set_id')}-{first}":
        return "printing_id_not_understood", None, None
    if not slash or _int(total) is None:
        return "no_printed_total", number, None
    return "", number, _int(total)


def reduce_blueprints(rows, expansion_id: int, single_categories) -> list[list]:
    """[expansion, blueprint id, name, number, printed total, [cardmarket ids] or None, language].

    Only singles of this expansion. ``None`` ids: the row's IDs are not all plain positive numbers.
    Language: the blueprint's stated default print language ("" when it states none), or "*" when
    it states a language but offers English too.
    """
    output = []
    for row in rows if isinstance(rows, list) else []:
        if (not isinstance(row, dict) or row.get("expansion_id") != expansion_id
                or row.get("category_id") not in single_categories):
            continue
        properties = row.get("fixed_properties") if isinstance(row.get("fixed_properties"), dict) else {}
        number = _int(properties.get("collector_number"))
        printed = re.search(r"(\d{1,4})\s*/\s*(\d{1,4})\s*$", str(row.get("version") or "").split("|")[-1])
        total = int(printed[2]) if printed and int(printed[1]) == number else None
        ids = row.get("card_market_ids")
        if not isinstance(ids, list) or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in ids):
            ids = None
        language = ""
        for editable in row.get("editable_properties") if isinstance(row.get("editable_properties"), list) else []:
            if isinstance(editable, dict) and editable.get("name") == "pokemon_language":
                values = editable.get("possible_values") if isinstance(editable.get("possible_values"), list) else []
                language = str(editable.get("default_value") or "")[:8]
                if "en" in values:
                    language = "*"
        blueprint = row.get("id") if type(row.get("id")) is int else None
        output.append([expansion_id, blueprint, str(row.get("name") or "")[:300],
                       number, total, ids[:6] if ids is not None else None, language])
    return output


def region_evidence(singles, packaging, held) -> dict[int, str]:
    """{Cardmarket expansion: "Japanese"} for Pokémon expansions Cardmarket marks Japanese.

    ``held``: {product id: {(language, provider id, source)}} stored for library printings.
    Japanese: every sealed product of the expansion is marked JP/Japanese by Cardmarket (an
    expansion with no sealed product is not classified). Never when a product of it is stored for
    an English printing.
    """
    marked, plain = Counter(), Counter()
    for product in packaging.values() if isinstance(packaging, dict) else packaging:
        expansion = product.get("idExpansion")
        if type(expansion) is int and expansion > 0:
            (marked if JAPANESE_MARK.search(str(product.get("name") or "")) else plain)[expansion] += 1
    japanese = {expansion for expansion in marked if not plain[expansion]}
    english = set()
    for product_id, holders in held.items():
        product = singles.get(str(product_id))
        if not product:
            continue
        if any(language == "English" for language, _, _ in holders):
            english.add(product.get("idExpansion"))
    return {expansion: "Japanese" for expansion in japanese - english}


def link_japanese(references, expansions, blueprints, singles, regions, held=None):
    """({provider_id: link}, report). Pure: no I/O.

    ``expansions``: {CardTrader expansion id: code} for game 5. ``blueprints``: reduce_blueprints
    rows. ``singles``: Cardmarket's single products by ID. ``regions``: region_evidence().
    ``held``: as in region_evidence (TCGdex's own product for the printing is in it).
    """
    held = held or {}
    by_code = defaultdict(set)
    for expansion_id, code in expansions.items():
        if code:
            by_code[str(code).casefold()].add(int(expansion_id))
    theirs = defaultdict(lambda: defaultdict(list))
    exported, stated = set(), defaultdict(set)
    for row in blueprints:
        expansion, _, _, number, _, _, language = row
        exported.add(expansion)
        stated[expansion].add(language)
        theirs[expansion][number].append(row)
    named = defaultdict(set)  # the printing's own TCGdex Cardmarket products
    for product_id, holders in held.items():
        for language, provider_id, source in holders:
            if language == "Japanese" and str(source).startswith("TCGDEX_"):
                named[provider_id].add(str(product_id))
    reasons, per_set, candidates = Counter(), Counter(), {}
    sets = defaultdict(list)
    for ref in references:
        if (ref.get("provider"), ref.get("system_code"), ref.get("language")) == ("TCGdex", "POKEMON_TCG", "Japanese"):
            sets[str(ref.get("set_id") or "")].append(ref)
    for set_id, refs in sets.items():
        tied = by_code.get(set_id.casefold(), set())
        if len(tied) != 1:
            reasons["set_not_tied" if not tied else "set_ties_to_several_expansions"] += len(refs)
            continue
        expansion = next(iter(tied))
        if expansion not in exported:
            reasons["cardtrader_export_missing"] += len(refs)
            continue
        if stated[expansion] - {"jp", ""}:
            reasons["expansion_not_japanese"] += len(refs)
            continue
        numbered = defaultdict(list)
        for ref in refs:
            reason, number, total = our_number(ref)
            if reason == "printing_id_not_understood":
                reasons[reason] += 1
            else:
                numbered[number].append((ref, reason, total))
        for number, mine in numbered.items():
            if len(mine) != 1:
                reasons["several_printings_of_one_number"] += len(mine)
                continue
            ref, reason, total = mine[0]
            outcome, link = _one(ref, reason, total, theirs[expansion].get(number, []), singles, regions, named, held)
            if outcome:
                reasons[outcome] += 1
            else:
                candidates[ref["provider_id"]] = dict(link, set_id=set_id, cardtrader_expansion_id=expansion)
    holders = Counter(link["product_id"] for link in candidates.values())
    links = {}
    for key, link in candidates.items():
        if holders[link["product_id"]] == 1:
            links[key] = link
            per_set[link["set_id"]] += 1
        else:
            reasons["cardmarket_product_shared"] += 1
    return links, {"linked": len(links), "by_set": dict(sorted(per_set.items())),
                   "not_linked": dict(sorted(reasons.items()))}


def _one(ref, reason, total, found, singles, regions, named, held):
    if reason:
        return reason, None
    if not found:
        return "no_cardtrader_printing", None
    if len(found) != 1:
        return "several_cardtrader_printings", None
    _, blueprint, name, _, their_total, ids, language = found[0]
    if their_total != total:
        return "printed_total_differs", None
    if language != "jp":
        return "blueprint_not_japanese", None
    if ids is None or blueprint is None:
        return "invalid_cardtrader_row", None
    if len(ids) != 1:
        return "cardmarket_ids_not_one", None
    product_id = str(ids[0])
    product = singles.get(product_id)
    if (not product or (product.get("idCategory"), product.get("categoryName")) != CARDMARKET_SINGLE
            or str(product.get("idProduct")) != product_id):
        return "product_not_in_cardmarket_file", None
    if regions.get(product.get("idExpansion")) != "Japanese":
        return "cardmarket_expansion_not_japanese", None
    if not normalized(name) or normalized(product_card_name(product)) != normalized(name):
        return "cardmarket_name_differs", None
    own = named.get(ref["provider_id"], set())
    if own and own != {product_id}:
        return "tcgdex_names_another_product", None
    if {(language, provider_id) for language, provider_id, _ in held.get(product_id, ())} - {("Japanese", ref["provider_id"])}:
        return "cardmarket_product_held_elsewhere", None
    return None, {"product_id": product_id, "product": product, "cardtrader_blueprint_id": blueprint,
                  "cardtrader_name": name, "printed_total": total}


def quotes_for(ref, link, price, observed, conversion) -> list[dict]:
    """The printing's guide from its exact product: trend, and trend-holo when positive."""
    product = link["product"]
    if (not isinstance(price, dict) or price.get("idCategory") != CARDMARKET_SINGLE[0]
            or str(price.get("idProduct")) != link["product_id"]):
        return []
    quotes = []
    for field, finish in (("trend", "Printing guide"), ("trend-holo", "Alternative foil guide")):
        value = price.get(field)
        try:
            if value is None or isinstance(value, bool):
                continue
            euro = int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if not 0 < euro <= 1_000_000_000:
                continue
            gbp = int((Decimal(euro) * conversion.rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if gbp <= 0:
                continue
        except (ValueError, TypeError, ArithmeticError):
            continue
        quotes.append({
            "source": SOURCE, "product_id": link["product_id"], "expansion_id": product["idExpansion"],
            "source_field": field, "finish": finish, "original_currency": "EUR", "original_minor": euro,
            "price_gbp_minor": gbp, "observed_at": observed.isoformat(),
            "valuation_role": "MIXED_NON_ENGLISH_REFERENCE", "physical_language_confirmed": False,
            "condition_specific": False, "physical_valuation_eligible": False,
            "reference_language": "Japanese", "match_basis": BASIS,
            "mapping_source": "CARDTRADER", "cardtrader_blueprint_id": link["cardtrader_blueprint_id"],
            "cardtrader_expansion_id": link["cardtrader_expansion_id"],
            "cardtrader_name": link["cardtrader_name"], "printed_total": link["printed_total"],
            "collector_number_supplied_by_marketplace": False,
            "reference_printing_id": ref["provider_id"],
            "reference_identity": {key: ref[key] for key in ("name", "set_id", "card_number", "set_name")},
            "fx_rate_to_gbp": str(conversion.rate), "fx_source": conversion.source,
            "fx_effective_at": conversion.effective_at.isoformat(),
            "fx_retrieved_at": conversion.retrieved_at.isoformat()})
    # Without a positive trend the printing has no price of its own here.
    return quotes if any(q["source_field"] == "trend" for q in quotes) else []


# ------------------------------------------------------------------ CardTrader export, stored
async def fetch_printings(client, codes, *, sleep=asyncio.sleep) -> dict:
    """{"expansions": {id: code}, "blueprints": [...]}: every game-5 code, singles of tied codes."""
    rows = [row for row in await client.list_expansions()
            if isinstance(row, dict) and row.get("game_id") == CARDTRADER_GAME
            and type(row.get("id")) is int and row["id"] > 0]
    if not rows:
        raise ValueError("Unexpected CardTrader expansion list")
    categories = {c["id"] for c in await client.list_categories(game_id=CARDTRADER_GAME)
                  if isinstance(c, dict) and c.get("game_id") == CARDTRADER_GAME and type(c.get("id")) is int
                  and " ".join(str(c.get("name") or "").replace("é", "e").casefold().split()) in SINGLE_CATEGORY_NAMES}
    if not categories:
        raise ValueError("Single-card categories unavailable")
    wanted = {str(code).casefold() for code in codes}
    tied = [row for row in rows if str(row.get("code") or "").casefold() in wanted]
    if len(tied) > MAX_EXPANSIONS:
        raise ValueError("Too many CardTrader expansions")
    blueprints = []
    for row in tied:
        blueprints.extend(reduce_blueprints(await client.list_blueprints(expansion_id=row["id"]), row["id"], categories))
        if len(blueprints) > MAX_BLUEPRINTS:
            raise ValueError("CardTrader export exceeds limit")
        await sleep(PACE_SECONDS)
    if not blueprints:
        raise ValueError("Empty CardTrader export")
    return {"expansions": {str(row["id"]): str(row.get("code") or "")[:40] for row in rows}, "blueprints": blueprints}


# ------------------------------------------------------------------ refresh (switch on only)
READ_SQL = """select r.provider, r.system_code, r.language, r.provider_id, r.name, r.set_id, r.card_number,
       s.name as set_name
  from tcg.reference_cards r join tcg.reference_sets s using (provider, system_code, language, set_id)
 where r.provider = 'TCGdex' and r.system_code = 'POKEMON_TCG' and r.language = 'Japanese'"""
# Every Cardmarket product stored for a Pokémon printing, priced or not, in either table.
HELD_SQL = """select q->>'product_id' as product_id, p.language, p.provider_id, q->>'source' as source
  from tcg.reference_market_prices p cross join lateral jsonb_array_elements(p.quotes) q
 where p.system_code = 'POKEMON_TCG' and jsonb_typeof(p.quotes) = 'array'
   and q->>'source' like '%CARDMARKET%' and q->>'product_id' ~ '^[1-9][0-9]*$'
union
select q->>'product_id', c.language, c.provider_id, q->>'source'
  from tcg.reference_catalogue_prices c cross join lateral jsonb_array_elements(c.quotes) q
 where c.system_code = 'POKEMON_TCG' and jsonb_typeof(c.quotes) = 'array'
   and q->>'source' like '%CARDMARKET%' and q->>'product_id' ~ '^[1-9][0-9]*$'
   and coalesce(q->>'match_basis', '') <> '""" + BASIS + "'"
# Replaces only a lapsed or empty row, or one this module wrote; never another source's live guide.
WRITE_SQL = """insert into tcg.reference_catalogue_prices
 (provider, system_code, language, provider_id, quotes, market_value_minor, market_value_high_minor,
  pricing_updated_at, checked_at, expires_at)
 select $1, $2, $3, $4, $5::jsonb, $6, $7, $8, $9, $10
   from tcg.reference_cards r join tcg.reference_sets s using (provider, system_code, language, set_id)
  where r.provider = $1 and r.system_code = $2 and r.language = $3 and r.provider_id = $4
    and r.name = $11 and r.set_id = $12 and r.card_number = $13 and s.name = $14
 on conflict (provider, system_code, language, provider_id) do update set
   quotes = excluded.quotes, market_value_minor = excluded.market_value_minor,
   market_value_high_minor = excluded.market_value_high_minor,
   pricing_updated_at = excluded.pricing_updated_at, checked_at = excluded.checked_at,
   expires_at = excluded.expires_at
 where tcg.reference_catalogue_prices.checked_at <= excluded.checked_at
   and (tcg.reference_catalogue_prices.expires_at <= now()
        or tcg.reference_catalogue_prices.market_value_minor is null
        or tcg.reference_catalogue_prices.quotes->0->>'match_basis' = '""" + BASIS + "')"


def held_products(rows) -> dict[str, set]:
    held = defaultdict(set)
    for row in rows:
        held[str(row["product_id"])].add((row["language"], row["provider_id"], row["source"]))
    return held


def write_values(references, links, prices, observed, conversion, now) -> list[tuple]:
    values = []
    for ref in references:
        link = links.get(ref["provider_id"])
        if not link:
            continue
        quotes = quotes_for(ref, link, prices.get(link["product_id"]), observed, conversion)
        if not quotes:
            continue
        amounts = [q["price_gbp_minor"] for q in quotes]
        values.append((ref["provider"], ref["system_code"], ref["language"], ref["provider_id"],
                       json.dumps(quotes), min(amounts), max(amounts), observed, now, now + timedelta(days=1),
                       ref["name"], ref["set_id"], ref["card_number"], ref["set_name"]))
    return values


async def refresh(pool, actor, client, *, singles, packaging, prices, observed, conversion,
                  storage=None, now=None, sleep=asyncio.sleep, dry_run=False) -> dict:
    """Link, then store the guides of linked printings. Never raises: off or failed, nothing is written."""
    if not enabled():
        return {"status": "DISABLED"}
    from .db import user_connection
    from .exact_printing_guides import printings_for
    now = now or datetime.now(timezone.utc)
    try:
        async with user_connection(pool, actor, f"pokemon-jp-exact-read:{uuid4()}", readonly_snapshot=True) as connection:
            references = [dict(r) for r in await connection.fetch(READ_SQL)]
            held = held_products(await connection.fetch(HELD_SQL))
        if storage is None:
            from .object_storage import configured_object_storage
            try:
                storage = configured_object_storage()
            except Exception as exc:
                log.error("POKEMON_JP_EXACT_STORAGE_UNAVAILABLE %s", type(exc).__name__)
        codes = sorted({r["set_id"] for r in references})
        printings, status = await printings_for(
            STATE, storage=storage, client=client, now=now, sleep=sleep,
            fetch=lambda c, s, sleep: fetch_printings(c, codes, sleep=sleep))
        if printings is None:
            return {"status": status, "written": 0}
        links, report = link_japanese(references, printings["expansions"], printings["blueprints"],
                                      singles, region_evidence(singles, packaging, held), held)
        values = write_values(references, links, prices, observed, conversion, now)
        report.update(status=status, priced=len(values), written=0)
        if not dry_run:
            for start in range(0, len(values), 100):
                async with user_connection(pool, actor, f"pokemon-jp-exact-write:{uuid4()}") as connection:
                    await connection.executemany(WRITE_SQL, values[start:start + 100])
                report["written"] += len(values[start:start + 100])
        return report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.error("POKEMON_JP_EXACT_FAILED %s", type(exc).__name__)
        return {"status": "FAILED", "reason": type(exc).__name__}
