"""One market price for a raw card, wherever it is shown (owner rule, 7 Dec 2026). Read only.

Sunny: "we use ebay asking prices unless there's less than 3 sellers, which is when we use
Cardmarket pricing." With the 28 Nov check kept (asking is held back when it disagrees with
Cardmarket by more than double and more than GBP 3) and bridged quotes left out:

1. eBay asking: the outlier-proof UK asking average for the card's exact printing and finish,
   from 3 or more DISTINCT sellers (reference_asking_prices.seller_count), current, and not
   disagreeing with Cardmarket. Label "eBay asking · N sellers".
2. Otherwise Cardmarket, in GBP: the card's current Cardmarket catalogue snapshot if it has one,
   else its exact printing's own Cardmarket quote in the same language and finish. A quote the
   source marks physical_valuation_eligible=false (starter aliases, premium releases, 30-day
   fallbacks, parallels) never counts. Exception (owner via lead, 14 Dec 2026): an English base
   printing matched to its exact Cardmarket product through CardTrader's Cardmarket ID, on the
   current trend, counts (TCG_EXACT_ID_CARDMARKET_QUOTES, default on). Label "Cardmarket" (or
   "Cardmarket · eBay asking held: it disagrees"). Second exception (owner, 19 Dec 2026: "90% of
   pricing on everything"; TCG_EXACT_PRINTING_PRICE_ENABLED, default off): a One Piece or Fusion
   World printing, parallel or Japanese included, tied to its own exact Cardmarket product in its
   own language through CardTrader's Cardmarket ID (exact_printing_guides.py), on the current
   trend, counts.
   Built 19 Dec 2026, both default OFF: the same
   exception for English Dragon Ball Super Masters (TCG_EXACT_ID_QUOTES_MASTERS) and for
   English Pokemon printings TCGdex does not price (TCG_EXACT_ID_QUOTES_POKEMON).
3. Otherwise no value ("No value yet").

Only through the card's VERIFIED printing link (provider_variant_key ''), never another
language's or version's price. Older Pokemon cards are held as one catalogue row per finish (a
Normal row and a Reverse Holofoil row of one printing), each VERIFIED-linked with its finish as the
key; a printing can hold only one '' link, so such a row is priced through its own finish's link
(key equal to the row's finish), '' preferred when both exist. A row never takes another
finish's quote or asking price (7 Dec 2026). A card whose finish is "Unknown" is never priced. Raw cards only
(Near Mint or unrecorded condition); graded and sealed copies keep their own values.

This decides what is DISPLAYED and SUGGESTED (scan result, collection value, the sell and
listing prefill that read these values). It never writes store prices, listing prices or payouts.
Behind TCG_ONE_MARKET_PRICE (default off).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from .language import clean_language

SETTING = "TCG_ONE_MARKET_PRICE"
MIN_SELLERS = 3
QUOTE_MAX_AGE = timedelta(days=7)
EBAY_ASKING = "EBAY_ASKING"
CARDMARKET = "CARDMARKET"
# The quote sources that are Cardmarket's own guide, by exact printing.
CARDMARKET_QUOTE_SOURCES = frozenset({"TCGDEX_CARDMARKET", "TCGDEX_CARDMARKET_VARIANT", "CARDMARKET_BULK_SINGLES"})
# Catalogue finish -> the quote finishes that are that finish. One Piece guides are per printing
# ("Printing guide"): each printing is its own provider id, so the printing-level guide is its price.
QUOTE_FINISHES = {
    "Normal": {"Normal", "Printing guide", "Non-English regional printing guide"},
    "Holofoil": {"Holofoil"},
    "Reverse Holofoil": {"Reverse Holofoil"},
    "Foil": {"Holofoil", "Foil", "Printing guide", "Non-English regional printing guide"},
}
# Catalogue finish -> the finish recorded on asking evidence.
ASKING_FINISHES = {"Normal": "Normal", "Foil": "Foil", "Holofoil": "Holo", "Reverse Holofoil": "Reverse Holo"}
RAW_CONDITIONS = {"", "near mint", "nm"}

LINK_SQL = """select m.catalogue_id, m.source_provider as provider, m.system_code, m.provider_language as language,
       m.provider_id, m.provider_variant_key as link_key
  from tcg.provider_catalogue_mappings m
  join tcg.catalogue_products p on p.id = m.catalogue_id
 where m.catalogue_id = any($1::uuid[]) and m.provider_entity_type = 'CARD_PRINTING'
   and m.match_status = 'VERIFIED' and m.provider_language = p.language
   and (m.provider_variant_key = '' or m.provider_variant_key = p.variant)"""
QUOTES_SQL = """select provider, system_code, language, provider_id, quotes, pricing_updated_at
  from tcg.reference_market_prices
 where (provider, system_code, language, provider_id) in (
       select x->>'provider', x->>'system_code', x->>'language', x->>'provider_id'
         from jsonb_array_elements($1::jsonb) x)"""


def enabled() -> bool:
    return os.getenv(SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def _text(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def raw_card(item: dict) -> bool:
    return (item.get("product_type", "CARD") == "CARD" and not item.get("grading_company")
            and not item.get("grade") and not item.get("seal_status")
            and _text(item.get("condition")) in RAW_CONDITIONS)


EXACT_ID_SETTING = "TCG_EXACT_ID_CARDMARKET_QUOTES"
# Matches that name one exact Cardmarket product (not a release-name alias).
EXACT_PRODUCT_BASES = frozenset({"CARDTRADER_ONE_PIECE_BLUEPRINT_ENGLISH_CARDMARKET_ID"})
_PARALLEL_ID = re.compile(r"_p\d+$")


# Lead decision 14 Dec 2026 (display only): a parallel or alternate art is quoted with a Cardmarket price
# only when the guide is tied to its exact Cardmarket product. A name-and-number match on a parallel
# showed Luffy EB04-061 Parallel 2 at GBP 3,515 (one trend value, ~150x Parallel 1). Bases are unaffected.
VERIFIED_PARALLEL_BASES = frozenset({
    "CARDTRADER_ONE_PIECE_BLUEPRINT_ENGLISH_CARDMARKET_ID",
    "CARDTRADER_ONE_PIECE_BASE_BLUEPRINT_NONENGLISH_CARDMARKET_ID",
    "OFFICIAL_JP_EN_BASE_ID_AND_UNIQUE_NONENGLISH_MARKET_PRODUCT",
})


# Owner, 19 Dec 2026 ("90% of pricing on everything"). A quote tied to the printing's own exact
# Cardmarket product in its own language (exact_printing_guides.py) counts as its Cardmarket price,
# for parallels and Japanese printings too. Default off.
EXACT_PRINTING_SETTING = "TCG_EXACT_PRINTING_PRICE_ENABLED"
EXACT_PRINTING_BASIS = "CARDTRADER_EXACT_PRINTING_CARDMARKET_ID"
EXACT_PRINTING_FIELDS = frozenset({"trend", "trend-foil"})


def exact_printing_enabled() -> bool:
    return os.getenv(EXACT_PRINTING_SETTING, "false").strip().lower() in {"1", "true", "yes", "on"}


def exact_printing_quote(quote: dict) -> bool:
    """True for a current-trend quote proven to be this printing's own Cardmarket product."""
    return (exact_printing_enabled()
            and quote.get("exact_printing_basis") == EXACT_PRINTING_BASIS
            and quote.get("source_field") in EXACT_PRINTING_FIELDS
            and not quote.get("guide_window_days")
            and bool(quote.get("reference_printing_id")))


def cardmarket_verified(quotes: Any, provider_id: Any) -> bool:
    """False for a parallel whose usable Cardmarket quote is not an exact-product match."""
    if not _PARALLEL_ID.search(str(provider_id or "")):
        return True
    return any(isinstance(q, dict) and q.get("source") in CARDMARKET_QUOTE_SOURCES
               and (q.get("match_basis") in VERIFIED_PARALLEL_BASES or exact_printing_quote(q))
               and quote_usable(q)
               for q in (quotes if isinstance(quotes, list) else []))


def exact_id_quotes_enabled() -> bool:
    return os.getenv(EXACT_ID_SETTING, "true").strip().lower() not in {"0", "false", "no", "off"}


# 19 Dec 2026 (coverage work; both default OFF until the owner decides, as on 14 Dec for One Piece).
#
# Dragon Ball Super Masters, English: a printing tied to its Cardmarket product by CardTrader's
# explicit number + rarity + single Cardmarket ID (masters_cardtrader_market) is written
# physical_valuation_eligible=false, while a name-only match in both checklists is accepted.
# Measured live: 761 printings (678 products; the pairs are the two faces of one Leader).
MASTERS_EXACT_SETTING = "TCG_EXACT_ID_QUOTES_MASTERS"
MASTERS_EXACT_BASIS = "CARDTRADER_MASTERS_NUMBER_RARITY_SINGLETON_CARDMARKET_ID"
MASTERS_EXACT_FIELDS = frozenset({"trend", "trend-foil"})
# Pokemon, English: TCGdex returns no Cardmarket ID for about 9,800 printings (whole sets:
# Sun & Moon, XY, Sword & Shield base, e-Card, Neo...). pokemon_catalogue_market already holds
# the Cardmarket guide of 7,411 of them, tied by CardTrader's explicit collector number and
# single Cardmarket ID, in tcg.reference_catalogue_prices (display only). Where TCGdex and
# CardTrader both name a product they agree on 10,740 of 10,797 printings (99.5%).
POKEMON_EXACT_SETTING = "TCG_EXACT_ID_QUOTES_POKEMON"
POKEMON_EXACT_BASIS = "CARDTRADER_EXPLICIT_NUMBER_AND_SINGLETON_CARDMARKET_ID"
POKEMON_GUIDE_SOURCE = "CARDMARKET_CATALOGUE"
POKEMON_GUIDE_SQL = """select b.provider, b.system_code, b.language, b.provider_id, b.quotes, b.pricing_updated_at
  from tcg.reference_catalogue_prices b
  join tcg.reference_cards r using (provider, system_code, language, provider_id)
  join tcg.reference_sets s using (provider, system_code, language, set_id)
 where b.provider = 'TCGdex' and b.system_code = 'POKEMON_TCG' and b.language = 'English'
   and b.expires_at > $2
   and b.quotes->0->'reference_identity' = jsonb_build_object(
         'name', r.name, 'set_id', r.set_id, 'card_number', r.card_number, 'set_name', s.name)
   and (b.provider, b.system_code, b.language, b.provider_id) in (
       select x->>'provider', x->>'system_code', x->>'language', x->>'provider_id'
         from jsonb_array_elements($1::jsonb) x)"""


# Pokemon, Japanese (19 Dec 2026, default OFF): pokemon_japanese_exact.py ties a Japanese printing
# to its own Cardmarket product (set code = one Japanese CardTrader expansion, one number with the
# same printed total on both sides, one Cardmarket ID in a Japanese Cardmarket expansion). The
# same switch stores those guides and lets this rule and the coverage receipt count them.
POKEMON_JP_EXACT_SETTING = "TCG_EXACT_ID_QUOTES_POKEMON_JP"
POKEMON_JP_EXACT_BASIS = "CARDTRADER_JAPANESE_NUMBER_TOTAL_SINGLETON_CARDMARKET_ID"
POKEMON_JP_GUIDE_SQL = POKEMON_GUIDE_SQL.replace(
    "b.language = 'English'", "b.language = 'Japanese'").replace(
    "and b.expires_at > $2",
    "and b.expires_at > $2 and b.quotes->0->>'match_basis' = '" + POKEMON_JP_EXACT_BASIS + "'")


def _on(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in {"1", "true", "yes", "on"}


def pokemon_jp_exact_enabled() -> bool:
    return _on(POKEMON_JP_EXACT_SETTING)


def masters_exact_enabled() -> bool:
    return _on(MASTERS_EXACT_SETTING)


def pokemon_exact_enabled() -> bool:
    return _on(POKEMON_EXACT_SETTING)


def _positive(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def pokemon_exact_guide(guide: Any, *, finish: str, checked: Any, now: datetime,
                        tcgdex_quotes: Any = None, basis: str = POKEMON_EXACT_BASIS) -> int | None:
    """An English Pokemon printing's Cardmarket trend through CardTrader's exact ID, or None.

    Fail closed on anything unclear. The guide must be this printing's own stored catalogue
    guide (the caller's query checks its identity and expiry), under 7 days old, every quote on
    the exact-ID basis and naming ONE Cardmarket product, with exactly one positive `trend`.
    Cardmarket's `trend` is the product's standard (non-reverse) version and `trend-holo` its
    other foil, so:
      * a Normal row takes `trend` (when a card exists in Normal, Normal is the standard one);
      * a Holofoil row takes `trend` only when the product carries no `trend-holo` figure at
        all, i.e. Cardmarket prices one version of it (a card sold in both Normal and Holofoil
        keeps the Holofoil under `trend-holo`, which cannot be told from a reverse here);
      * a Reverse Holofoil row is never priced this way.
    If TCGdex names a Cardmarket product for the printing and it is a different one, the two
    sources disagree and the printing is not priced. ``basis``: the English exact basis, or
    POKEMON_JP_EXACT_BASIS for a Japanese printing (its quotes must say Japanese).
    """
    if basis not in {POKEMON_EXACT_BASIS, POKEMON_JP_EXACT_BASIS}:
        return None
    language = "Japanese" if basis == POKEMON_JP_EXACT_BASIS else None
    when = _time(checked)
    if (finish not in {"Normal", "Holofoil"} or when is None or not now - QUOTE_MAX_AGE <= when <= now
            or not isinstance(guide, list) or not guide or len(guide) > 4):
        return None
    products, trend, other_foil = set(), [], 0
    for quote in guide:
        if (not isinstance(quote, dict) or quote.get("source") != POKEMON_GUIDE_SOURCE
                or quote.get("match_basis") != basis or quote.get("guide_window_days")
                or quote.get("reference_language") != language
                or not str(quote.get("product_id") or "").isdigit()):
            return None
        products.add(str(quote["product_id"]))
        if quote.get("source_field") == "trend" and quote.get("finish") == "Printing guide":
            trend.append(_positive(quote.get("price_gbp_minor")))
        elif quote.get("source_field") == "trend-holo":
            other_foil += 1
        else:
            return None
    if len(products) != 1 or len(trend) != 1 or trend[0] is None:
        return None
    if finish == "Holofoil" and other_foil:
        return None
    named = {str(q.get("product_id")) for q in (tcgdex_quotes if isinstance(tcgdex_quotes, list) else [])
             if isinstance(q, dict) and q.get("source") in {"TCGDEX_CARDMARKET", "TCGDEX_CARDMARKET_VARIANT"}
             and q.get("product_id")}
    if named and not products <= named:
        return None
    return trend[0]


def quote_usable(quote: dict) -> bool:
    """A quote may value a physical card: not marked otherwise, or an exact-product base match.

    14 Dec 2026 (owner via lead): English One Piece bases linked to their exact Cardmarket product
    through CardTrader's ID were skipped, leaving every Leader/Super Rare/Secret Rare of sets like
    OP-01 unpriced. They count now; parallels stay reference-only (owner, 30 Nov), as do release
    aliases (starter/premium), whose name match does not prove one exact printing, and the 30-day
    average fallback.
    """
    if quote.get("physical_valuation_eligible") is not False:
        return True
    if exact_printing_quote(quote):
        return True
    if (masters_exact_enabled() and quote.get("match_basis") == MASTERS_EXACT_BASIS
            and quote.get("source") == "CARDMARKET_BULK_SINGLES"
            and quote.get("source_field") in MASTERS_EXACT_FIELDS
            and not quote.get("guide_window_days")
            and bool(quote.get("reference_printing_id"))
            and str(quote.get("product_id") or "").isdigit()
            and not _PARALLEL_ID.search(str(quote.get("reference_printing_id")))):
        return True
    return (exact_id_quotes_enabled()
            and quote.get("match_basis") in EXACT_PRODUCT_BASES
            and quote.get("source_field") == "trend"
            and not quote.get("guide_window_days")
            and bool(quote.get("reference_printing_id"))
            and not _PARALLEL_ID.search(str(quote.get("reference_printing_id"))))


def cardmarket_quote(quotes: Any, *, finish: str, language: str, checked: Any, now: datetime) -> int | None:
    """The printing's own Cardmarket quote in this finish and language, in GBP minor units, or None."""
    accepted = QUOTE_FINISHES.get(finish)
    when = _time(checked)
    if not accepted or not isinstance(quotes, list) or when is None or not now - QUOTE_MAX_AGE <= when <= now:
        return None
    values = set()
    for quote in quotes:
        if (not isinstance(quote, dict) or quote.get("source") not in CARDMARKET_QUOTE_SOURCES
                or not quote_usable(quote)
                or quote.get("finish") not in accepted):
            continue
        quoted_language = quote.get("reference_language")
        if quoted_language and clean_language(quoted_language) != language:
            continue
        amount = quote.get("price_gbp_minor")
        if type(amount) is int and amount > 0:
            values.add(amount)
    # Two different amounts for one printing and finish is not a price: never choose by guess.
    return values.pop() if len(values) == 1 else None


def decide(*, asking: dict | None, cardmarket_minor: int | None) -> dict:
    """The rule itself, on already-validated inputs (asking: a view from asking_estimate_view)."""
    from .reference_asking_display import CARDMARKET_CHECK_FLOOR_MINOR, CARDMARKET_CHECK_RATIO
    held = False
    if asking and type(asking.get("seller_count")) is int and asking["seller_count"] >= MIN_SELLERS:
        amount = asking.get("estimate_minor")
        if type(amount) is int and amount > 0:
            if cardmarket_minor:
                high, low = max(amount, cardmarket_minor), min(amount, cardmarket_minor)
                held = high - low > CARDMARKET_CHECK_FLOOR_MINOR and high > CARDMARKET_CHECK_RATIO * low
            if not held:
                return {"market_value_minor": amount, "source": EBAY_ASKING,
                        "label": f"eBay asking · {asking['seller_count']} sellers",
                        "seller_count": asking["seller_count"], "checked_at": asking.get("observed_at")}
    if cardmarket_minor:
        return {"market_value_minor": cardmarket_minor, "source": CARDMARKET,
                "label": "Cardmarket · eBay asking held: it disagrees" if held else "Cardmarket",
                "seller_count": None, "checked_at": None}
    return {"market_value_minor": None, "source": None, "label": "No value yet", "seller_count": None,
            "checked_at": None}


def choose_link(found: list[dict], finish: str) -> dict | None:
    """The card's one printing link: the '' link, else the link keyed with the card's own finish.

    Exactly one printing or none: two '' links, or two links for the card's finish naming
    different printings, leave the card unpriced. A link keyed with another finish never counts.
    """
    for key in ("", finish):
        same = [link for link in found if link.get("link_key", "") == key]
        if same:
            printings = {(l["provider"], l["system_code"], l["language"], l["provider_id"]) for l in same}
            return dict(same[0]) if len(printings) == 1 else None
    return None


async def market_prices(connection, cards: list[dict], *, now: datetime | None = None) -> dict[int, dict]:
    """{index: decision} for raw cards with a printing link and a known finish. Read only.

    Each card dict needs catalogue_id, variant (its finish), language and, when it has one,
    cardmarket_snapshot_minor (its current Cardmarket catalogue snapshot).
    """
    from .reference_asking_display import ASKING_DISPLAY_SQL, asking_estimate_view
    now = now or datetime.now(timezone.utc)
    wanted = {i: card for i, card in enumerate(cards)
              if card.get("catalogue_id") and raw_card(card) and card.get("variant") in QUOTE_FINISHES}
    if not wanted:
        return {}
    links = {}
    ids = list(dict.fromkeys(str(card["catalogue_id"]) for card in wanted.values()))
    for row in await connection.fetch(LINK_SQL, ids):
        links.setdefault(str(row["catalogue_id"]), []).append(dict(row))
    printings = {}
    for i, card in wanted.items():
        found = links.get(str(card["catalogue_id"]), [])
        chosen = choose_link(found, card["variant"])
        if chosen:
            printings[i] = chosen
    if not printings:
        return {}
    keys = {}
    for printing in printings.values():
        identity = (printing["provider"], printing["system_code"], printing["language"], printing["provider_id"])
        key = "r:" + hashlib.md5("\x1f".join(identity).encode()).hexdigest()
        printing["key"] = key
        keys[key] = dict(zip(("key", "provider", "system_code", "language", "provider_id"), (key, *identity)))
    views, quotes, guides = {}, {}, {}
    key_list = list(keys.values())
    guide_queries = [(sql, language) for sql, language, on in (
        (POKEMON_GUIDE_SQL, "English", pokemon_exact_enabled()),
        (POKEMON_JP_GUIDE_SQL, "Japanese", pokemon_jp_exact_enabled())) if on]
    for start in range(0, len(key_list), 100):
        chunk = json.dumps(key_list[start:start + 100])
        for sql, guide_language in guide_queries:
            if not any(k["system_code"] == "POKEMON_TCG" and k["language"] == guide_language
                       for k in key_list[start:start + 100]):
                continue
            for record in await connection.fetch(sql, chunk, now):
                identity = (record["provider"], record["system_code"], record["language"], record["provider_id"])
                guide = record["quotes"]
                guides[identity] = (json.loads(guide) if isinstance(guide, str) else guide,
                                    record["pricing_updated_at"])
        for record in await connection.fetch(ASKING_DISPLAY_SQL, chunk, now):
            view = asking_estimate_view(dict(record), now=now)
            if view:
                views[record["key"]] = view
        for record in await connection.fetch(QUOTES_SQL, chunk):
            identity = (record["provider"], record["system_code"], record["language"], record["provider_id"])
            quoted = record["quotes"]
            quotes[identity] = (json.loads(quoted) if isinstance(quoted, str) else quoted, record["pricing_updated_at"])
    out = {}
    for i, printing in printings.items():
        card = wanted[i]
        language = clean_language(printing["language"])
        view = views.get(printing["key"])
        if view and view.get("finish") != ASKING_FINISHES.get(card["variant"]):
            view = None  # another finish's asking price is never this card's
        snapshot = card.get("cardmarket_snapshot_minor")
        identity = (printing["provider"], printing["system_code"], printing["language"], printing["provider_id"])
        quoted, checked = quotes.get(identity, (None, None))
        cardmarket_minor = (snapshot if type(snapshot) is int and snapshot > 0 else
                            cardmarket_quote(quoted, finish=card["variant"], language=language, checked=checked, now=now))
        if cardmarket_minor is None and identity in guides:
            guide, guide_checked = guides[identity]
            cardmarket_minor = pokemon_exact_guide(
                guide, finish=card["variant"], checked=guide_checked, now=now, tcgdex_quotes=quoted,
                basis=POKEMON_JP_EXACT_BASIS if identity[2] == "Japanese" else POKEMON_EXACT_BASIS)
        out[i] = decide(asking=view, cardmarket_minor=cardmarket_minor)
    return out
