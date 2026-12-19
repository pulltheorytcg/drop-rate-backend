"""One Piece and Fusion World Cardmarket guides by exact printing, through CardTrader's IDs.

Why (owner, 19 Dec 2026: "90% of pricing on everything"): on 19 Dec the price rule could use
45.8% of English and 0.1% of Japanese One Piece printings, 16.3% of English and 0% of Japanese
Fusion World printings. Cardmarket's daily files name a base card and its alternate art
identically, and list the Japanese / Asia-region print as its own product without saying which
printing it is. The older adapters therefore price a card only when its name and number are
unique in a release, and leave parallels, most starter decks and the newest sets out.

CardTrader's official product export (``/blueprints/export?expansion_id=``) describes each
printing (collector number with a suffix for other versions, rarity, version text, languages)
and lists its Cardmarket product IDs: one in the English expansion and, where Cardmarket has
one, another in the Japanese / Asia-region expansion. This module ties one library printing to
one CardTrader printing and takes the Cardmarket product of the printing's own language.

A printing is linked only when every check holds; anything else stays unpriced:

* its set names exactly one release code ("[OP-01]", "【OP-01】", "[FB01]", or a two-release
  booster "[OP15-EB04]"), and exactly one CardTrader expansion carries each code;
* for the card number in that release, the library and CardTrader each hold exactly one base
  printing with the same rarity, and/or exactly one other printing (one parallel, or the one
  reprint of a premium booster). Two or more other printings (alternate art plus manga, say)
  are never told apart by order or suffix. An event version (pre-release stamp, winner, judge,
  promo, signed, serial numbered) is never taken for a parallel;
* CardTrader offers the printing in the language wanted;
* exactly one of the printing's Cardmarket IDs is a single of the same game in an expansion of
  that language: English = Cardmarket sells that expansion's boosters or decks without a
  region marker; Japanese = every booster or deck of the expansion is marked "Non-English",
  "Japanese" or "Asia Region Legal". A Japanese printing never takes an English product, and
  an expansion sold in both forms is never used for a Japanese printing;
* where CardTrader lists no Japanese product for a Japanese base printing (starter decks and
  some extra boosters), the Japanese product is taken from Cardmarket itself, only when: the
  printing's English product sits in an English expansion whose boosters or decks Cardmarket
  also sells, under the same product names, in exactly one Japanese expansion; that Japanese
  expansion holds exactly one single with the card's number; and neither the library nor
  CardTrader knows another printing of that number in the release;
* Cardmarket's own name and number for that product equal the card's (the English name is
  compared for English printings and, through the library's English rows of the same card
  number, for Japanese ones);
* no Cardmarket product is claimed by two library rows.

Where an older adapter already links the printing, both must name the same product or the
printing is not priced. No CardTrader price, offer or picture is read. The guide is
Cardmarket's current trend only (no 30-day fallback), stored with
``physical_valuation_eligible=false`` so stock valuation paths do not change; the one market
price accepts it only behind ``TCG_EXACT_PRINTING_PRICE_ENABLED`` (``market_price.py``).

The export is one request per expansion (about 100 for One Piece, 60 for Fusion World), so
the reduced list is kept in private storage (``job-state/exact-printings-<game>``, gzip) and
read again at most weekly. A failed refresh keeps the stored list for up to 30 days.

Switch: ``TCG_EXACT_PRINTING_GUIDES_ENABLED`` (default off). Sources and terms relied on:
CardTrader API v2 (https://www.cardtrader.com/docs/api/full/reference, token of our own
account) and Cardmarket's public product catalogue files
(https://downloads.s3.cardmarket.com/productCatalog/), both already used by this service.
"""
from __future__ import annotations

import asyncio
import gzip
import html
import json
import logging
import os
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

log = logging.getLogger(__name__)

BASIS = "CARDTRADER_EXACT_PRINTING_CARDMARKET_ID"
SETTING = "TCG_EXACT_PRINTING_GUIDES_ENABLED"
SOURCE = "CARDMARKET_BULK_SINGLES"
ONE_PIECE = "ONE_PIECE_CARD_GAME"
FUSION = "DRAGON_BALL_SUPER_FUSION_WORLD"
REGION = re.compile(r"\((Non-English|Japanese|Asia Region Legal?)\)\s*$", re.I)
# A version made for an event or a product, never the release's own parallel.
EVENT = re.compile(r"stamp|pre-?release|winner|judge|signed|serial|champion|tournament|anniversary"
                   r"|sleeve|errata|promo|demo|jump|pack|deck|gift|limited|store|finalist", re.I)
RARITY = {"l": "leader", "leader": "leader", "c": "common", "common": "common",
          "uc": "uncommon", "uncommon": "uncommon", "r": "rare", "rare": "rare",
          "sr": "superrare", "superrare": "superrare", "sec": "secretrare", "secretrare": "secretrare",
          "scr": "secretrare"}
BASE_RARITIES = frozenset(RARITY.values())
LANGUAGE = {"English": "en", "Japanese": "jp"}
GAMES = {
    ONE_PIECE: {
        "cardtrader_game": 15, "category": (1621, "One Piece Single"), "prefixes": ("OP", "EB", "ST", "PRB"),
        "packaging": frozenset({"One Piece Booster", "One Piece Booster Boxes", "One Piece Preconstructed Decks"}),
        "number": r"(?:OP|EB|ST|PRB)\d{2}-\d{3}",
        "product": re.compile(r"(.+) \(\s*((?:OP|EB|ST|PRB)\d{2}-\d{3})\s*\)"),
        "rarity": "onepiece_rarity", "language": "onepiece_language", "rarity_required": True,
        "fields": (("trend", {"English": "Printing guide", "Japanese": "Non-English regional printing guide"}),),
    },
    FUSION: {
        "cardtrader_game": 9, "category": (1049, "Dragon Ball Super Singles"), "prefixes": ("FB", "FS", "SB", "ST"),
        "packaging": frozenset({"Dragon Ball Super Boosters", "Dragon Ball Super Booster Boxes",
                                "Dragon Ball Super Starter Decks"}),
        "number": r"(?:FB|SB|ST)\d{2}-\d{3}|FS\d{2}-\d{2}",
        "product": re.compile(r"(.+?)(?: // .+)? \(\s*((?:FB|SB|ST)\d{2}-\d{3}|FS\d{2}-\d{2})\s*\) \[Fusion World\]"),
        "rarity": "dragonball_rarity", "language": "dragonball_language", "rarity_required": False,
        "fields": (("trend", {"English": "Normal", "Japanese": "Normal"}),
                   ("trend-foil", {"English": "Holofoil", "Japanese": "Holofoil"})),
    },
}
REFRESH_AFTER = timedelta(days=7)
USABLE_FOR = timedelta(days=30)
PACE_SECONDS = 0.35
MAX_EXPANSIONS = 400
MAX_BLUEPRINTS = 60_000
SCHEMA = 1


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def normalized(value) -> str:
    text = unicodedata.normalize("NFKD", html.unescape(str(value or "")).casefold())
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in text if not unicodedata.combining(c)))


def set_codes(system_code: str, set_name) -> tuple[str, ...]:
    """The release codes a set name ends with: ("OP01",), ("OP15", "EB04"), or ()."""
    bracket = re.search(r"[\[【]\s*([A-Za-z0-9-]+)\s*[\]】]\s*$", str(set_name or ""))
    if not bracket:
        return ()
    one = r"(?:%s)-?\d{2}" % "|".join(GAMES[system_code]["prefixes"])
    match = re.fullmatch(rf"({one})(?:-({one}))?", bracket[1].upper())
    if not match:
        return ()
    codes = tuple(code.replace("-", "") for code in match.groups() if code)
    # A two-release booster holds two different kinds of release, never a range of one kind.
    if len(codes) == 2 and re.sub(r"\d", "", codes[0]) == re.sub(r"\d", "", codes[1]):
        return ()
    return codes


def expansion_code(system_code: str, value) -> str | None:
    match = re.fullmatch(r"([a-z]+)-?(\d{1,2})", str(value or "").strip().casefold())
    if not match or match[1].upper() not in GAMES[system_code]["prefixes"]:
        return None
    return match[1].upper() + match[2].zfill(2)


def reduce_blueprints(system_code: str, blueprints) -> list[list]:
    """[expansion_id, name, collector_number, rarity, version, [cardmarket ids], [languages]]."""
    game = GAMES[system_code]
    output = []
    for row in blueprints:
        if not isinstance(row, dict):
            continue
        properties = row.get("fixed_properties")
        properties = properties if isinstance(properties, dict) else {}
        expansion, name = row.get("expansion_id"), row.get("name")
        number = str(properties.get("collector_number") or "").strip()
        if (not isinstance(expansion, int) or isinstance(expansion, bool) or not isinstance(name, str)
                or not re.fullmatch(rf"(?:{game['number']})[a-z]{{0,3}}", number)):
            continue
        ids = row.get("card_market_ids")
        # Any ID that is not a plain positive number makes the whole printing unusable.
        if not isinstance(ids, list) or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in ids):
            ids = []
        languages = []
        for editable in row.get("editable_properties") if isinstance(row.get("editable_properties"), list) else []:
            if isinstance(editable, dict) and editable.get("name") == game["language"]:
                values = editable.get("possible_values")
                languages = [str(v) for v in values if isinstance(v, str)][:16] if isinstance(values, list) else []
        output.append([expansion, name[:300], number, str(properties.get(game["rarity"]) or "")[:80],
                       str(row.get("version") or "")[:200], ids[:6], languages])
    return output


def expansion_regions(system_code: str, packaging) -> dict[int, str]:
    """{Cardmarket expansion: "English" | "Japanese"} from how its boosters and decks are sold.

    Japanese: every booster, box or deck carries a region marker. English: at least one is sold
    without a marker (an expansion sold in both forms is English only, as the older adapters
    read it). An expansion with no booster or deck product is not classified.
    """
    marked, plain = Counter(), Counter()
    for product in packaging.values() if isinstance(packaging, dict) else packaging:
        expansion = product.get("idExpansion")
        if (product.get("categoryName") not in GAMES[system_code]["packaging"]
                or type(expansion) is not int or expansion <= 0):
            continue
        (marked if REGION.search(str(product.get("name") or "")) else plain)[expansion] += 1
    regions = {expansion: "English" for expansion in plain}
    regions.update({expansion: "Japanese" for expansion in marked if not plain[expansion]})
    return regions


def regional_twins(system_code: str, packaging, regions) -> dict[int, int]:
    """{English Cardmarket expansion: its Japanese expansion}, by identical booster/deck names.

    "Memorial Collection Booster Box" and "Memorial Collection Booster Box (Non-English)" name
    one release sold in two regions. A pair counts only when every shared name points the same
    way and neither expansion pairs with a second one.
    """
    plain, marked = defaultdict(set), defaultdict(set)
    for product in packaging.values() if isinstance(packaging, dict) else packaging:
        expansion = product.get("idExpansion")
        if product.get("categoryName") not in GAMES[system_code]["packaging"] or expansion not in regions:
            continue
        name = str(product.get("name") or "")
        region = REGION.search(name)
        key = normalized(name[:region.start()] if region else name)
        if key:
            (marked if region else plain)[key].add(expansion)
    forward, backward = defaultdict(set), defaultdict(set)
    for key, japanese in marked.items():
        for english in plain.get(key, ()):
            for expansion in japanese:
                forward[english].add(expansion)
                backward[expansion].add(english)
    return {english: next(iter(japanese)) for english, japanese in forward.items()
            if len(japanese) == 1 and backward[next(iter(japanese))] == {english}
            and regions.get(english) == "English" and regions.get(next(iter(japanese))) == "Japanese"}


def _local_id(ref) -> str:
    """The printing id without the Fusion World "set:" prefix."""
    provider_id, set_id = str(ref.get("provider_id") or ""), str(ref.get("set_id") or "")
    return provider_id[len(set_id) + 1:] if provider_id.startswith(set_id + ":") else provider_id


def _their_kind(rarity: str, suffix: str, version: str) -> str:
    key = normalized(rarity)
    if not suffix and key in BASE_RARITIES and normalized(version) in {"", key}:
        return "base"
    return "event" if EVENT.search(version) or key in {"promo", "don"} else "other"


def exact_links(system_code, references, blueprints, expansions, singles, packaging):
    """({(provider, language, provider_id): link}, report) for one game.

    ``references``: library rows with set_name. ``blueprints``: ``reduce_blueprints`` output.
    ``expansions``: {CardTrader expansion id: code}. ``singles`` / ``packaging``: Cardmarket's
    product files by product ID.
    """
    game = GAMES[system_code]
    by_code = defaultdict(set)
    for expansion_id, code in expansions.items():
        parsed = expansion_code(system_code, code)
        if parsed:
            by_code[parsed].add(int(expansion_id))
    theirs = defaultdict(list)
    for expansion, name, number, rarity, version, ids, languages in blueprints:
        match = re.fullmatch(rf"({game['number']})([a-z]{{0,3}})", str(number))
        if match:
            theirs[(expansion, match[1])].append(
                {"name": name, "rarity": rarity, "version": version, "ids": ids, "languages": languages,
                 "kind": _their_kind(rarity, match[2], version), "expansion": expansion})
    regions = expansion_regions(system_code, packaging)
    twins = regional_twins(system_code, packaging, regions)
    by_number = defaultdict(list)  # (Cardmarket expansion, card number) -> every single with it
    for product in singles.values():
        name = game["product"].fullmatch(str(product.get("name") or ""))
        if name and (product.get("idCategory"), product.get("categoryName")) == game["category"]:
            by_number[(product.get("idExpansion"), name[2])].append(product)
    english_names = defaultdict(set)  # card number -> the card's English names in the library
    groups = defaultdict(list)
    for ref in references:
        if ref.get("system_code") != system_code or ref.get("language") not in LANGUAGE:
            continue
        codes = set_codes(system_code, ref.get("set_name"))
        groups[(ref.get("provider"), ref["language"], ref.get("set_id"), ref.get("card_number"), codes)].append(ref)
        if ref["language"] == "English":
            english_names[str(ref.get("card_number") or "")].add(normalized(ref.get("name")))
    # Releases that one region sold together and the other apart ("[OP15-EB04]" beside the
    # Japanese "【EB-04】"): CardTrader files the smaller release's cards under the joint one.
    joint = defaultdict(set)
    for *_, codes in groups:
        if len(codes) == 2 and all(len(by_code.get(code, ())) == 1 for code in codes):
            for code in codes:
                joint[code].update(next(iter(by_code[other])) for other in codes)
    reasons = defaultdict(Counter)
    candidates = {}
    for (provider, language, _, number, codes), refs in groups.items():
        number = str(number or "")
        tied = [next(iter(by_code[code])) for code in codes if len(by_code.get(code, ())) == 1]
        if not codes or len(tied) != len(codes) or not re.fullmatch(game["number"], number):
            reasons[language]["set_not_tied"] += len(refs)
            continue
        found = [row for expansion in tied for row in theirs.get((expansion, number), [])]
        if not found and len(codes) == 1:
            # Filed under a joint release instead: only when exactly one of them holds the number.
            holding = [e for e in sorted(joint.get(codes[0], ())) if theirs.get((e, number))]
            found = list(theirs[(holding[0], number)]) if len(holding) == 1 else []
        ours = {"base": [], "other": []}
        unknown = False
        for ref in refs:
            local = _local_id(ref)
            if local == number:
                ours["base"].append(ref)
            elif re.fullmatch(rf"{re.escape(number)}_[pr][1-9]\d*", local):
                ours["other"].append(ref)
            else:
                unknown = True
        if unknown:
            reasons[language]["printing_id_not_understood"] += len(refs)
            continue
        for kind in ("base", "other"):
            mine = ours[kind]
            if not mine:
                continue
            same = [row for row in found if row["kind"] == kind]
            if not same:
                reasons[language]["no_cardtrader_printing"] += len(mine)
                continue
            if len(mine) != 1 or len(same) != 1:
                reasons[language]["several_printings_of_one_number"] += len(mine)
                continue
            ref, row = mine[0], same[0]
            # The only printing of this number in the release, on both sides.
            sole = kind == "base" and not ours["other"] and not any(r["kind"] == "other" for r in found)
            outcome, product, route = _product_for(
                game, ref, row, number, language, regions, singles, english_names,
                twins if sole else {}, by_number)
            if outcome:
                reasons[language][outcome] += 1
                continue
            candidates[(provider, language, ref["provider_id"])] = {
                "product": product, "kind": kind, "route": route, "cardtrader_expansion_id": row["expansion"],
                "cardmarket_region": regions[product["idExpansion"]]}
    holders = Counter(str(link["product"]["idProduct"]) for link in candidates.values())
    links = {}
    for key, link in candidates.items():
        if holders[str(link["product"]["idProduct"])] == 1:
            links[key] = link
        else:
            reasons[key[1]]["cardmarket_product_shared"] += 1
    linked = Counter(key[1] for key in links)
    report = {language: {"linked": linked[language], "not_linked": dict(sorted(reasons[language].items()))}
              for language in LANGUAGE if linked[language] or reasons[language]}
    return links, report


def _product_for(game, ref, row, number, language, regions, singles, english_names, twins, by_number):
    """(reason, None, None) or (None, the printing's one Cardmarket product in its language, route)."""
    if row["kind"] == "base":
        mine = RARITY.get(normalized(ref.get("rarity")))
        if (mine or game["rarity_required"]) and mine != normalized(row["rarity"]):
            return "rarity_differs", None, None
    if LANGUAGE[language] not in row["languages"]:
        return "language_not_offered", None, None
    if not row["ids"]:
        return "no_cardmarket_id", None, None
    products = [singles.get(str(product_id)) for product_id in row["ids"]]
    # An ID missing from Cardmarket's own file cannot be placed in a language: fail closed.
    if any(not product or (product.get("idCategory"), product.get("categoryName")) != game["category"]
           for product in products):
        return "product_not_in_cardmarket_file", None, None
    wanted = [product for product in products if regions.get(product.get("idExpansion")) == language]
    route = "CARDTRADER_CARDMARKET_ID"
    if not wanted and language == "Japanese":
        # CardTrader names no Japanese product: Cardmarket's own Japanese twin of the English
        # expansion, only for a number that is one printing and one product there.
        english = [product for product in products if regions.get(product.get("idExpansion")) == "English"]
        twin = twins.get(english[0].get("idExpansion")) if len(english) == 1 else None
        wanted = by_number.get((twin, number), []) if twin else []
        route = "CARDMARKET_REGIONAL_TWIN_UNIQUE_NUMBER"
    if len(wanted) != 1:
        return "no_single_product_in_language", None, None
    product = wanted[0]
    name = game["product"].fullmatch(str(product.get("name") or ""))
    if not name or name[2] != number or normalized(name[1]) != normalized(row["name"]):
        return "cardmarket_name_or_number_differs", None, None
    names = {normalized(ref.get("name"))} if language == "English" else english_names.get(number, set())
    # A Japanese printing whose card has no English row in the library is identified by its
    # printed number alone; otherwise the card's English name must agree.
    if names and names != {normalized(row["name"])}:
        return "name_differs", None, None
    return None, product, route


def quotes_for(ref, link, price, observed, conversion) -> list[dict]:
    """The printing's guide quotes from its exact product's current trend. [] when there is none."""
    game = GAMES[ref["system_code"]]
    product = link["product"]
    if (not isinstance(price, dict) or price.get("idCategory") != product.get("idCategory")
            or str(price.get("idProduct")) != str(product.get("idProduct"))
            or type(product.get("idExpansion")) is not int or product["idExpansion"] <= 0):
        return []
    quotes = []
    for field, finishes in game["fields"]:
        # A Fusion World parallel exists only in foil: its non-foil figure is not its price.
        if link["kind"] == "other" and len(game["fields"]) > 1 and field == "trend":
            continue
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
        japanese = ref["language"] == "Japanese"
        quotes.append({
            "source": SOURCE, "product_id": str(product["idProduct"]), "expansion_id": product["idExpansion"],
            "source_field": field, "finish": finishes[ref["language"]],
            "original_currency": "EUR", "original_minor": euro, "price_gbp_minor": gbp,
            "observed_at": observed.isoformat(),
            "valuation_role": "MIXED_NON_ENGLISH_REFERENCE" if japanese else "MIXED_LANGUAGE_REFERENCE",
            "physical_language_confirmed": False, "condition_specific": False,
            "physical_valuation_eligible": False,
            "reference_language": ref["language"],
            "marketplace_region_label": link["cardmarket_region"],
            "match_basis": BASIS, "exact_printing_basis": BASIS,
            "exact_printing_kind": link["kind"], "exact_printing_route": link["route"],
            "cardtrader_expansion_id": link["cardtrader_expansion_id"],
            "reference_printing_id": ref["provider_id"], "reference_rarity": ref.get("rarity"),
            "reference_identity": {key: ref[key] for key in ("name", "set_id", "card_number", "set_name")},
            "fx_rate_to_gbp": str(conversion.rate), "fx_source": conversion.source,
            "fx_effective_at": conversion.effective_at.isoformat(),
            "fx_retrieved_at": conversion.retrieved_at.isoformat()})
    return quotes


def reconcile(ref, legacy_quotes, link, price, observed, conversion):
    """(quotes to store, outcome) for one library row, from the older adapters and this one.

    * no exact link: the older quotes, unchanged ("legacy");
    * exact link, no older quote: this module's quotes ("added", or "no_trend" with []);
    * both name the same product: the older quotes, marked as exact ("confirmed");
    * they name different products: nothing ("disagree"), never one of the two.
    """
    legacy_quotes = list(legacy_quotes or [])
    if link is None:
        return legacy_quotes, "legacy"
    if not legacy_quotes:
        quotes = quotes_for(ref, link, price, observed, conversion)
        return quotes, "added" if quotes else "no_trend"
    if {str(q.get("product_id")) for q in legacy_quotes} != {str(link["product"]["idProduct"])}:
        return [], "disagree"
    return [dict(q, exact_printing_basis=BASIS, exact_printing_kind=link["kind"],
                 exact_printing_route=link["route"]) for q in legacy_quotes], "confirmed"


def withhold_shared(values: list[tuple], now) -> int:
    """Clear quotes this module added whose Cardmarket product another row also carries.

    ``values`` are the price rows a refresh is about to write (printing id at 3, quotes at 4,
    set id at 11). One product on two different rows is not proof of either, and the database
    would block the product for both. Only rows added here are cleared; older rows keep their
    own rules. Returns how many were cleared.
    """
    holders = defaultdict(set)
    for row in values:
        # The same printing in two languages may share a product on older rows (one Cardmarket
        # expansion sold in both regions): that is one printing, as the database rule reads it.
        printing = _local_id({"provider_id": row[3], "set_id": row[11]})
        for quote in row[4]:
            holders[(str(quote.get("product_id")), quote.get("source_field"))].add(printing)
    cleared = 0
    for index, row in enumerate(values):
        if any(q.get("match_basis") == BASIS and len(holders[(str(q.get("product_id")), q.get("source_field"))]) > 1
               for q in row[4]):
            values[index] = (*row[:4], [], None, None, None, row[8], now + timedelta(days=1), *row[10:])
            cleared += 1
    return cleared


# ------------------------------------------------------------------ CardTrader export, stored
def _state_name(system_code: str) -> str:
    return "exact-printings-" + system_code.casefold().replace("_", "-")


async def fetch_printings(client, system_code, *, sleep=asyncio.sleep) -> dict:
    """{"expansions": {id: code}, "blueprints": [...]} for one game. One request per expansion."""
    game_id = GAMES[system_code]["cardtrader_game"]
    rows = [row for row in await client.list_expansions()
            if isinstance(row, dict) and row.get("game_id") == game_id
            and type(row.get("id")) is int and row["id"] > 0]
    if not rows or len(rows) > MAX_EXPANSIONS:
        raise ValueError("Unexpected CardTrader expansion list")
    expansions = {str(row["id"]): str(row.get("code") or "")[:40] for row in rows}
    blueprints = []
    for row in rows:
        # Only expansions whose code names a release are ever read by the matcher.
        if not expansion_code(system_code, row.get("code")):
            continue
        reduced = reduce_blueprints(system_code, await client.list_blueprints(expansion_id=row["id"]))
        blueprints.extend(item for item in reduced if item[0] == row["id"])
        if len(blueprints) > MAX_BLUEPRINTS:
            raise ValueError("CardTrader export exceeds limit")
        await sleep(PACE_SECONDS)
    if not blueprints:
        raise ValueError("Empty CardTrader export")
    return {"expansions": expansions, "blueprints": blueprints}


def _decode(raw, now):
    if not raw:
        return None, None
    try:
        state = json.loads(gzip.decompress(raw))
        fetched = datetime.fromisoformat(str(state.get("fetched_at")))
    except (OSError, ValueError, EOFError, AttributeError, TypeError):
        return None, None
    if (state.get("schema") != SCHEMA or fetched.tzinfo is None or fetched > now + timedelta(hours=1)
            or not isinstance(state.get("blueprints"), list) or not state["blueprints"]
            or not isinstance(state.get("expansions"), dict) or not state["expansions"]):
        return None, None
    return {"expansions": state["expansions"], "blueprints": state["blueprints"]}, fetched


async def printings_for(system_code, *, storage, client, now=None, sleep=asyncio.sleep, fetch=None):
    """(stored or fresh CardTrader printings or None, status). Stored copy first; weekly refresh.

    ``fetch``: another reader with fetch_printings' signature (pokemon_japanese_exact uses it,
    with its own state name ``system_code``)."""
    now = now or datetime.now(timezone.utc)
    name = _state_name(system_code)
    stored, fetched = None, None
    if storage is not None:
        try:
            stored, fetched = _decode(await asyncio.to_thread(storage.read_job_state, name), now)
        except Exception as exc:
            log.error("EXACT_PRINTINGS_STATE_READ_FAILED %s %s", system_code, type(exc).__name__)
    if stored is not None and now - fetched < REFRESH_AFTER:
        return stored, "STORED"
    if client is not None:
        try:
            fresh = await (fetch or fetch_printings)(client, system_code, sleep=sleep)
        except Exception as exc:
            log.error("EXACT_PRINTINGS_FETCH_FAILED %s %s", system_code, type(exc).__name__)
        else:
            if storage is not None:
                payload = gzip.compress(json.dumps(
                    {"schema": SCHEMA, "fetched_at": now.isoformat(), **fresh}, separators=(",", ":")).encode())
                try:
                    await asyncio.to_thread(storage.put_job_state, name, payload)
                except Exception as exc:
                    log.error("EXACT_PRINTINGS_STATE_WRITE_FAILED %s %s", system_code, type(exc).__name__)
            return fresh, "FETCHED"
    if stored is not None and now - fetched < USABLE_FOR:
        return stored, "STORED_STALE"
    return None, "UNAVAILABLE"


async def links_for(system_code, references, singles, packaging, *, client, storage=None, now=None,
                    sleep=asyncio.sleep):
    """(links, report) for a price refresh. Switch off or CardTrader unavailable: ({}, report).

    Never raises: this is an addition to the older adapters, so any failure here leaves their
    result exactly as it was.
    """
    if not enabled():
        return {}, {"status": "DISABLED"}
    try:
        if storage is None:
            from .object_storage import configured_object_storage
            storage = configured_object_storage()
    except Exception as exc:
        log.error("EXACT_PRINTINGS_STORAGE_UNAVAILABLE %s", type(exc).__name__)
        storage = None
    try:
        printings, status = await printings_for(system_code, storage=storage, client=client, now=now, sleep=sleep)
        if printings is None:
            return {}, {"status": status}
        links, report = exact_links(system_code, references, printings["blueprints"],
                                    printings["expansions"], singles, packaging)
    except Exception as exc:
        log.error("EXACT_PRINTINGS_LINK_FAILED %s %s", system_code, type(exc).__name__)
        return {}, {"status": "FAILED", "reason": type(exc).__name__}
    return links, {"status": status, "by_language": report}
